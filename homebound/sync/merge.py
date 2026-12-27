"""Merging ops into the state of a map, shared by the client and the server (plan §3).

Every entity keeps, per field, the value and the stamp (``<hlc>@<client_id>``) of the op that set
it, plus the newest full-upsert stamp (``alive``) and the newest tombstone stamp (``dead``). An
entity exists while ``alive > dead``. Applying an op only ever keeps the higher stamp of each of
these, so it is commutative, associative and idempotent: replicas that saw the same ops agree,
whatever order they saw them in. The counters in ``protocol.MAX_FIELDS`` keep the highest value
instead of the newest, which has the same three properties.

On top of that the server checks a batch before it applies it (:func:`check_batch`): references
to systems that don't exist, cycles and taken ``(parent_id, hole_index)`` slots are rejected (first
to reach the server wins, plan §3 "Structural fields"). The same rule settles hole numbers given
twice in one system (:func:`settle_hole_numbers`).
"""
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from ..mapdb.store import HOLE_EPOCH
from .protocol import CREATED_FIELD, MAX_FIELDS, MAX_HOLE, Op, defaults_left_out, key_text, watched_ids

PLACEMENT = "placement"


@dataclass
class EntityState:
    """The merged state of one entity, tombstones included."""

    fields: dict[str, Any] = field(default_factory=dict)
    clocks: dict[str, str] = field(default_factory=dict)
    alive: str = ""
    dead: str = ""

    @property
    def exists(self) -> bool:
        """Whether the entity is live (its newest full upsert is newer than its newest delete)."""
        return self.alive > self.dead

    @property
    def placement(self) -> tuple:
        """A system's ``(parent_id, hole_index)``; ``(None, None)`` when unplaced."""
        value = self.fields.get(PLACEMENT)
        return tuple(value) if value else (None, None)

    def to_json(self) -> dict:
        """Return a JSON-friendly form (placement as a list)."""
        values = dict(self.fields)
        if PLACEMENT in values and values[PLACEMENT] is not None:
            values[PLACEMENT] = list(values[PLACEMENT])
        return {"f": values, "clocks": dict(self.clocks), "alive": self.alive, "dead": self.dead}

    @classmethod
    def from_json(cls, data: dict) -> "EntityState":
        """Build the state from :meth:`to_json` output."""
        values = dict(data.get("f", {}))
        if values.get(PLACEMENT) is not None:
            values[PLACEMENT] = tuple(values[PLACEMENT])
        return cls(values, dict(data.get("clocks", {})), data.get("alive", ""), data.get("dead", ""))


@dataclass
class Effect:
    """What applying an op changed in the visible map."""

    entity: str
    key: Any
    created: bool = False                       # it didn't exist before and does now
    deleted: bool = False                       # it existed before and doesn't now
    changed: dict[str, Any] = field(default_factory=dict)   # fields that took the op's value

    @property
    def visible(self) -> bool:
        """Whether a replica's map has to change."""
        return self.created or self.deleted or bool(self.changed)


def apply_op(state: EntityState | None, op: Op) -> tuple[EntityState, Effect]:
    """Merge one op into an entity's state.

    Args:
        state: The entity's current state, or None if it was never seen.
        op: The op.

    Returns:
        ``(new state, effect)``. The input state isn't changed.
    """
    # the values themselves are never changed in place, so copying the two dicts is enough
    new = (EntityState(dict(state.fields), dict(state.clocks), state.alive, state.dead) if state is not None
           else EntityState())
    existed = new.exists
    op_stamp = op.stamp
    changed: dict[str, Any] = {}
    if op.delete:
        new.dead = max(new.dead, op_stamp)
    else:
        if op.full:
            new.alive = max(new.alive, op_stamp)
        values = dict(op.fields)
        if op.has_placement:
            values[PLACEMENT] = tuple(op.placement) if op.placement else (None, None)
        for name, value in values.items():
            if (op.entity, name) in MAX_FIELDS:
                # a counter that only goes up: the highest value wins, whatever its stamp
                highest = max(value or 0, new.fields.get(name) or 0)
                if highest != new.fields.get(name):
                    changed[name] = highest
                new.fields[name] = highest
                new.clocks[name] = max(op_stamp, new.clocks.get(name, ""))
            elif op_stamp > new.clocks.get(name, ""):
                if new.fields.get(name) != value or name not in new.fields:
                    changed[name] = value
                new.fields[name] = value
                new.clocks[name] = op_stamp
    exists = new.exists
    effect = Effect(op.entity, op.key, created=exists and not existed, deleted=existed and not exists)
    if exists:
        # On a re-created entity every field counts as changed: a replica that dropped the row needs them all.
        effect.changed = dict(new.fields) if effect.created else changed
    return new, effect


class MapState:
    """All entities of one map, keyed by ``(entity, key)``. The server's in-memory model, and the tests'."""

    def __init__(self, entities: dict[tuple[str, Any], EntityState] | None = None) -> None:
        """Start from the given entities (empty by default)."""
        self.entities: dict[tuple[str, Any], EntityState] = dict(entities or {})
        self._system_ids: set[int] = set()                  # every system seen, deleted ones too
        self._signature_keys: dict[int, set[tuple]] = {}     # every signature seen, by its system
        for entity, key in self.entities:
            self._index(entity, key)

    def _index(self, entity: str, key: Any) -> None:
        """Note a new entity in the lookups."""
        if entity == "system":
            self._system_ids.add(key)
        elif entity == "signature":
            self._signature_keys.setdefault(key[0], set()).add(key)

    def system_ids(self) -> set[int]:
        """Return the ID of every system ever seen, deleted ones too."""
        return self._system_ids

    def signature_keys(self, system_id: int) -> set[tuple]:
        """Return the key of every signature ever seen in a system, deleted ones too."""
        return self._signature_keys.get(system_id, set())

    def signatures_of(self, system_id: int) -> list[tuple[tuple, EntityState]]:
        """Return the signatures ever seen in a system with their keys, deleted ones too."""
        return [(key, state) for key in sorted(self.signature_keys(system_id))
                if (state := self.get("signature", key)) is not None]

    def all_systems(self) -> list[tuple[int, EntityState]]:
        """Return every system ever seen with its ID, deleted ones too."""
        return [(key, state) for key in self.system_ids() if (state := self.get("system", key)) is not None]

    def get(self, entity: str, key: Any) -> EntityState | None:
        """Return an entity's state, or None if it was never seen."""
        return self.entities.get((entity, key))

    def live(self, entity: str, key: Any) -> bool:
        """Return whether an entity exists now."""
        state = self.get(entity, key)
        return bool(state and state.exists)

    def apply(self, op: Op) -> Effect:
        """Merge one op and return its effect."""
        before = self.get(op.entity, op.key)
        state, effect = apply_op(before, op)
        if before is None:
            self._index(op.entity, op.key)
        self.entities[(op.entity, op.key)] = state
        return effect

    def apply_batch(self, ops: Iterable[Op]) -> list[Effect]:
        """Merge ops in order and return their effects."""
        return [self.apply(op) for op in ops]

    def visible(self) -> dict[tuple[str, Any], dict]:
        """Return the live entities with their field values (what a replica's map shows)."""
        return {key: dict(state.fields) for key, state in self.entities.items() if state.exists}

    def live_systems(self) -> dict[int, EntityState]:
        """Return the live systems by ID."""
        return {key: state for key, state in self.all_systems() if state.exists}

    def overlay(self) -> "Overlay":
        """Return this state to try a batch on without touching it.

        The entities themselves are shared: :func:`apply_op` never changes one, it returns a new one.
        """
        return Overlay(self)


class Overlay(MapState):
    """A map state with changes on top of another one, which stays as it is. ``entities`` holds only the changes."""

    def __init__(self, base: MapState) -> None:
        """Start without changes."""
        super().__init__()
        self.base = base

    def get(self, entity: str, key: Any) -> EntityState | None:
        """Return an entity's state: the changed one, else the one below."""
        return self.entities.get((entity, key)) or self.base.get(entity, key)

    def system_ids(self) -> set[int]:
        """Return the ID of every system ever seen, deleted ones too."""
        return self.base.system_ids() | self._system_ids

    def signature_keys(self, system_id: int) -> set[tuple]:
        """Return the key of every signature ever seen in a system, deleted ones too."""
        return self.base.signature_keys(system_id) | super().signature_keys(system_id)

    def visible(self) -> dict[tuple[str, Any], dict]:
        """Return the live entities with their field values."""
        return {key: dict(state.fields) for key, state in (self.base.entities | self.entities).items() if state.exists}


# ---------------------------------------------------------------- server-side checks

class BatchRejected(Exception):
    """A batch that can't be applied (protocol §6). ``current`` lists the entities behind it."""

    def __init__(self, code: str, detail: str, current: list[tuple[str, Any]] | None = None) -> None:
        """Keep the error code, a readable detail and the keys of the entities in conflict."""
        super().__init__(f"{code}: {detail}")
        self.code, self.detail, self.current = code, detail, list(current or [])


def check_batch(state: MapState, ops: list[Op], system_exists: Callable[[int], bool] | None = None) -> MapState:
    """Check a batch against the current state and return the state it would lead to.

    Checks, in this order (protocol §6, steps 4 to 6): system IDs are real solar systems, references
    point to live systems, and placements make no cycle and take no slot another live system holds.

    Args:
        state: The map as the server has it.
        ops: The batch, already shape-checked by :func:`homebound.sync.protocol.batch_from_json`.
        system_exists: Whether an ID is a real solar system; None skips that check.

    Returns:
        The state after the batch (an overlay; ``state`` itself is not changed).

    Raises:
        BatchRejected: ``invalid`` for an unknown system, ``conflict`` for a reference or structure problem.
    """
    if system_exists is not None:
        for op in ops:
            for system_id in referenced_systems(op):
                if not system_exists(system_id):
                    raise BatchRejected("invalid", f"{system_id} is not a solar system")
    after = state.overlay()
    effects = after.apply_batch(ops)
    touched = {(op.entity, op.key) for op in ops if not op.delete}
    for entity, key in touched:
        if not after.live(entity, key):
            continue   # an update to something deleted: merged, but nothing to check
        ends = (key if entity == "connection" else (key[0],) if entity in ("signature", "ship") else ())
        missing = [end for end in ends if not after.live("system", end)]
        if missing:
            raise BatchRejected("conflict", f"{entity} {key} refers to a system that isn't on the map",
                                [("system", end) for end in missing] + [(entity, key)])
    moved = {effect.key for effect in effects
             if effect.entity == "system" and (PLACEMENT in effect.changed) and after.live("system", effect.key)}
    if not moved:
        return after
    systems = after.live_systems()
    slots: dict[tuple[int, int], int] = {}
    for system_id, system in systems.items():
        parent, hole = system.placement
        if parent is None or hole is None:
            continue
        if system_id in moved:
            continue
        slots[(parent, hole)] = system_id
    without_loop: set[int] = set()
    for system_id in sorted(moved):
        parent, hole = systems[system_id].placement
        if parent is None:
            continue
        if parent not in systems:
            raise BatchRejected("conflict", f"the parent of {system_id} isn't on the map",
                                [("system", system_id), ("system", parent)])
        if hole is not None:
            holder = slots.get((parent, hole))
            if holder is not None and holder != system_id:
                raise BatchRejected("conflict", f"hole {hole} of {parent} is already mapped",
                                    [("system", system_id), ("system", holder)])
            slots[(parent, hole)] = system_id
        if _has_cycle(systems, system_id, without_loop):
            raise BatchRejected("conflict", f"placing {system_id} under {parent} makes a loop",
                                [("system", system_id), ("system", parent)])
    return after


def settle_hole_numbers(state: MapState, ops: list[Op], after: MapState | None = None) -> tuple[list[Op], dict]:
    """Keep each hole number to the sig whose number reached the server first (owner, 2026-11-12).

    Two members who paste different new sigs in one system at the same time (or one of them offline)
    can give both the same bookmark number. The server sees the batches one after the other (its
    ``seq``), so the number stays with the sig that has it already and the sig of the later batch
    gets the next free number of that system. The same goes for a number that a hole of the system
    (a child placed there) already has, unless that child hangs off this very sig. And a sig that
    another member numbered first keeps that number when a batch made offline pastes it again with
    another one (a full upsert of a live sig): already synced numbers win over offline edits.

    Every client gets the changed number: the sender in ``ack.stamped``, the others in the ops,
    so all of them agree. Numbers the batch only moves between its own sigs (a return-hole swap) are
    left alone.

    Args:
        state: The map as the server has it before the batch.
        ops: The checked batch.
        after: The state after the batch, if the caller has it (:func:`check_batch` returns it).

    Returns:
        ``(ops, settled)``: the batch with the changed numbers (and the raised ``next_hole`` of each
        system concerned), and ``"signature:<key json>" -> {"hole_index": n}`` and
        ``"system:<key json>" -> the raised counters`` for the ``ack``.
    """
    numbered = [index for index, op in enumerate(ops)
                if op.entity == "signature" and not op.delete and op.fields.get("hole_index")]
    if not numbered:
        return ops, {}
    if after is None:
        after = state.overlay()
        after.apply_batch(ops)
    systems = {ops[index].key[0] for index in numbered}
    numbered_here = {op.key for op in ops if op.entity == "signature" and not op.delete and "hole_index" in op.fields}
    placed_here = {op.key for op in ops if op.entity == "system" and op.has_placement}
    numbers: dict[int, dict[str, int]] = {system_id: {} for system_id in systems}    # live sigs -> number
    holes: dict[int, dict[int, int]] = {system_id: {} for system_id in systems}      # live children -> hole
    links: dict[tuple[int, int], str | None] = {}                                     # (system, child) -> its sig
    highest = dict.fromkeys(systems, 0)                                               # every number seen, dead too
    for system_id in systems:
        for signature_key, entity_state in after.signatures_of(system_id):
            if number := entity_state.fields.get("hole_index"):
                highest[system_id] = max(highest[system_id], number)
                if entity_state.exists:
                    numbers[system_id][signature_key[1]] = number
    for key, entity_state in after.all_systems():
        parent, hole = entity_state.placement
        if parent in systems and hole:
            highest[parent] = max(highest[parent], hole)
            if entity_state.exists:
                holes[parent][key] = hole
        if key in systems:
            highest[key] = max(highest[key], entity_state.fields.get("next_hole") or 0)
    for system_id, children in holes.items():
        for child in children:         # the sig a hole hangs off, if the two are connected
            ends = (min(system_id, child), max(system_id, child))
            if (link := after.get("connection", ends)) is not None and link.exists:
                links[(system_id, child)] = link.fields.get("signature_a" if system_id == ends[0] else "signature_b")
    settled: dict[str, dict] = {}
    raised: dict[int, int] = {}
    ops = list(ops)
    for index in numbered:
        op = ops[index]
        system_id, signature_id = op.key
        number = op.fields["hole_index"]
        before = state.get("signature", op.key)
        current = before.fields.get("hole_index") if before is not None and before.exists else None
        if current == number:
            continue                     # not a new number
        if op.full and current:
            target = current             # pasted again offline: the number it got first stays
        else:
            taken = any(other != signature_id and held == number and (system_id, other) not in numbered_here
                        for other, held in numbers[system_id].items())
            taken = taken or any(hole == number and child not in placed_here and links.get((system_id, child)) != signature_id
                                 for child, hole in holes[system_id].items())
            if not taken:
                continue
            if highest[system_id] < MAX_HOLE:
                target = highest[system_id] = highest[system_id] + 1
                raised[system_id] = target
            else:                            # someone used the last number: take a free one
                used = {*numbers[system_id].values(), *holes[system_id].values()}
                target = next((free for free in range(1, MAX_HOLE + 1) if free not in used), number)
        ops[index] = op.with_fields(hole_index=target)
        numbers[system_id][signature_id] = target
        settled[f"signature:{key_text(op.key)}"] = {"hole_index": target}
    for system_id, counter in sorted(raised.items()):
        if after.live("system", system_id):
            sender = ops[numbered[0]]
            values = {"next_hole": counter}
            system = after.get("system", system_id)
            mark = (system.fields.get("hole_mark") or 0) if system is not None else 0
            if counter < HOLE_EPOCH and mark % HOLE_EPOCH < counter:
                values["hole_mark"] = mark - mark % HOLE_EPOCH + counter   # the same number in its epoch
            ops.append(Op("system", system_id, values, sender.hlc, sender.client_id))
            settled[f"system:{key_text(system_id)}"] = values
    return ops, settled


def referenced_systems(op: Op) -> list[int]:
    """Return the solar system IDs an op names (its key, ends and parent)."""
    ids = []
    if op.entity == "alias":
        ids.append(op.key)
    elif op.entity == "system":
        ids.append(op.key)
        if op.placement and op.placement[0] is not None:
            ids.append(op.placement[0])
    elif op.entity == "connection":
        ids.extend(op.key)
    elif op.entity in ("signature", "ship", "structure"):
        ids.append(op.key[0])
    elif op.entity == "setting" and op.key == "watched_systems":
        ids.extend(watched_ids(op.fields.get("value")) or [])
    return ids


def _has_cycle(systems: dict[int, EntityState], start: int, without_loop: set[int]) -> bool:
    """Return whether following parents from ``start`` comes back to a system already seen.

    ``without_loop`` holds systems known to lead to no loop, so a long chain is walked once; more are added.
    """
    seen: set[int] = set()
    current: int | None = start
    while current is not None and current in systems and current not in without_loop:
        if current in seen:
            return True
        seen.add(current)
        current = systems[current].placement[0]
    without_loop |= seen
    return False


def stamp_server_times(state: MapState, ops: list[Op], now_iso: str) -> tuple[list[Op], dict]:
    """Put the server's times into a batch (plan §3 "Server time").

    A new or re-created entity gets ``now_iso`` as its creation time; a full upsert of an entity
    that is already live keeps the creation time it has. A lifetime change gets ``lifetime_set_at``
    (cleared for stable).

    Returns:
        ``(stamped ops, stamped)`` where ``stamped`` maps ``"<entity>:<key json>"`` to the stamped fields,
        for the ``ack`` and ``ops`` messages.
    """
    stamped_ops, stamped = [], {}
    for op in ops:
        values = {}
        current = state.get(op.entity, op.key)
        if op.full and not (current and current.exists):
            # an older sender's full upsert lacks the newer fields: they start over, not where the delete left them
            left_out = defaults_left_out(op)
            if left_out:
                op = op.with_fields(**left_out)
        if op.full and op.entity in CREATED_FIELD:
            created_field = CREATED_FIELD[op.entity]
            if current and current.exists and current.fields.get(created_field):
                values[created_field] = current.fields[created_field]
            else:
                values[created_field] = now_iso
        if not op.delete and op.entity in ("connection", "signature") and "lifetime" in op.fields:
            current = state.get(op.entity, op.key)
            previous = current.fields.get("lifetime") if current and current.exists else None
            if not op.fields["lifetime"]:
                values["lifetime_set_at"] = None
            elif previous != op.fields["lifetime"] or not op.fields.get("lifetime_set_at"):
                values["lifetime_set_at"] = now_iso
            else:
                values["lifetime_set_at"] = current.fields.get("lifetime_set_at") if current else None
        if values:
            op = op.with_fields(**values)
            stamped[f"{op.entity}:{key_text(op.key)}"] = values
        stamped_ops.append(op)
    return stamped_ops, stamped
