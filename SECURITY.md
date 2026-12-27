# Security policy

- **Audience:** anyone who found a security problem in Homebound.
- **Scope:** how to report one and what happens then. What the project does about security is in [`docs/security/`](docs/security/README.md).
- **Kept current:** checked against `7da66b1` (2026-12-27). Update it when the way to report or the supported versions change.

**Please don't open a public issue.** Report it privately through GitHub: [Security → Report a vulnerability](https://github.com/luto2/homebound/security/advisories/new). Say what someone could do, how to repeat it, and which version you used.

- The latest release of the app and the server behind `homebound.luthopian.de` get fixes. Older versions don't.
- Please test against your own server on your own computer (`homebound-server --dev serve`), not against the live one or other players' accounts.
- Time frames for a fix are in [`docs/security/controls.md`](docs/security/controls.md#libraries-and-fixes).
