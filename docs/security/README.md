# Security

- **Audience:** the owner, contributors and coding agents.
- **Scope:** the way into the security documents. How to report a problem is in [`SECURITY.md`](../../SECURITY.md).
- **Kept current:** checked against `7da66b1` (2026-12-27). Update it when a document is added here.

| I want to… | Read |
|---|---|
| Know who could attack what, and what stops them | [`threat-model.md`](threat-model.md) |
| Look up a limit, key, timeout, log event or rule | [`controls.md`](controls.md) |

Checks that run with every change: the role table (`tests/test_server_roles.py`), a small fuzz run (`tests/test_fuzz_protocol.py`), and pip-audit and bandit (`.github/workflows/security.yml`, also weekly). The long fuzz run is `uv run python tools/fuzz_protocol.py --messages 1000000`; run it after a change to the protocol, the hub or the socket.
