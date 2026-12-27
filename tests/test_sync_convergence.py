"""Clients of every protocol version that edit a map at the same time end with the same map.

It has its own file because it is the slowest test: with ``--dist loadfile`` a file runs in one process.
"""
import random

import pytest

from homebound.mapdb.store import Store
from homebound.sync.protocol import MIN_PROTOCOL, PROTOCOL
from homebound_server import hub as hub_module
from server_helpers import Harness, setup_map
from test_fast_paths import SYSTEMS, random_edit
from test_sync_gate import Install


@pytest.mark.parametrize("seed", range(40))
def test_clients_of_every_protocol_end_with_the_same_map(monkeypatch, seed) -> None:
    """Random edits at the same time, seen by the others late: in the end every client shows the server's map."""
    monkeypatch.setattr(hub_module.TokenBucket, "allow", lambda bucket: True)     # months of edits in a moment
    rng = random.Random(seed)
    harness = Harness()
    map_id, kira, bob = setup_map(harness)
    clients = [Install(harness, rng.choice([kira, bob]), str(index) * 8, map_id, protocol=version)
               for index, version in enumerate([*range(MIN_PROTOCOL, PROTOCOL + 1), PROTOCOL], start=1)]
    for client in clients:
        client.connect()
    for _ in range(12):
        for client in rng.sample(clients, rng.randrange(1, len(clients) + 1)):
            for _ in range(rng.randrange(1, 4)):
                random_edit(rng, client.store)
        if rng.random() < 0.7:
            for client in rng.sample(clients, len(clients)):
                client.pump()
    for _ in range(4):
        for client in clients:
            client.pump()

    def rows(store: Store) -> dict:
        return {"systems": {each.id: (each.parent_id, each.parent_id and each.hole_index, each.notes, each.custom_name, each.pinned)
                            for each in store.systems()},
                "connections": {(each.system_a, each.system_b): each.mass for each in store.connections()},
                "signatures": {(system, each.signature_id): each.name for system in SYSTEMS
                               for each in store.signatures(system)}}
    assert all(client.replica.outbox() == [] for client in clients)
    first = rows(clients[-1].store)
    for client in clients:
        assert rows(client.store) == first, client.protocol
    state = harness.service.hub.state(map_id)
    assert set(first["systems"]) == set(state.live_systems())
    assert set(first["connections"]) == {key for (kind, key), entity in state.entities.items() if kind == "connection"
                                         and entity.exists and all(state.live("system", end) for end in key)}
