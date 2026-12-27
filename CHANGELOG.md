# Changelog

- **Audience:** players using Homebound.
- **Scope:** what changed for players in each release, newest first. Written from the GitHub release notes and the finished plans in [`docs/plans/done/`](docs/plans/README.md); the code-level story is in git. A release's section is its GitHub release notes: `release.yml` fails for a tag with no section here.
- **Kept current:** checked against `be757e9` (2026-12-26). Every commit that changes what a player sees adds a line under "Unreleased".

Each section is headed `## <version> (<date>)` with the groups Added, Changed and Fixed. When a release is cut, rename "Unreleased" to the version and date, and add a fresh "Unreleased" above it.

## Unreleased

## 1.1.0 (2026-12-27)

### Changed

- Homebound is much faster on big maps. On a map with 500 systems, a jump shows up on another member's map in about 20 ms instead of 3 to 4 seconds, and your own map no longer freezes for a moment after each jump.
- Jumps are noticed the moment EVE writes them to the log, instead of up to a second later.
- Homebound uses almost no processor time while nothing happens.
- The Linux AppImage is about a third smaller.
- Signing in opens a page on your own computer first, and only the browser that opened it can finish the sign-in. If something else opens it too, Homebound asks you to start again.
- Removing a member, or giving them a lower role, also ends the open invites they could know. Managers no longer see invites that make managers.
- A character that enters or leaves an NPC corp has to sign in again, because characters are sold there. Without that, the seller of a character could still open the corp map of its buyer.
- A cloud map holds at most 16 MB. When it is full you can still delete things and shorten notes.
- Restoring settings from a backup keeps your sync server, the folders for backup copies and EVE's logs, and whether you share your location.
- Homebound writes warnings and crashes to `homebound.log` in its data folder, which helps when you report a problem.

### Fixed

- A missed payment no longer costs the other players in the same NPC corp their 7 days of grace.
- After mapping offline for long, edits could be lost when they built on others that were still being sent. The server now takes them all, in order.
- Two members' copies of a cloud map could keep different hole numbers for a system after both had scanned it at the same time, or after one deleted the system it hung under.
- An edit the server refused could stay on your copy of a cloud map if the connection dropped right after.
- Many security fixes in the app and the server, after a check against the OWASP standard.
- A map with more than about 150 systems could not be loaded by a new member of a cloud map.
- A map with more than 500 systems, connections and sigs together could not be made a cloud map.
- Two members' copies of a cloud map could stay different when one deleted a system while the other linked something to it: a connection or a position was missing until Homebound was restarted.

## 1.0.8 (2026-12-23)

### Changed

- Invite codes are longer (`INV-` and 12 characters). Codes you already sent still work.
- Signing a device out ends its connection at once.
- If a linked character may have been sold (it changed to an NPC corp), it gives no access to maps until it logs in again. Cloud account marks it with "log in with it again".

### Fixed

- Security: a character can only be linked to an account by the app that started the linking.
- Security: names, notes and tickers from other members are always shown as plain text.
- Security: a computer clock that is more than a day ahead can no longer lock a system on a cloud map. Homebound tells you to set the clock right.
- The Linux install script checks the download against the release's checksum.

## 1.0.7 (2026-12-02)

### Added

- **↩ Return hole to …** in the signature editor. It also works on a sig that isn't scanned yet.
- Settings → Signatures can copy the bookmark of the wormhole you just changed.

### Changed

- "Which sig did you take?" shows each sig's bookmark number and lists the sigs that fit first.
- Return hole bookmarks are `!RTB 12 ABC`; under chain · depth · position, `*A1a-3`.
- Marking the return hole frees its number. A new option in Settings → Naming moves the other sigs' numbers down.
- The overlay lists systems in bookmark order: A → Z, then 1 → 9.
- The route strip draws high-, low- and null-sec as squares, even through a wormhole.
- A system with no holes left numbers them from 1 again, on local and cloud maps.

## 1.0.6 (2026-11-16)

### Fixed

- The Homebound server now keeps the wormhole data it hands to new installs up to date. With 1.0.5 it kept serving the copy from 2026-11-08. Nothing changes in the app itself.

## 1.0.5 (2026-11-16)

### Changed

- The first start no longer fails when a community wormhole site is down (anoik.is was down on 2026-11-15). Homebound gets the statics and wormhole types from its own server, falls back to the sites themselves, and then to a copy that ships with the app.

## 1.0.4 (2026-11-15)

### Fixed

- Arch Linux (AUR package) and the source archive: Homebound 1.0.3 didn't start, because the design tokens were missing from the archive. The AppImage and the Windows builds of 1.0.3 were not affected. This release includes all fixes of 1.0.3.

## 1.0.3 (2026-11-14)

### Fixed

- A character you also played on a test server (Singularity, Thunderdome) showed up twice in the character list, both rows "online". Homebound now asks ESI which one is on Tranquility, removes the copy and ignores it from then on.
- Linux (AppImage): installing the KWin focus script from Settings failed because the helper tools loaded the AppImage's older libraries.

## 1.0.2 (2026-11-12)

### Fixed

- Linux: Homebound 1.0.1 didn't start (`No module named 'PySide6.QtNetwork'`). This release includes all fixes of 1.0.1, which couldn't be used on Linux.

## 1.0.1 (2026-11-12)

Homebound rebuilds its game data once after updating (about 100 MB).

### Added

- **Watched systems.** Add a system to the Watch section to be told when your chain gets within a set number of jumps of it, without being able to map from it. A connection you lost can be cut off without deleting its systems; the cut-off mark syncs to the other members of a cloud map.
- **Structure list.** Structures found with the combat probes are collected in a per-system list automatically.
- **Kill details.** The zKill activity of a system shows what was killed, not just how many kills there were.
- **Move several systems together.** Select several and drag them as one.
- **Gate connections.** Two systems that are also joined by a stargate are drawn with right-angle lines instead of the wormhole curve.
- **Return wormhole.** Mark a signature or wormhole as the way back right away; Homebound sets its type from the other side.
- **Copy bookmark text** also copies the signature ID and the class when one is known.
- **Remembered names.** A custom name you give a system is remembered and comes back when the system is added again.
- **Overlay shortcut.** Ctrl+Shift+O switches to the next overlay mode, also while EVE has focus (on Linux through KDE's global shortcuts), and the tray menu shows it.

### Changed

- The overlay shows only the systems one or two jumps around the character instead of growing with the chain, and its follow mode skips characters whose game client is closed.
- A "new" mark on a signature clears by itself after about 10 minutes.
- Combat-scan results are stored as ships, structures and so on instead of signatures under wrong groups.
- A damaged backup is marked in the list, and a damaged map is left out of a backup while every other map is still saved.

### Fixed

- Linux: the game data download failed with `CERTIFICATE_VERIFY_FAILED`.
- Linux: no icon in the app menu after install.
- Opening Homebound twice broke both windows; a second start now raises the first.
- Delete removed only one of several selected systems.
- System names and hole numbers could change after they were given.
- Some signature groups wouldn't collapse.
- The tray menu had no overlay Off option.
- The online dot in the character list wasn't reliable.
- A corrupt map, a bad `settings.json`, a badly named log file or a path containing `#` or `?` could stop the app or leave an empty backup; each is handled now.

## 1.0.0 (2026-11-08)

### Added

- **Cloud sync.** Turn any map into a cloud map from the **Cloud** menu and share it live with your corp, alliance or friends. Members see each other's jumps, signatures, notes and hole details as they happen.
- **Works offline.** The map is still a local file. Without a connection you keep mapping, and changes are merged when you're back; for the same field the newer edit wins.
- **Sign in with EVE.** Homebound asks for no ESI scopes and can't read your wallet, mail or assets. Alts can be linked to one account.
- **Roles and invites.** Owner, managers, editors and viewers have their own rights. Invite codes have a lifetime and a number of uses. Members can show where their characters are on the shared map.
- **Corp maps** are paid for by the corporation and owned by its CEO. Members who leave the corp are removed automatically.
- **Who may join.** Limit a map to certain alliances, corporations or characters; invite codes then only work for them.
- **Pricing** is paid in ISK per 30 days, with 3 seats per map: 100M for your first map, 50M for the second, 25M for the third, free from the fourth, plus 25M, 15M or 5M for each extra seat. The first map can start a 3-day free trial. The local mapper stays free and needs no login.

### Changed

- Update over 0.1 by installing over it; maps, settings and backups are kept.

## 0.1.0 (2026-11-04)

First public beta.

### Added

- Automatic jump mapping from the Local chat logs, and system naming (numeric, `A1a`, letter-led).
- Signature pasting with rescan tracking, and mass, lifetime and size per hole.
- An in-game overlay.
- Routes to the trade hubs and your own destinations, including EVE-Scout's Thera and Turnur connections.
- Daily backups with Undo, and several maps.
- Packages: an AppImage for Linux, and an installer and portable zip for Windows (unsigned, so SmartScreen warns on first start).
