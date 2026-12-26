# Speed work of 2026-12-26: before and after

- **Audience:** the owner and coding agents who want to know what was made faster, by how much, and what limits the rest.
- **Scope:** a point-in-time measurement of the client, the server, the tests and the AppImage. How the parts work now is in [`docs/architecture.md`](../architecture.md); how to run the benchmark is in the README's [Development section](../../README.md#development).
- **Kept current:** archived, not updated. Written 2026-12-26; "before" is `be757e9`.

## Results

Measured with `tools/benchmark.py` on one Linux desktop: a map with 500 systems, 50 connected members and
5,000 old chat logs. Server, app and members run as separate processes on that computer, so there is no
internet delay in these numbers.

| Measure | Before | After | Target | Met |
|---|---|---|---|---|
| Jump to a second member's map, p95 | 4,438 ms | 18 to 20 ms (3 runs of 40 jumps) | under 25 ms | yes |
| The same, p50 | 2,856 ms | 13 ms | | |
| Processor time of an idle client | 49.6 ms per second | 0.5 ms per second | 80% less | yes |
| Pushes per second, delivered to everyone | 752 | 7,979 (10.6 times) | 50 times as many | no |
| Import of the map window | 170 to 174 ms | 142 ms | half | no |
| Test suite | 41.0 s, 1,721 tests | 8.6 s, 1,843 tests, 8 processes | under 10 s | yes |
| AppImage | 73.2 MB (1.0.8) | about 49.1 MB, estimated | under 50 MB | see below |

The AppImage figure comes from repacking the contents of the published 1.0.8 image with the new settings.
The real one needs a build on GitHub's runners.

## The two targets that can't be met

**50 times the pushes.** That leaves 26.6 µs for each push. Measured one at a time, the work that can't be
left out takes 19.9 µs: reading the JSON 3.0, writing it 5.4, SQLite without the commit 5.9 and compressing
one broadcast 5.7. That leaves under 7 µs for checking, merging and access rights, and for writing to 50
sockets, all in one Python process. More would take several processes or a server in another language. A
socket may send 5 pushes a second for long, so 50 busy members make 250.

**Half the import time.** The Qt classes that the map window needs take 86 to 87 ms to import on their own,
and 104 ms with the standard library modules. The target was 85 ms.

## Old and new clients together

Real 1.0.8 clients and new clients edited one map at random against the new server, over real sockets: 40
runs and then 24 again, each with two old and two new clients.

| Client | Ended with the server's map |
|---|---|
| New | 128 of 128 |
| 1.0.8 | 103 of 128 |
| 1.0.8, with only 1.0.8 clients and the old server (1.3.1) | 133 of 160 |

So the old clients differ about as often as they did before (80% and 83% ended the same). The cause is a bug in the old client: a
connection or sig that arrived while its system was missing was never shown again. It is fixed in the new
client. The target "old and new clients end with identical maps" holds for new clients only.

## The review

Two agents of a second model tried to break the changes, one the server and one the client. They found eight
bugs in them, among them a crash when typing into the find field while the map changed. All are fixed, each
with a test (`tests/test_fast_paths.py`, `tests/test_fast_server.py`); the slow upload check was only timed.
