# Security controls

- **Audience:** the owner, contributors and coding agents.
- **Scope:** the rules and values behind the security of the app and the server, each with the place in the code that sets it. Why they exist is in [`threat-model.md`](threat-model.md); the server's setup is in the [hosting plan](../plans/done/hosting-hetzner.md).
- **Kept current:** checked against `7da66b1` (2026-12-27). Update it in the commit that changes a limit, key, role, service or log event.

## Ways to sign in

Homebound has no passwords. EVE's login proves who someone is, and whether it asks for a second factor is set in the player's EVE account. A fake login exists only in dev mode (`--dev`).

| Way | For | Strength |
|---|---|---|
| Browser, back to the app over loopback | players | state, a secret that stays in the app, a cookie for one browser, a code that works once within 60 s |
| Browser, code pasted into the app | players whose browser can't reach the app | the same, without the cookie; the page warns never to pass the code on |
| Adding a character | signed-in players | a link code (10 min, once), claimed only by the session that asked for it |
| Receiver link | the owner of the server | a one-time key from the admin tool (10 min); only the configured character is accepted |

The server checks EVE's token with EVE's public keys: RS256, EVE as the issuer, our application and "EVE Online" as the audience, the expiry, and a character as the subject.

## Sessions

- A token is 256 random bits; the server keeps only its SHA-256 hash. The app keeps it in the system keyring, or in a file only the user can read.
- A session ends 90 days after its login, however much it is used. An account may have any number of devices; they are listed and can be signed out one by one.
- A login that is due can be put off once, for 36 hours.
- A character that moved to an NPC corp may be sold there. It has to log in again after it enters and after it leaves, before it gives access, and adding another character doesn't change that.
- Signing out ends the session and its sockets at once; a request that is still arriving is refused. A suspension or a due login takes effect at the next request or edit, and closes the socket within 30 seconds. `homebound-server admin revoke <account|all>` signs devices out.

## Who may do what

The rule is the table in `tests/test_server_roles.py`; a new route fails the test until it is in there.

| | Viewer | Editor | Manager | Owner |
|---|---|---|---|---|
| Read the map, the members and their characters, and the access list | yes | yes | yes | yes |
| Edit the map | | yes | yes | yes |
| Naming scheme | | | yes | yes |
| Home system, delete the map | | | | yes |
| Invite and remove viewers and editors; change the access list | | | yes | yes |
| Invite or remove managers, also through the access list, and see invites that make managers | | | | yes |
| Price of the map | | | this map | all their maps |

Decisions about a map use the account, its role, the access list (characters, corporations, alliances), the billing state, and whether a character may have been sold. Two more things count for everyone: the time (sessions, codes, invites and paid time end) and the network address (the login and socket [limits](#limits), nothing else). Where somebody is, which device they use and how they behave change nothing. Removing a member ends the map's open invites; lowering a role ends those above the new one.

## Limits

| What | Limit | Where |
|---|---|---|
| Logins and code exchanges per address | 10 a minute; an IPv6 /64 counts as one address | `LOGINS_PER_MINUTE` |
| Wrong invite codes per account | 10 a minute | `WRONG_INVITES_PER_MINUTE` |
| Sockets per account; sockets of an address that haven't said hello | 5; 20, for 10 s each | `SOCKETS_PER_ACCOUNT`, `WAITING_SOCKETS_PER_ADDRESS` |
| Edits per socket | 20 at once, then 5 a second; more wait in order, up to 1 MB (320 KB once all sockets hold 32 MB); after that the socket ends and the app sends the rest in the next one; 500 changes each | `BURST`, `SUSTAINED`, `MAX_HELD_BYTES`, `MAX_BATCH_OPS` |
| Joins and presence reports per socket | 60 at once, then 5 a second | `REQUEST_BURST` |
| One message | 256 KB; the first one, and any that is not an edit, 4 KB | `MAX_MESSAGE_BYTES` |
| Messages waiting for a slow client | nothing more is read from it at 200, dropped at 1,000, or when it reads less than 64 KB in 30 s | `READ_AHEAD`, `MAX_UNSENT`, `SLOW_SECONDS` |
| Request body | 16 KB in 15 s; a map upload 8 MB in 120 s | `MAX_SMALL_BODY_BYTES`, `MAX_BODY_BYTES` |
| Edits per session | 4 MB at once, then 20 KB a second; more wait as above | `WRITE_BURST`, `WRITE_SUSTAINED` |
| Kept edits per map | 16 MB, 10,000 batches, 7 days | `TAIL_MAX_BYTES`, `TAIL_MAX_OPS`, `TAIL_DAYS` |
| New maps | 20 an hour per account; one upload at a time; all uploads together 32 MB, then the oldest ends | `UPLOADS_PER_HOUR`, `UPLOADS_MAX_BYTES` |
| Maps waiting for slow readers | 48 MB together; then who has been slow for longest (10 s or more) is dropped | `UNREAD_MAX_BYTES`, `BEHIND_SECONDS` |
| Maps in memory | about 64 MB; the ones used least recently leave | `STATES_MAX_BYTES` |
| One map | 20,000 entries and 16 MB | `MAX_ENTITIES_PER_MAP`, `MAX_MAP_BYTES` |
| Refused edits remembered per socket (a hash and the code each) | 1000 | `MAX_REFUSED` |
| Names and IDs that EVE is asked for (access lists) | 10 a minute per account; none while EVE allows the server 60 or fewer more errors, so that its jobs go on | `LOOKUPS_PER_MINUTE`, `ERRORS_KEPT` |
| Other API requests per session | 600 a minute | `READS_PER_MINUTE` |
| Requests that change something, and exports, per session | 120 a minute | `CHANGES_PER_MINUTE` |
| A backup being restored | a `.zip` with 10,000 files and 8 GB at most; 4 MB of settings, 512 MB per map; all unpacked. Anything else is refused | `check_archive`, `MAX_TEXT_BYTES`, `MAX_MAP_FILE_BYTES` |
| Maps per payer; access entries per map | 6 unless raised; 50 | `map_limit`, `MAX_ENTRIES` |

Players who share one IPv4 address share its login limit.

## Input

Every message and body goes through `message_from_text`, which refuses broken JSON, NaN, nesting that is too deep and half characters. The fields of each entity, with type, range and length, are `FIELDS` in `homebound/sync/protocol.py`; `NEVER_EMPTY` and `NEEDED` say what a value can't do without. Times are ISO 8601 with a time zone. SQL takes values only as parameters; the table and column names in it are constants. Text of other members is shown as plain text.

## Keys and secrets

| Secret | Protects | Kept | Change it |
|---|---|---|---|
| TLS certificate | all traffic | the proxy | by itself (ACME) |
| EVE application secret | logins | `/etc/homebound/env` | once a year, and at once if it leaks |
| `HB_TOKEN_ENC_KEY` (Fernet: AES-128-CBC with HMAC-SHA256) | the receiver's refresh token in the database | same | once a year; link the receiver again after it |
| Backup key (age: X25519, ChaCha20-Poly1305) | backups | same, and the password manager | once a year; keep the old one while its backups exist |
| Object storage keys, Discord webhook | backups, the admin channel | same | once a year, and at once if they leak |
| SSH key for signing release tags (ed25519) | what the server installs, once `HB_DEPLOY_SIGNERS` is set | the owner's computer | when that computer is replaced or lost |
| Session tokens, one-time codes | accounts | hashed (SHA-256) | they expire |

The rules for them, after NIST SP 800-57:

- **Made** by the tool they are for (`Fernet.generate_key`, `age-keygen`, `ssh-keygen`, EVE's developer site), never by hand.
- **Held** only by the owner of the server, and by the service that uses them. They are never sent to anyone or put in the repository, a chat or a log.
- **Used** for one purpose each, and for no longer than the last column says.
- **Replaced** at once when they leak: the new one goes in first, then the old one is revoked where it was made (EVE's developer site, the storage provider, Discord).
- **Destroyed** when nothing needs them any more: deleted from the server and the password manager. An old backup key goes with its last backup.

Random values come from Python's `secrets`. Homebound contains no cryptography of its own. The libraries are `cryptography` (Fernet, RSA signatures) and the system's TLS. Of these, RSA, X25519 and the key exchange of TLS would fall to a large quantum computer. EVE and the proxy decide about two of them; age has a post-quantum mode that the backup key can move to.

## Data

| Class | What | Rules |
|---|---|---|
| Secret | everything in the table above | never in logs, URLs of ours, or the repository; encrypted or hashed in the database |
| Private | map contents, character links, payments, addresses | only for members or the account itself; TLS; encrypted backups; deleted as the [privacy policy](../legal/datenschutz.en.md) says |
| Internal | logs, admin events | the owner of the server only; TLS to Discord, which gets the admin events |
| Public | wormhole data, the health check | no login |

API answers carry `Cache-Control: no-store`. Signed-out sessions are deleted after 30 days, expired ones after a year, and invites within a day after they end. Payments and the mails about them stay as long as the account, and 12 months after it is deleted. Of a deleted map only its name is left, for 12 months. Live positions are never stored.

## Outside services

| Who calls | Service | Waits | If it fails |
|---|---|---|---|
| Server | EVE login and ESI | 20 s | the login fails and is started again; jobs try again at the next run |
| Server | Discord, healthchecks.io | 10 s | a message is tried up to 20 times, once per run of the job; the ping is skipped |
| Server | EVE mails | 20 s | up to 5 times, once per run of the job, then the owner is told |
| Server | wormhole sources (Wanderer, anoik.is, whtype.info) | up to 10 min for a file, 20 s for whtype.info | the last download stays |
| Server | SQLite | 5 s for a lock | the edit isn't confirmed, and the app sends it again |
| App | the sync server | 20 s | keeps working offline; connects again after 1 s, then twice as long each time up to 60 s, ±30% |
| App | zKillboard, EVE-Scout, ESI | 30 s | the part of the window stays empty or old |
| App | CCP's static data | 10 min | the last download stays |

A call that fails isn't repeated at once, except where the table says so: the next try comes with the next run of the job, the next update of the window, or the player's next click. Connections are closed after each download, and the ones to EVE and Discord are kept open and used again.

Calls to EVE that a player starts run beside the event loop, so a slow answer holds up nobody else. The addresses are fixed in the code; only the sync server can be changed, in the settings file.

## Logs

The server writes to the journal, in UTC. Lines of `homebound.security` are JSON with the event, the account, the network it came from and the path: `signed_in_at_eve` (the browser came back from EVE), `signed_in`, `sign_in_refused`, `login_limited`, `login_deferred`, `signed_out`, `device_signed_out`, `account_deleted`, `character_removed`, `receiver_linked`, `receiver_refused`, `allowed` (every API request that was answered, with its path), `connected` (a socket said who it is), `joined` (a map opened over a socket), and `refused` (no session, no right, a value or step that isn't allowed, a wrong invite code, another web page, or too many requests; for a socket once a minute per map and reason). Who made an edit is in the database as long as the edit itself is kept there. `homebound.server` has jobs, admin events (only the kind and number, not names or amounts) and errors, `uvicorn` the requests. Codes and tokens are cut out. The proxy, `hb-deploy` and Litestream write to the journal too; the proxy must not log query strings, which hold login codes. Logs are kept for 14 days and read only by the owner of the server. The app writes warnings and uncaught errors to `homebound.log` in its data folder, also in UTC (at most 2 MB).

## Browser pages

The login pages are plain HTML with one style, allowed by its hash. They work without scripts or cookies. They ask browsers for HTTPS only (HSTS), no framing, no type guessing and no referrer; a browser that ignores these still gets a page that has no session in it. The socket refuses pages of other sites.

## Libraries and fixes

`uv.lock` pins every library with its hash, from PyPI only. Every release has a list of them (SBOM) and a signed statement of the workflow and commit that built it: `gh attestation verify <file> --repo luto2/homebound`.

| Severity of a known hole | Fixed within |
|---|---|
| critical, or already used by attackers | 2 days |
| high | 7 days |
| medium | 30 days |
| low | the next release, at most 90 days |

Libraries are updated at least every three months. The parts that need the most care are those that read what others send: `websockets` and `uvicorn` (every connection), `json` and `zipfile` (messages, backups), PySide6 (names and notes on the map), and `cryptography`. Expensive work, which could be used to slow the server down: loading a whole map (join), a map upload, the export of an account (sent in small pieces), and EVE lookups (in their own two threads). The numbers are [above](#limits).
