"""The live part of the server: map state, joins, pushes, broadcasts and presence (protocol §4–§9).

The hub is independent of the web framework. A :class:`Connection` is one client socket; the hub
calls ``connection.send(message)`` for everything addressed to it and the socket handler writes it
out. All hub methods run on the server's one event loop.
"""
import asyncio
import json
import logging
import sqlite3
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from homebound.sync.hlc import MAX_AHEAD_MS, HybridClock, hlc_milliseconds
from homebound.sync.merge import (BatchRejected, EntityState, MapState, check_batch, settle_hole_numbers,
                                  stamp_server_times)
from homebound.sync.protocol import (MAX_BATCH_OPS, MAX_ENTITIES_PER_MAP, PRESENCE_STATES, PROTOCOL, InvalidOp, Op,
                                     batch_from_json,
                                     key_from_text, key_text, key_to_json, message_for_peer)

from .db import Database, iso, utc_now
from .frames import SharedGroup, SharedMessage
from .maps import EDIT_ROLES, MANAGE_ROLES, Maps

log = logging.getLogger("homebound.server")
TAIL_DAYS = 7
TAIL_MAX_OPS = 10_000
SERVER_CLIENT_ID = "00000000"          # the client ID of server-made ops (auto-prune); sorts below every client
BURST, SUSTAINED = 20.0, 5.0           # batches per socket
REQUEST_BURST = 60.0                   # joins and presence reports per socket, refilled at SUSTAINED per second
PRESENCE_AFK_SECONDS = 3600
PRESENCE_GONE_SECONDS = 600


@dataclass
class TokenBucket:
    """Allows ``burst`` actions at once and ``SUSTAINED`` per second after that."""

    burst: float
    tokens: float = field(init=False)
    refilled: float = field(default_factory=time.monotonic)

    def __post_init__(self) -> None:
        """Start full."""
        self.tokens = self.burst

    def allow(self) -> bool:
        """Use up one action if there is one left."""
        now = time.monotonic()
        self.tokens = min(self.burst, self.tokens + (now - self.refilled) * SUSTAINED)
        self.refilled = now
        if self.tokens < 1:
            return False
        self.tokens -= 1
        return True


@dataclass
class Connection:
    """One client socket after ``hello``."""

    account_id: int
    client_id: str
    deliver: Callable[[dict | SharedGroup | None], object]  # writes messages to the socket as they are; None closes it
    web: bool = False                                   # the read-only web view (receive only)
    protocol: int = PROTOCOL                            # what the client said in hello (protocol.peer_protocol)
    session_hash: str = ""                              # its session, checked again while the socket is open
    closed: bool = False                                # the server ended it: nothing more is taken from it
    maps: set[str] = field(default_factory=set)
    batches: TokenBucket = field(default_factory=lambda: TokenBucket(BURST))
    requests: TokenBucket = field(default_factory=lambda: TokenBucket(REQUEST_BURST))
    id: str = field(default_factory=lambda: uuid.uuid4().hex)

    def send(self, message: dict) -> None:
        """Send a message, without what the client's protocol doesn't know (the version gate)."""
        self.deliver(message_for_peer(message, self.protocol))


@dataclass
class Presence:
    """Where a shared character is, in memory only."""

    char_id: int
    name: str
    system_id: int
    at: float                                            # monotonic time of the report
    at_iso: str
    connection_id: str
    gone_since: float | None = None                      # its socket closed at this time
    afk_sent: bool = False                               # the AFK change was announced
    state: str | None = None                             # "online" | "recent" | None (not said; protocol 2)


@dataclass
class Outgoing:
    """A message that waits until the changes it is about are saved: for one socket, or for a map's sockets."""

    message: dict
    to: Connection | None = None
    map_id: str = ""
    exclude: Connection | None = None


class Hub:
    """Maps in memory, the sockets that joined them, and the push pipeline."""

    def __init__(self, database: Database, maps: Maps, system_exists: Callable[[int], bool] | None = None,
                 status_of: Callable[[str, int], dict] | None = None,
                 character_names: Callable[[int], dict[int, str]] | None = None) -> None:
        """Set up the hub.

        Args:
            database: The server database.
            maps: Map and membership rules.
            system_exists: Whether an ID is a real solar system (None: don't check).
            status_of: ``(map_id, account_id) -> status dict`` from billing (role, state, paid_until …).
            character_names: ``account_id -> {char_id: name}`` of the account's linked characters.
        """
        self.db = database
        self.maps = maps
        self.system_exists = system_exists
        self.status_of = status_of or (lambda map_id, account_id: {"state": "active", "read_only_reason": None})
        self.character_names = character_names or (lambda account_id: {})
        self.states: dict[str, MapState] = {}
        self.subscribers: dict[str, dict[str, Connection]] = {}
        self.presence: dict[str, dict[int, Presence]] = {}
        self.clock = HybridClock()
        self.connections: dict[str, Connection] = {}     # every socket after hello, by its ID
        self._access: dict[tuple, Any] = {}               # roles and statuses, as long as _access_version holds
        self._access_version: tuple | None = None

    # ------------------------------------------------------------ sockets
    def connected(self, connection: Connection) -> None:
        """Remember a socket, so it can be closed when its session ends."""
        self.connections[connection.id] = connection

    def close_ended(self, problem_of: Callable[[str], str | None]) -> int:
        """Close every socket whose session ended (``problem_of(session hash)`` names an error code).

        Returns:
            How many were closed.
        """
        closed = 0
        for connection in list(self.connections.values()):
            code = problem_of(connection.session_hash)
            if code is None:
                continue
            connection.closed = True
            self.disconnect(connection)
            connection.send({"t": "bye", "reason": "session_revoked"} if code == "unauthorized"
                            else {"t": "error", "code": code})
            connection.deliver(None)
            closed += 1
        return closed

    @staticmethod
    def clock_ahead(ops: list[Op]) -> bool:
        """Return whether an op is stamped more than a day ahead.

        The newest stamp wins every merge, so one from the far future could never be changed again.
        """
        limit = time.time() * 1000 + MAX_AHEAD_MS
        return any(hlc_milliseconds(op.hlc) > limit for op in ops)

    # ------------------------------------------------------------ state
    def state(self, map_id: str) -> MapState:
        """Return a map's merged state, loading it from the database the first time."""
        if map_id not in self.states:
            self.states[map_id] = MapState({
                (row["kind"], key_from_text(row["key"])): EntityState.from_json(json.loads(row["state"]))
                for row in self.db.all("SELECT kind, key, state FROM entities WHERE map_id=?", (map_id,))})
        return self.states[map_id]

    def forget(self, map_id: str) -> None:
        """Drop a deleted map from memory and close it for everyone who joined it."""
        self.states.pop(map_id, None)
        self.presence.pop(map_id, None)
        for connection in list(self.subscribers.pop(map_id, {}).values()):
            connection.maps.discard(map_id)
            connection.send({"t": "error", "map": map_id, "code": "map_deleted"})

    def seq(self, map_id: str) -> int:
        """Return the map's newest sequence number."""
        return self.db.value("SELECT seq FROM maps WHERE id=?", (map_id,), 0)

    # ------------------------------------------------------------ join / leave
    def join(self, connection: Connection, map_id: str | None, last_seq: int, request_id: Any = None) -> None:
        """Join a map: send the missing ops (or a snapshot), then the status, members and presence."""
        if not isinstance(map_id, str) or not self.maps.map(map_id):
            connection.send({"t": "error", "re": request_id, "map": map_id, "code": "map_deleted"})
            return
        if self.maps.role(map_id, connection.account_id) is None:
            connection.send({"t": "error", "re": request_id, "map": map_id, "code": "not_member"})
            return
        if not connection.requests.allow():
            connection.send({"t": "error", "re": request_id, "map": map_id, "code": "rate_limited", "retry_after": 1})
            return
        connection.maps.add(map_id)
        self.subscribers.setdefault(map_id, {})[connection.id] = connection
        seq = self.seq(map_id)
        first_in_tail = self.db.value("SELECT min(seq) FROM ops WHERE map_id=?", (map_id,), seq + 1)
        if isinstance(last_seq, int) and 0 < last_seq <= seq and last_seq >= first_in_tail - 1:
            batches = [self._batch_message(row) for row in self.db.all(
                "SELECT * FROM ops WHERE map_id=? AND seq > ? ORDER BY seq", (map_id, last_seq))]
            connection.send({"t": "ops_since", "re": request_id, "map": map_id, "from_seq": last_seq,
                             "to_seq": seq, "batches": batches})
        else:
            entities = [{"e": entity, "k": key_to_json(entity, key), **state.to_json()}
                        for (entity, key), state in self.state(map_id).entities.items()]
            connection.send({"t": "snapshot", "re": request_id, "map": map_id, "seq": seq, "entities": entities})
        self.send_status(map_id, connection)
        connection.send({"t": "members", "map": map_id, "members": self.maps.members(map_id)})
        connection.send({"t": "presence_all", "map": map_id, "entries": self.presence_entries(map_id)})

    def leave(self, connection: Connection, map_id: str | None) -> None:
        """Stop sending a map's changes to a socket."""
        if map_id is None:
            return
        connection.maps.discard(map_id)
        self.subscribers.get(map_id, {}).pop(connection.id, None)

    def disconnect(self, connection: Connection) -> None:
        """Forget a closed socket; its presence stays for 10 minutes (plan §3)."""
        self.connections.pop(connection.id, None)
        for map_id in list(connection.maps):
            self.leave(connection, map_id)
        now = time.monotonic()
        for entries in self.presence.values():
            for entry in entries.values():
                if entry.connection_id == connection.id and entry.gone_since is None:
                    entry.gone_since = now

    @staticmethod
    def _batch_message(row) -> dict:
        """Return a stored batch as it goes over the wire."""
        return {"seq": row["seq"], "batch_id": row["batch_id"], "by": row["account_id"],
                "ops": json.loads(row["payload"]), "stamped": json.loads(row["stamped"])}

    def send_status(self, map_id: str, connection: Connection | None = None) -> None:
        """Send the billing/role status of a map to one socket, or to every socket on it."""
        targets = [connection] if connection else list(self.subscribers.get(map_id, {}).values())
        for target in targets:
            role = self.maps.role(map_id, target.account_id)
            if role is None:
                continue
            target.send({"t": "status", "map": map_id, "role": role, **self.status_of(map_id, target.account_id)})

    def members_changed(self, map_id: str, removed: list[int]) -> None:
        """After a membership change: tell removed members, send the new list and statuses."""
        for connection in list(self.subscribers.get(map_id, {}).values()):
            if connection.account_id in removed or self.maps.role(map_id, connection.account_id) is None:
                self.leave(connection, map_id)
                connection.send({"t": "error", "map": map_id, "code": "not_member"})
        self.broadcast(map_id, {"t": "members", "map": map_id, "members": self.maps.members(map_id)})
        self.send_status(map_id)

    # ------------------------------------------------------------ push
    def push(self, connection: Connection, message: dict) -> None:
        """Run a ``push`` through the checks of protocol §6 and apply it, or reject it."""
        for _, error in self.push_all([(connection, message)]):
            raise error

    def push_all(self, pushes: list[tuple[Connection, dict]]) -> list[tuple[Connection, Exception]]:
        """Run several pushes in order and commit them together; nothing is sent before they are saved.

        A socket whose push fails for a reason other than a rejection is ended (``closed``): its later pushes may
        need the failed one, so none of them is run. The app sends them all again when it is back.

        Returns:
            The failures, by their connection. Pushes of the other sockets went through.
        """
        with self.db.lock:
            pushes = [push for push in pushes if not push[0].closed]
            if not pushes:
                return []
            outgoing: list[Outgoing] = []
            spent = {connection.id: (connection.batches, connection.batches.tokens, connection.batches.refilled)
                     for connection, _ in pushes}
            try:
                with self.db.transaction():
                    for connection, message in pushes:
                        self._push(connection, message, outgoing)
            except Exception as error:   # noqa: BLE001 - the caller handles it
                for _, message in pushes:                 # nothing was saved: load what is in the database again
                    if isinstance(message.get("map"), str):
                        self.states.pop(message["map"], None)
                if len(pushes) == 1 or isinstance(error, sqlite3.OperationalError):   # locked or full: for all of them
                    failed = list({connection.id: connection for connection, _ in pushes}.values())
                    for connection in failed:
                        connection.closed = True
                    return [(connection, error) for connection in failed]
                for batches, tokens, refilled in spent.values():       # they run again, but count once
                    batches.tokens, batches.refilled = tokens, refilled
                return [failure for push in pushes for failure in self.push_all([push])]
            self._send_all(outgoing)
        return []

    def _known(self, key: tuple, find: Callable[[], Any]) -> Any:
        """Return something about a map or a role on it, looked up again after any write and in every new second.

        Times are kept in whole seconds, so within one the billing state can only change with a write.
        """
        version = (int(time.time()), self.db.version)
        if version != self._access_version:
            self._access.clear()
            self._access_version = version
        if key not in self._access:
            self._access[key] = find()
        return self._access[key]

    def _push(self, connection: Connection, message: dict, outgoing: "list[Outgoing]") -> None:
        """Check and apply one push; what is to be sent goes into ``outgoing``."""
        map_id, batch_id, request_id = message.get("map"), message.get("batch_id"), message.get("id")

        def reject(code: str, detail: str = "", current: list | None = None, **extra) -> None:
            outgoing.append(Outgoing({"t": "reject", "re": request_id, "map": map_id, "batch_id": batch_id,
                                      "code": code, "detail": detail, "current": current or [], **extra}, to=connection))

        if not isinstance(batch_id, str) or not 1 <= len(batch_id) <= 64:
            reject("invalid", "bad batch_id")
            return
        if connection.web:
            reject("read_only", "The web view can't edit.")
            return
        account_id = connection.account_id
        if not isinstance(map_id, str) or not self._known(("map", map_id), lambda: self.maps.map(map_id)):
            reject("map_deleted")
            return
        role = self._known(("role", map_id, account_id), lambda: self.maps.role(map_id, account_id))
        if role is None:
            reject("not_member")
            return
        seen = self.db.one("SELECT seq FROM seen_batches WHERE map_id=? AND batch_id=?", (map_id, batch_id))
        if seen:     # a resend of a batch that was applied: the same ack again
            row = self.db.one("SELECT stamped FROM ops WHERE map_id=? AND seq=?", (map_id, seen["seq"]))
            outgoing.append(Outgoing({"t": "ack", "re": request_id, "map": map_id, "batch_id": batch_id,
                                      "seq": seen["seq"], "stamped": json.loads(row["stamped"]) if row else {}},
                                     to=connection))
            return
        if role not in EDIT_ROLES:
            reject("read_only", "You can no longer edit this map.")
            return
        status = self._known(("status", map_id, account_id), lambda: self.status_of(map_id, account_id))
        if status.get("state") in ("read_only", "deleted"):
            reject("read_only", status.get("read_only_reason") or "This map is read-only.")
            return
        if not connection.batches.allow():
            reject("rate_limited", retry_after=1)
            return
        raw_ops = message.get("ops")
        if isinstance(raw_ops, list) and len(raw_ops) > MAX_BATCH_OPS:
            reject("too_large", f"at most {MAX_BATCH_OPS} ops per batch")
            return
        try:
            ops = batch_from_json(raw_ops, connection.client_id)
        except InvalidOp as error:
            reject("invalid", str(error))
            return
        if self.clock_ahead(ops):
            reject("clock_ahead", "The computer's clock is more than a day ahead.")
            return
        if role != "owner" and any(op.entity == "setting" and op.key == "home_system" for op in ops):
            reject("forbidden", "Only the owner can change the home system.")
            return
        if role not in MANAGE_ROLES and any(op.entity == "setting" and op.key == "naming_scheme" for op in ops):
            reject("forbidden", "Only the owner or a manager can change the naming scheme.")
            return
        state = self.state(map_id)
        new_keys = {(op.entity, op.key) for op in ops if state.get(op.entity, op.key) is None}
        if len(state.entities) + len(new_keys) > MAX_ENTITIES_PER_MAP:
            reject("too_large", "This map has too many entities.")
            return
        try:
            after = check_batch(state, ops, self.system_exists)
        except BatchRejected as error:
            reject(error.code, error.detail, self._current(map_id, error.current))
            return
        for op in ops:
            self.clock.observe(op.hlc)
        ops, settled = settle_hole_numbers(state, ops, after)     # a number given twice: the first one keeps it
        seq, stamped = self._apply(map_id, ops, batch_id, account_id, outgoing, exclude=connection, settled=settled)
        outgoing.append(Outgoing({"t": "ack", "re": request_id, "map": map_id, "batch_id": batch_id, "seq": seq,
                                  "stamped": stamped}, to=connection))

    def _current(self, map_id: str, keys: list[tuple[str, Any]]) -> list[dict]:
        """Return the server's state of the entities behind a conflict, for ``reject.current``."""
        state = self.state(map_id)
        current = []
        for entity, key in dict.fromkeys(keys):
            entity_state = state.get(entity, key)
            current.append({"e": entity, "k": key_to_json(entity, key),
                            **(entity_state.to_json() if entity_state else {"f": {}, "clocks": {}, "alive": "", "dead": ""})})
        return current

    def apply(self, map_id: str, ops: list[Op], batch_id: str, account_id: int | None,
              exclude: Connection | None = None, settled: dict | None = None) -> tuple[int, dict]:
        """Stamp, merge, store and broadcast a checked batch.

        Args:
            settled: Values the server changed in the batch already (``settle_hole_numbers``), for ``stamped``.

        Returns:
            ``(seq, stamped)``.
        """
        with self.db.lock:
            outgoing: list[Outgoing] = []
            result = self._apply(map_id, ops, batch_id, account_id, outgoing, exclude, settled)
            self._send_all(outgoing)
        return result

    def _apply(self, map_id: str, ops: list[Op], batch_id: str, account_id: int | None, outgoing: "list[Outgoing]",
               exclude: Connection | None = None, settled: dict | None = None) -> tuple[int, dict]:
        """Do the work of :meth:`apply`; the message for the others goes into ``outgoing``."""
        state = self.state(map_id)
        now = utc_now()
        ops, stamped = stamp_server_times(state, ops, iso(now))
        for key, values in (settled or {}).items():
            stamped[key] = stamped.get(key, {}) | values
        effects = state.apply_batch(ops)
        payload = [op.to_json() for op in ops]
        with self.db.transaction():
            rows = self.db.execute_quietly("UPDATE maps SET seq = seq + 1 WHERE id=? RETURNING seq", (map_id,)).fetchall()
            seq = rows[0][0] if rows else 1
            for entity, key in dict.fromkeys((op.entity, op.key) for op in ops):
                entity_state = state.get(entity, key)
                assert entity_state is not None      # apply_batch stored every entity of the ops
                self.db.execute_quietly(
                    "INSERT OR REPLACE INTO entities (map_id, kind, key, state) VALUES (?,?,?,?)",
                    (map_id, entity, key_text(key), json.dumps(entity_state.to_json())))
            self.db.execute_quietly(
                "INSERT INTO ops (map_id, seq, batch_id, account_id, payload, stamped, received_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (map_id, seq, batch_id, account_id, json.dumps(payload), json.dumps(stamped), iso(now)))
            self.db.execute_quietly("INSERT INTO seen_batches (map_id, batch_id, seq) VALUES (?,?,?)",
                                    (map_id, batch_id, seq))
            home = next((op for op in ops if op.entity == "setting" and op.key == "home_system" and not op.delete), None)
            if home is not None and any(effect.key == "home_system" and effect.changed for effect in effects):
                self.db.execute("UPDATE maps SET home_system_id=? WHERE id=?",
                                (self._home_id(state), map_id))
        outgoing.append(Outgoing({"t": "ops", "map": map_id, "seq": seq, "batch_id": batch_id, "by": account_id,
                                  "ops": payload, "stamped": stamped}, map_id=map_id, exclude=exclude))
        return seq, stamped

    def _send_all(self, outgoing: "list[Outgoing]") -> None:
        """Send what a group of pushes led to. Everyone gets their messages in order.

        Most sockets on a map get the same messages. Those get them in one piece, which is encoded once.
        """
        if len(outgoing) <= 2:             # one push
            for item in outgoing:
                if item.to is not None:
                    item.to.send(item.message)
                else:
                    self.broadcast(item.map_id, item.message, item.exclude)
            return
        apart = {connection.id: connection for item in outgoing
                 for connection in (item.to, item.exclude) if connection is not None}
        versions: dict[tuple[int, int], SharedMessage] = {}         # (place in outgoing, protocol) -> message
        by_map: dict[str, list[int]] = {}
        for index, item in enumerate(outgoing):
            if item.to is None:
                by_map.setdefault(item.map_id, []).append(index)

        def version_for(index: int, protocol: int) -> SharedMessage:
            if (index, protocol) not in versions:
                versions[index, protocol] = SharedMessage(message_for_peer(outgoing[index].message, protocol))
            return versions[index, protocol]

        for map_id, places in by_map.items():
            groups: dict[int, SharedGroup] = {}
            for connection in list(self.subscribers.get(map_id, {}).values()):
                if connection.id in apart:
                    continue
                protocol = connection.protocol
                if protocol not in groups:
                    groups[protocol] = SharedGroup([version_for(index, protocol) for index in places])
                connection.deliver(groups[protocol])
        for connection in apart.values():
            messages: list[dict] = []
            for index, item in enumerate(outgoing):
                if item.to is connection:
                    messages.append(message_for_peer(item.message, connection.protocol))
                elif item.to is None and item.exclude is not connection \
                        and connection.id in self.subscribers.get(item.map_id, {}):
                    messages.append(version_for(index, connection.protocol))
            connection.deliver(SharedGroup(messages))

    def broadcast(self, map_id: str, message: dict, exclude: Connection | None = None) -> None:
        """Send a message to every socket on a map; it is encoded once for all sockets of a protocol version."""
        versions: dict[int, SharedMessage] = {}
        for connection in list(self.subscribers.get(map_id, {}).values()):
            if connection is exclude:
                continue
            if connection.protocol not in versions:
                versions[connection.protocol] = SharedMessage(message_for_peer(message, connection.protocol))
            connection.deliver(versions[connection.protocol])

    def server_batch(self, map_id: str, ops: list[Op]) -> int | None:
        """Apply ops the server makes itself (auto-prune) and broadcast them to everyone.

        Returns:
            The seq, or None if there was nothing to do.
        """
        if not ops:
            return None
        seq, _ = self.apply(map_id, ops, "srv-" + uuid.uuid4().hex, None)
        return seq

    def server_hlc(self) -> str:
        """Return a new HLC value of the server's clock."""
        return self.clock.tick()

    home_resolver: Callable[[str], int | None] | None = None   # system name -> ID (set by the app)

    def _home_id(self, state: MapState) -> int | None:
        """Return the home system ID of a map from its ``home_system`` setting (a system name)."""
        setting = state.get("setting", "home_system")
        name = setting.fields.get("value") if setting and setting.exists else None
        if not name or self.home_resolver is None:
            return None
        return self.home_resolver(name)

    # ------------------------------------------------------------ tail
    def trim_tail(self, now=None) -> int:
        """Drop ops older than 7 days, and all but the newest 10k per map, with their dedup entries.

        Returns:
            The number of ops removed.
        """
        now = now or utc_now()
        removed = self.db.execute("DELETE FROM ops WHERE received_at < ?",
                                  (iso(now - timedelta(days=TAIL_DAYS)),)).rowcount
        for row in self.db.all("SELECT map_id, max(seq) AS top FROM ops GROUP BY map_id"):
            removed += self.db.execute("DELETE FROM ops WHERE map_id=? AND seq <= ?",
                                       (row["map_id"], row["top"] - TAIL_MAX_OPS)).rowcount
        self.db.execute("DELETE FROM seen_batches WHERE NOT EXISTS (SELECT 1 FROM ops WHERE ops.map_id = seen_batches.map_id "
                        "AND ops.seq = seen_batches.seq)")
        return removed

    # ------------------------------------------------------------ presence
    def report_presence(self, connection: Connection, message: dict) -> None:
        """Take a presence report (opt-in, per character and map) and broadcast it."""
        map_id, char_id, system_id = message.get("map"), message.get("char_id"), message.get("system_id")
        if map_id not in connection.maps or not isinstance(char_id, int) or isinstance(char_id, bool):
            return
        names = self.character_names(connection.account_id)
        if char_id not in names:
            connection.send({"t": "error", "map": map_id, "code": "forbidden",
                             "detail": "That character isn't linked to your account."})
            return
        entries = self.presence.setdefault(map_id, {})
        previous = entries.get(char_id)
        state = message.get("state") if message.get("state") in PRESENCE_STATES else None
        if previous and previous.connection_id == connection.id and time.monotonic() - previous.at < 1 \
                and previous.system_id == system_id and previous.state == state:
            return   # the same again within a second
        if system_id is None:                       # never limited: a character that stops sharing must disappear
            if entries.pop(char_id, None) is not None:
                self._broadcast_presence(map_id, {"char_id": char_id, "name": names[char_id], "system_id": None,
                                                  "at": iso(utc_now()), "afk": False, "state": None})
            return
        if not isinstance(system_id, int) or isinstance(system_id, bool) or (
                self.system_exists and not self.system_exists(system_id)):
            return
        if not connection.requests.allow():
            return
        entry = Presence(char_id, names[char_id], system_id, time.monotonic(), iso(utc_now()), connection.id,
                         state=state)
        entries[char_id] = entry
        self._broadcast_presence(map_id, self._presence_json(entry))

    def _presence_json(self, entry: Presence, now: float | None = None) -> dict:
        """Return a presence entry as it goes over the wire."""
        now = time.monotonic() if now is None else now
        return {"char_id": entry.char_id, "name": entry.name, "system_id": entry.system_id, "at": entry.at_iso,
                "afk": now - entry.at > PRESENCE_AFK_SECONDS, "state": entry.state}

    def presence_entries(self, map_id: str) -> list[dict]:
        """Return everyone shown on a map now."""
        return [self._presence_json(entry) for entry in self.presence.get(map_id, {}).values()]

    def _broadcast_presence(self, map_id: str, entry: dict) -> None:
        """Send one presence change to every socket on a map (all roles see presence)."""
        self.broadcast(map_id, {"t": "presence", "map": map_id, **entry})

    def expire_presence(self, now: float | None = None) -> int:
        """Drop presence whose socket has been gone 10 minutes; announce characters going AFK.

        Returns:
            The number of entries dropped.
        """
        now = time.monotonic() if now is None else now
        dropped = 0
        for map_id, entries in self.presence.items():
            for char_id, entry in list(entries.items()):
                if entry.gone_since is not None and now - entry.gone_since > PRESENCE_GONE_SECONDS:
                    del entries[char_id]
                    dropped += 1
                    self._broadcast_presence(map_id, {"char_id": char_id, "name": entry.name, "system_id": None,
                                                      "at": iso(utc_now()), "afk": False, "state": None})
                elif now - entry.at > PRESENCE_AFK_SECONDS and not entry.afk_sent:
                    entry.afk_sent = True
                    self._broadcast_presence(map_id, self._presence_json(entry, now))
        return dropped

    def drop_presence_of(self, account_id: int, map_id: str) -> None:
        """Remove a removed member's characters from a map's presence."""
        names = self.character_names(account_id)
        for char_id in names:
            if self.presence.get(map_id, {}).pop(char_id, None) is not None:
                self._broadcast_presence(map_id, {"char_id": char_id, "name": names[char_id], "system_id": None,
                                                  "at": iso(utc_now()), "afk": False, "state": None})


class PushGroup:
    """Collects the pushes that arrive in one turn of the event loop, so they are saved together."""

    def __init__(self, hub: Hub) -> None:
        """Collect for a hub."""
        self.hub = hub
        self._pushes: list[tuple[Connection, dict]] = []

    def add(self, connection: Connection, message: dict) -> None:
        """Run a push at the end of this turn of the loop."""
        self._pushes.append((connection, message))
        if len(self._pushes) == 1:
            asyncio.get_running_loop().call_soon(self.run)

    def run(self) -> None:
        """Run the pushes that are waiting. A socket whose push fails unexpectedly is closed, the others go on."""
        pushes, self._pushes = self._pushes, []
        if not pushes:
            return
        for connection, error in self.hub.push_all(pushes):
            log.error("a push failed", exc_info=error)
            connection.closed = True
            connection.deliver(None)
