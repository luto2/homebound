"""What the client does with server messages, without Qt or sockets (protocol §4, §7, §9).

The engine knows the cloud maps of this install and turns each incoming message into changes of
the right local replica, and local actions into ``push`` messages. Opening a map's file is left to
the caller (``open_replica``), so the active map uses its open Store and the others are opened
just long enough to apply a batch.
"""
import contextlib
import logging
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from ..mapdb.store import Action
from .hlc import HybridClock
from .local import LocalReplica
from .protocol import GATED_PRESENCE_FIELDS, MIN_PROTOCOL, PROTOCOL, ops_for_peer, peer_protocol

log = logging.getLogger("homebound.sync")
BACKFILL_PROTOCOL = 2                  # the protocol that added the name fields the backfill sends
REVERT_CODES = ("conflict", "read_only", "forbidden", "invalid", "too_large", "clock_ahead")
NOTICES = {
    "conflict": "Someone else mapped that first; your version was replaced.",
    "read_only": "Not saved: you can no longer edit this map.",
    "forbidden": "Not saved: your role doesn't allow that change.",
    "invalid": "A change couldn't be synced and was dropped.",
    "too_large": "A change was too large to sync and was dropped.",
    "clock_ahead": "Not saved: this computer's clock is more than a day ahead. Set it right and try again.",
}


@dataclass
class MapInfo:
    """What the server last said about one cloud map."""

    map_id: str
    role: str | None = None
    state: str = "unknown"                  # billing: trial | active | warning | read_only | deleted
    status: dict = field(default_factory=dict)
    members: list = field(default_factory=list)
    presence: dict = field(default_factory=dict)       # char_id -> {"name", "system_id", "afk", "at"}
    joined: bool = False

    @property
    def editable(self) -> bool:
        """Whether this account can edit the map now."""
        return self.role in ("owner", "manager", "editor") and self.state not in ("read_only", "deleted")


class SyncEngine:
    """Handles the sync conversation for every cloud map of this install."""

    def __init__(self, client_id: str, send: Callable[[dict], object],
                 open_replica: Callable[[str], contextlib.AbstractContextManager[LocalReplica | None]],
                 map_ids: Callable[[], list[str]], clock: HybridClock | None = None, app_version: str = "0.1.0") -> None:
        """Set up the engine.

        Args:
            client_id: This install's client ID.
            send: Puts a message on the socket (any thread-safety is the caller's).
            open_replica: ``map_id -> context manager yielding the LocalReplica`` (None if gone).
            map_ids: The cloud maps to keep joined.
            clock: The HLC; a new one by default.
            app_version: Sent in ``hello``.
        """
        self.client_id, self.send, self.open_replica, self.map_ids = client_id, send, open_replica, map_ids
        self.clock = clock or HybridClock()
        self.app_version = app_version
        self.maps: dict[str, MapInfo] = {}
        self.account_id: int | None = None
        self.characters: list[dict] = []
        self.connected = False
        self.server_protocol = MIN_PROTOCOL     # what the server's welcome said it speaks (the version gate)
        self.request_id = 100
        # callbacks for the UI
        self.on_changed: Callable[[str, Action], object] = lambda map_id, action: None
        self.on_info: Callable[[str], object] = lambda map_id: None
        self.on_notice: Callable[[str, str], object] = lambda level, text: None
        self.on_unlinked: Callable[[str, str], object] = lambda map_id, reason: None
        self.on_session: Callable[[str], object] = lambda code: None
        # the server gave sigs of ours another bookmark number: (map id, [(system, sig, sent, kept)])
        self.on_renumbered: Callable[[str, list], object] = self._notice_renumbered

    def info(self, map_id: str) -> MapInfo:
        """Return (and create) the info of a map."""
        return self.maps.setdefault(map_id, MapInfo(map_id))

    def _next_id(self) -> int:
        """Return a new request ID."""
        self.request_id += 1
        return self.request_id

    # ------------------------------------------------------------ connection
    def hello(self, token: str) -> dict:
        """Return the ``hello`` message for a new socket."""
        self.connected = False
        self.server_protocol = MIN_PROTOCOL
        for info in self.maps.values():
            info.joined = False
        return {"t": "hello", "id": 1, "token": token, "protocol": PROTOCOL, "app": self.app_version,
                "client_id": self.client_id}

    def join(self, map_id: str, fresh: bool = False) -> None:
        """Join a map (``fresh``: ask for a snapshot)."""
        with self.open_replica(map_id) as replica:
            if replica is None:
                return
            self.backfill(map_id, replica)      # goes out with the outbox once the server's state is in
            last_seq = 0 if fresh or replica.needs_snapshot else replica.last_seq
            newest = replica.newest_stamp()
        if newest:
            self.clock.observe(newest)
        self.send({"t": "join", "id": self._next_id(), "map": map_id, "last_seq": last_seq})

    def disconnected(self) -> None:
        """The socket went away."""
        self.connected = False
        for info in self.maps.values():
            info.joined = False
            info.presence.clear()

    # ------------------------------------------------------------ local edits
    def local_action(self, map_id: str, replica: LocalReplica, action: Action) -> dict | None:
        """Record a local action of a cloud map and push it (it waits in the outbox when offline)."""
        message = replica.record(action, self.clock, self.client_id)
        if message is not None and self.connected and self.info(map_id).joined:
            self._push(replica, message)
        return message

    def backfill(self, map_id: str, replica: LocalReplica) -> dict | None:
        """Put the names and numbers only this computer has into the outbox, once per map file.

        Only with a server that knows the name fields (protocol 2): with an older one it waits.
        Pushed at once when the map is joined; otherwise it goes with the outbox after the join.

        Returns:
            The batch, or None if there was nothing to do.
        """
        if self.server_protocol < BACKFILL_PROTOCOL or not replica.backfill_pending:
            return None
        message = replica.backfill(self.client_id)
        if message is not None and self.connected and self.info(map_id).joined:
            self._push(replica, message)
        return message

    def _push(self, replica: LocalReplica, batch: dict) -> bool:
        """Send an outbox batch with only what the server's protocol knows.

        A batch with nothing left for this server is taken out of the outbox: the server can't take
        it, so it would wait there forever. Its values stay on this computer.

        Returns:
            Whether anything was sent.
        """
        ops = ops_for_peer(batch["ops"], self.server_protocol)
        if not ops:
            replica.drop_batch(batch["batch_id"])
            return False
        self.send(batch | {"ops": ops, "id": self._next_id()})
        return True

    def _resend(self, map_id: str, replica: LocalReplica) -> int:
        """Push the whole outbox again, in order (protocol §9).

        Returns:
            The number of batches sent.
        """
        return sum(self._push(replica, batch) for batch in replica.outbox())

    # ------------------------------------------------------------ incoming
    def handle(self, message: dict) -> None:
        """Act on one message from the server."""
        kind = message.get("t")
        handler = getattr(self, f"_on_{kind}", None)
        if handler is None:
            return          # unknown types are ignored (protocol §2)
        try:
            handler(message)
        except Exception:   # noqa: BLE001 - one bad message must not stop syncing
            log.exception("could not handle %s", kind)

    def _on_welcome(self, message: dict) -> None:
        self.connected = True
        self.server_protocol = peer_protocol(message.get("protocol"))
        self.account_id = message.get("account_id")
        self.characters = message.get("characters", [])
        for map_id in self.map_ids():
            self.join(map_id)

    def _on_pong(self, message: dict) -> None:
        pass

    def _with_replica(self, map_id: str, work: Callable[[LocalReplica], Any]) -> Any:
        """Run ``work`` on a map's replica if it is still linked."""
        with self.open_replica(map_id) as replica:
            if replica is None:
                return None
            return work(replica)

    def _changed(self, map_id: str, action: Action | None) -> None:
        """Tell the UI about a remote change."""
        if action:
            self.on_changed(map_id, action)

    def _on_snapshot(self, message: dict) -> None:
        map_id = message["map"]

        def work(replica: LocalReplica) -> None:
            action = replica.apply_snapshot(message.get("entities", []), message.get("seq", 0))
            self._changed(map_id, action)
            self.info(map_id).joined = True
            self._resend(map_id, replica)
        self._with_replica(map_id, work)

    def _on_ops_since(self, message: dict) -> None:
        map_id = message["map"]

        def work(replica: LocalReplica) -> None:
            for batch in message.get("batches", []):
                if batch["seq"] <= replica.last_seq:
                    continue
                self._observe(batch["ops"])
                self._changed(map_id, replica.apply_ops(batch["ops"], batch["seq"]))
            self.info(map_id).joined = True
            self._resend(map_id, replica)
        self._with_replica(map_id, work)

    def _on_ops(self, message: dict) -> None:
        map_id, seq = message["map"], message["seq"]

        def work(replica: LocalReplica) -> None:
            if seq <= replica.last_seq:
                return
            gap = seq > replica.last_seq + 1
            self._observe(message["ops"])
            self._changed(map_id, replica.apply_ops(message["ops"], None if gap else seq))
            if gap:      # something was missed: fetch the tail from where we are
                self.join(map_id)
        self._with_replica(map_id, work)

    def _observe(self, ops: list[dict]) -> None:
        """Move our clock past the remote ops."""
        for op in ops:
            if isinstance(op.get("hlc"), str):
                self.clock.observe(op["hlc"])

    def _on_ack(self, message: dict) -> None:
        map_id = message["map"]

        def work(replica: LocalReplica) -> list:
            stamped = message.get("stamped", {})
            renumbered = replica.renumbered(message["batch_id"], stamped)
            self._changed(map_id, replica.acknowledge(message["batch_id"], message.get("seq", 0), stamped))
            return renumbered
        renumbered = self._with_replica(map_id, work)
        if renumbered:
            self.on_renumbered(map_id, renumbered)

    def _notice_renumbered(self, map_id: str, renumbered: list) -> None:
        """Warn that another member's sig got a bookmark number first (the default of ``on_renumbered``)."""
        for _, signature_id, sent, kept in renumbered:
            self.on_notice("warn", renumbered_text(signature_id, sent, kept))

    def _on_reject(self, message: dict) -> None:
        map_id, code = message["map"], message.get("code")
        if code in REVERT_CODES:
            self._with_replica(map_id, lambda replica: replica.refuse_batch(message["batch_id"]))
            self.on_notice("warn" if code != "invalid" else "err", NOTICES[code])
            self.join(map_id, fresh=True)      # the snapshot puts the server's version back
        elif code in ("not_member", "map_deleted"):
            self._unlink(map_id, code)
        # rate_limited / server_error: the batch stays in the outbox and goes again on the next resend

    def _on_status(self, message: dict) -> None:
        info = self.info(message["map"])
        info.role, info.state = message.get("role"), message.get("state", "unknown")
        info.status = message
        self.on_info(info.map_id)

    def _on_members(self, message: dict) -> None:
        self.info(message["map"]).members = message.get("members", [])
        self.on_info(message["map"])

    def _on_presence_all(self, message: dict) -> None:
        info = self.info(message["map"])
        info.presence = {entry["char_id"]: entry for entry in message.get("entries", []) if entry.get("system_id")}
        self.on_info(info.map_id)

    def _on_presence(self, message: dict) -> None:
        info = self.info(message["map"])
        if message.get("system_id") is None:
            info.presence.pop(message.get("char_id"), None)
        else:
            info.presence[message["char_id"]] = {key: message.get(key)
                                                 for key in ("char_id", "name", "system_id", "afk", "at", "state")}
        self.on_info(info.map_id)

    def _on_error(self, message: dict) -> None:
        code, map_id = message.get("code"), message.get("map")
        if map_id and code in ("not_member", "map_deleted"):
            self._unlink(map_id, code)
        elif code in ("unauthorized", "relogin_due", "upgrade_required"):
            self.on_session(code)
        elif code == "forbidden" and message.get("detail"):
            self.on_notice("warn", message["detail"])

    def _on_bye(self, message: dict) -> None:
        if message.get("reason") in ("session_revoked", "upgrade_required"):
            self.on_session("unauthorized" if message["reason"] == "session_revoked" else "upgrade_required")

    def _unlink(self, map_id: str, reason: str) -> None:
        """The map is no longer ours on the server: keep it as a plain local map (plan §15)."""
        self.maps.pop(map_id, None)
        self.on_unlinked(map_id, reason)

    # ------------------------------------------------------------ presence
    def presence(self, map_id: str, char_id: int, system_id: int | None, state: str | None = None) -> None:
        """Share (or stop sharing, ``None``) where one of our characters is.

        Args:
            map_id: The cloud map.
            char_id: Our character.
            system_id: Where it is, or None to stop sharing.
            state: ``"online"`` or ``"recent"``, sent only when given and only to a protocol 2 server.
        """
        if self.connected and self.info(map_id).joined:
            message = {"t": "presence", "map": map_id, "char_id": char_id, "system_id": system_id}
            if state is not None and self.server_protocol >= GATED_PRESENCE_FIELDS["state"]:
                message["state"] = state
            self.send(message)


def renumbered_text(signature_id: str, sent: int, kept: int, bookmark: str | None = None) -> str:
    """Return the warning for a sig whose bookmark number another member's sig had first."""
    where = f" ({bookmark})" if bookmark else ""
    return (f"{signature_id} is hole {kept} now{where}: number {sent} was given to another sig there first. "
            f"Rename its bookmark in game if you made one.")


@contextlib.contextmanager
def no_replica() -> Iterator[None]:
    """A context manager that yields None (a map that is gone)."""
    yield None
