# Threat model

- **Audience:** the owner, contributors and coding agents.
- **Scope:** what Homebound protects, from whom, and which control does it. The values of the controls are in [`controls.md`](controls.md), the parts themselves in [`architecture.md`](../architecture.md).
- **Kept current:** checked against `7da66b1` (2026-12-27). Update it when a part, a role or an outside service is added, or data crosses a new boundary.

## What is worth protecting

1. **Map contents.** Where a group lives and moves in wormhole space. An enemy who reads it can hunt them; one who changes it can strand them.
2. **Access.** Session tokens, invite codes, roles, and who owns a map.
3. **Money.** ISK balances, and the login of the character that receives payments.
4. **The players' computers.** The app reads chat logs, opens links and writes to the clipboard.
5. **The server staying up.** One process serves everyone.

## Who could attack

| Who | Can | Must not be able to |
|---|---|---|
| Anyone on the internet | reach `/login`, `/api` and `/ws` | read or change anything, or stop the server |
| A signed-in player | make maps, join with an invite | reach maps they aren't on, or use much more than their share |
| A viewer | read the map | change it |
| An editor | change the map | break it for the others, or change who is on it |
| A manager | invite and remove viewers and editors | make or remove managers, or see the owner's bills |
| A removed member | nothing | come back without a new invite |
| Another user of the same computer | see command lines and shared temporary folders | sign in as the player |
| The writer of a page or link the player opens | run a web page | use the player's session (it is never in a cookie) |
| Someone who takes over a library or a build tool | publish a bad version | get it into a release unnoticed |

The owner of the server, root on it, and malware running as the player are outside this model: they can already read everything Homebound can.

## Where data crosses a boundary

| Boundary | What could go wrong | What stops it |
|---|---|---|
| Browser → app (loopback login) | someone else finishes the login | the start page hands the link and a cookie to one browser only; the secret behind the state stays in the app (`homebound/sync/login.py`) |
| App → server, API | using another account's IDs | every route checks the session and the role; `tests/test_server_roles.py` tries every route for a map, account or session as eight kinds of user |
| App → server, socket | broken or huge messages | one strict reader (`message_from_text`), field checks (`FIELDS`), unpacking in small pieces, limits per socket and map |
| Member → server → other members | a value the others' apps can't store or show | the server checks what a map file can hold; the app skips an unreadable entry instead of losing the map |
| EVE → server | a forged login | the token's signature, issuer, audience and time are checked (`verified_claims`) |
| Server → Discord | links and mentions in players' text | markdown is escaped (`plain`) |
| Backup zip → app | a foreign backup redirects the session | the server address and the copy folder are never restored |
| GitHub → server | a bad release is installed | the release's commit has to be on `master`, which needs a merged pull request; signed tags can be required (`HB_DEPLOY_SIGNERS`) |
| Library → release | a changed library | `uv.lock` has hashes; actions and build tools are pinned; pip-audit runs weekly; releases carry a signed statement of where they were built |
