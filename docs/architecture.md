# Architecture

- **Audience:** someone who does not know the code yet: the owner, contributors and coding agents.
- **Scope:** how the parts of Homebound fit together, what each owns and what it must never do. The file behind a feature is in [`code-map.md`](code-map.md); how to use the app is in the [user guide](user/README.md).
- **Kept current:** checked against `be757e9` (2026-12-26). Update it when a part is added or removed, when data starts to flow a new way, or when the sync protocol number changes (now protocol 3, the oldest accepted is 1).

## The parts

Homebound is a desktop app that works alone. An optional sync server lets a group share one map. Everything the app needs about the game world comes from a data file it builds once.

```mermaid
flowchart LR
    logs["EVE Local chat logs"] --> watcher["Log watcher<br/>homebound/logs"]
    paste["Probe scanner paste"] --> sigs["Signature parser<br/>homebound/mapping"]
    watcher --> tracker["Tracker and naming<br/>homebound/mapping"]
    sigs --> tracker
    universe[("universe.sqlite<br/>systems, gates, statics")] --> tracker
    tracker --> store[("Map database<br/>one SQLite file per map")]
    store --> state["AppState<br/>homebound/ui/state.py"]
    state --> ui["Main window and map"]
    state --> overlay["Overlay"]
    zkill["zKillboard"] --> state
    scout["EVE-Scout"] --> state
    esi["ESI"] -->|"only for a shared name"| state
    state <--> sync["Sync client<br/>homebound/sync"]
    sync <-->|"WebSocket, protocol 3"| server["Sync server<br/>homebound_server"]
    sde["EVE SDE, Wanderer, anoik"] -->|"built once"| universe
```

Read the diagram left to right: log lines and pastes turn into map changes; the map database is the single place a map lives; the UI and the overlay only show what the database holds.

## Each part

### Desktop client: log watcher, mapping, map database

- **Owns:** reading the Local logs (`homebound/logs/`), turning jumps and pastes into map changes (`homebound/mapping/`: tracker, naming, signature parser, chain), and storing the map with undo and change recording (`homebound/mapdb/store.py`).
- **Never:** needs an EVE login. The client does not call ESI. It learns where a character is only from the chat logs.
- **Never:** lets a UI class write to the database directly. Changes go through `Store`, so undo and sync see them.
- The log watcher reacts to file change events (`QFileSystemWatcher`); a slow poll catches what isn't reported. `Store` keeps the systems and connections it has read until something is written to the file, so views can ask for them as often as they like. The records it returns are shared: never change one.
- Files: [code-map §3 and §4](code-map.md#3-features-and-where-they-live).

### Static data: the universe file

- **Owns:** `universe.sqlite`, a read-only database of systems, classes, gates, effects, statics and wormhole types. `homebound/universe/build_static.py` builds it once: systems, gates and effects from the EVE SDE (CCP's download), statics and wormhole types from the **wormhole data**, a merge of the Wanderer and anoik.is statics and whtype.info. Where Wanderer and anoik disagree on a system's statics, zKillboard breaks the tie and the answer is pinned in `data/statics_resolved.json`.
- The build takes the wormhole data from the first of three places that answers with a file that passes `validate_wormhole_data`: the sync server (`GET /api/static-data/wormhole-data.json`, merged there daily), the community sources merged on the client, and the snapshot `data/wormhole_data.json` shipped in the package. So a first start works while a community site is down ([plan](plans/done/plan-own-wormhole-data.md)). The server's own build uses `--from-sources`, so it never asks itself.
- **Never:** is shipped in a package. The SDE is CCP's, so each install builds it on first start. Only the wormhole data snapshot and the pinned statics ship.
- Files: [code-map §4](code-map.md#4-modules-package-by-package), [data on disk](code-map.md#6-data-on-disk).

### UI and overlay

- **Owns:** the main window, the map scene, the docks and dialogs (`homebound/ui/`), the theme (`homebound/theme/`) and the overlay window. `AppState` (`homebound/ui/state.py`) owns the store, the universe, the tracker and the background workers, and tells the widgets what changed through Qt signals.
- **Never:** holds logic that could live lower. The packages below `ui/` do not import Qt widgets, so they can be tested without a window.
- The overlay follows the focused EVE client through `homebound/platform/` (a KWin script on Plasma, X11 tools, or the Windows API).
- After a map change the scene compares each node and edge with the store and touches only what differs (`MapScene.rebuild`). Whatever a node shows has to be part of that comparison (`NodeDetails`), or it won't be repainted.
- Files: [code-map §1 and §3](code-map.md#1-layers-at-a-glance).

### External services: zKillboard, EVE-Scout and ESI

- **Owns:** two optional lookups, `homebound/zkill.py` (kill activity for systems in visible chains, one request per second, cached 10 minutes) and `homebound/eve_scout.py` (public Thera and Turnur connections for routes, every 5 minutes), and one check, `homebound/esi.py`. All three go through `homebound/http.py`.
- **ESI** (EVE's public web API, no login) is asked only when two character IDs in the logs share a name. A character copied to a test server (Singularity, Thunderdome) gets another ID but writes its Local logs to the same folder under the same name. ESI only knows Tranquility, the live server, so the ID it knows under that name stays and the others are deleted from the map and ignored for good (`Settings.ignored_characters`). While no name is shared, nothing is asked.
- **Never:** sends anything about the user or the map; the ESI check sends only the two character IDs. zKill and EVE-Scout can be turned off in Settings, and the app works without all three.

### Sync server and protocol

- **Owns:** shared cloud maps. Clients send operations (per-field changes with a hybrid logical clock); the server merges them last-writer-wins per field and broadcasts the result. Code shared by both sides lives in `homebound/sync/` (`protocol.py`, `merge.py`, `hlc.py`), so both merge the same way. The server (`homebound_server/`) also holds accounts through EVE SSO, billing by ISK payment to a receiving character, and presence, and serves the merged wormhole data for the clients' first-start build (public, no sign-in; see the static data section above).
- **Never:** is required. A local map never touches the network. A client that cannot reach the server keeps working and resends its outbox when it reconnects.
- The server saves all pushes that arrive in one turn of its event loop in one transaction, and only then answers and broadcasts them (`Hub.push_all`). A broadcast is encoded, compressed and framed once for all sockets (`homebound_server/frames.py`); what goes over the wire is the same as before. Roles and billing states are looked up again after every write to the database and in every new second.
- A protocol change deploys the server first, then the client is released. The server deploys itself from a published GitHub release, but only one that bumps `VERSION` in `homebound_server/service.py`; a client-only release leaves it alone ([`homebound_server/CLAUDE.md`](../homebound_server/CLAUDE.md)). The wire format is in [`plans/done/sync-protocol.md`](plans/done/sync-protocol.md), the design in [`plans/done/cloud-sync-plan.md`](plans/done/cloud-sync-plan.md) and the operation in [`plans/done/hosting-hetzner.md`](plans/done/hosting-hetzner.md).
- Files: [code-map §5](code-map.md#5-cloud-sync).

### Packaging

- **Owns:** the PyInstaller folder build, the AppImage and AUR package on Linux, the Inno Setup installer and portable zip on Windows (`packaging/`), built by `.github/workflows/release.yml` on a `v*` tag. Releases use the tag's section of `CHANGELOG.md` as notes.
- **Never:** bundles `universe.sqlite` or other game data.
- Files: [code-map §7](code-map.md#7-packaging-tooling-and-ci), [`packaging/README.md`](../packaging/README.md).
