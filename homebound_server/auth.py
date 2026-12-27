"""Accounts, characters, sessions and the SSO login round trip (plan §6)."""
import hashlib
import hmac
import secrets
from collections.abc import Callable
from datetime import timedelta

from homebound.sync.protocol import PROOF_PREFIX, proof_state

from .db import Database, iso, stored_time, utc_now
from .esi import SsoCharacter, is_npc_corp

SESSION_DAYS = 90
DEFER_HOURS = 36
LOGIN_CODE_SECONDS = 60
PENDING_LOGIN_MINUTES = 10
LINK_CODE_MINUTES = 10


class AuthError(Exception):
    """A login or session problem; ``code`` is the protocol error code."""

    def __init__(self, code: str, detail: str = "") -> None:
        """Keep the error code (``unauthorized``, ``relogin_due`` …) and a readable detail."""
        super().__init__(detail or code)
        self.code = code


def token_hash(token: str) -> str:
    """Return the stored form of a secret (tokens and codes are kept only as hashes)."""
    return hashlib.sha256(token.encode()).hexdigest()


def new_secret(size: int = 32) -> str:
    """Return a random URL-safe secret."""
    return secrets.token_urlsafe(size)


class Auth:
    """Logins, sessions and linked characters."""

    def __init__(self, database: Database, events=None) -> None:
        """Use the server database; ``events`` gets admin notifications (trial refusals …)."""
        self.db = database
        self.events = events
        self.on_revoked: Callable[[], object] = lambda: None     # sessions ended: their sockets have to close

    # ------------------------------------------------------------ SSO round trip
    def start_login(self, port: int | None, client_state: str, link_code: str | None = None) -> str:
        """Remember a login that is about to go to EVE and return the state to send there.

        Args:
            port: The app's loopback port, or None to show a code to paste instead.
            client_state: The app's own random state, echoed back to it.
            link_code: A code from :meth:`create_link_code` to add an alt to that account.

        Raises:
            AuthError: ``invalid`` for a bad port or state, ``unauthorized`` for a bad link code.
        """
        if port is not None and not 1024 <= port <= 65535:
            raise AuthError("invalid", "bad port")
        if not client_state or len(client_state) > 200:
            raise AuthError("invalid", "bad state")
        link_account = None
        if link_code:
            row = self.db.one("SELECT account_id, expires_at FROM link_codes WHERE code_hash=?",
                              (token_hash(link_code),))
            if not row or stored_time(row["expires_at"]) < utc_now():
                raise AuthError("unauthorized", "the link code has expired")
            self.db.execute("DELETE FROM link_codes WHERE code_hash=?", (token_hash(link_code),))
            link_account = row["account_id"]
        state = new_secret(24)
        self.db.execute("DELETE FROM pending_logins WHERE created_at < ?",
                        (iso(utc_now() - timedelta(minutes=PENDING_LOGIN_MINUTES)),))
        self.db.execute("INSERT INTO pending_logins (state, port, client_state, link_account, created_at) "
                        "VALUES (?,?,?,?,?)", (state, port, client_state, link_account, iso(utc_now())))
        return state

    def require_pending(self, state: str) -> dict:
        """Return the login that is waiting for this SSO state.

        Raises:
            AuthError: ``invalid`` if the state is unknown or old.
        """
        pending = self.db.one("SELECT * FROM pending_logins WHERE state=?", (state,))
        if not pending or stored_time(pending["created_at"]) < utc_now() - timedelta(minutes=PENDING_LOGIN_MINUTES):
            raise AuthError("invalid", "This login has expired. Please start again from the app.")
        return dict(pending)

    def take_pending(self, state: str) -> dict:
        """Return the login that is waiting for this SSO state, and end the wait: a state works once.

        Raises:
            AuthError: ``invalid`` if the state is unknown or old.
        """
        with self.db.transaction():
            pending = self.require_pending(state)
            self.db.execute("DELETE FROM pending_logins WHERE state=?", (state,))
        return pending

    def finish_login(self, state: str, character: SsoCharacter, corp_id: int | None) -> tuple[int | None, str, str]:
        """Do :meth:`take_pending` and :meth:`finish_taken`."""
        return self.finish_taken(self.take_pending(state), character, corp_id)

    def finish_taken(self, pending: dict, character: SsoCharacter, corp_id: int | None) -> tuple[int | None, str, str]:
        """Handle the SSO callback: find or create the account and hand out a one-time code.

        An alt isn't linked here: whoever follows a link URL would otherwise put their character on the
        account of the one who sent it. :meth:`exchange_code` links it once the app that started the
        linking claims the code with its own session.

        Args:
            pending: The login that was waiting for the state EVE sent back.
            character: Who logged in.
            corp_id: The character's corporation now (from the affiliation lookup), if known.

        Returns:
            ``(port, client_state, one-time code)``; port None means: show the code.

        Raises:
            AuthError: ``forbidden`` if the
                character belongs to another account (linking), or the account is suspended.
        """
        code, expires = new_secret(24), iso(utc_now() + timedelta(seconds=LOGIN_CODE_SECONDS))
        if pending["link_account"]:
            self._require_linkable(character, pending["link_account"])
            self.db.execute("INSERT INTO pending_links (code_hash, account_id, char_id, name, owner_hash, corp_id, state, "
                            "expires_at) VALUES (?,?,?,?,?,?,?,?)",
                            (token_hash(code), pending["link_account"], character.char_id, character.name,
                             character.owner_hash, corp_id, pending["client_state"], expires))
        else:
            account_id = self.attach_character(character, corp_id, None)
            self.db.execute("INSERT INTO login_codes (code_hash, account_id, state, expires_at) VALUES (?,?,?,?)",
                            (token_hash(code), account_id, pending["client_state"], expires))
        return pending["port"], pending["client_state"], code

    def _require_linkable(self, character: SsoCharacter, account_id: int) -> None:
        """Refuse to link a character that another account holds (and that wasn't sold since).

        Raises:
            AuthError: ``forbidden``.
        """
        row = self.db.one("SELECT account_id, owner_hash FROM characters WHERE char_id=?", (character.char_id,))
        if row and row["account_id"] != account_id and row["owner_hash"] in (None, "", character.owner_hash):
            raise AuthError("forbidden", f"{character.name} is already linked to another account.")

    def attach_character(self, character: SsoCharacter, corp_id: int | None, link_account: int | None) -> int:
        """Find the account of a character that just proved itself, creating or linking as needed.

        A character whose owner hash changed was sold: it is removed from its old account (and its
        maps) first and starts fresh (§6 "Character transfer").

        Returns:
            The account ID.

        Raises:
            AuthError: ``forbidden`` if linking a character that belongs to another account, or
                the account is suspended or deleted.
        """
        now = iso(utc_now())
        with self.db.transaction():
            row = self.db.one("SELECT * FROM characters WHERE char_id=?", (character.char_id,))
            if row and row["owner_hash"] and row["owner_hash"] != character.owner_hash:
                self.remove_character(character.char_id, reason="transferred")
                row = None
            if row:
                if link_account:
                    self._require_linkable(character, link_account)
                account_id = row["account_id"]
                self.db.execute("UPDATE characters SET name=?, owner_hash=?, corp_id=coalesce(?, corp_id), "
                                "corp_checked_at=? WHERE char_id=?",
                                (character.name, character.owner_hash, corp_id, now, character.char_id))
                self.db.execute("UPDATE sessions SET relogin_due=0 WHERE account_id=?", (account_id,))
                self.db.execute("DELETE FROM transfer_checks WHERE char_id=?", (character.char_id,))
                # the account's other characters that may be sold prove nothing by this login: they stay
                # linked, but give no access until they log in themselves
                self.db.execute("UPDATE transfer_checks SET quarantined=1 WHERE char_id IN "
                                "(SELECT char_id FROM characters WHERE account_id=?)", (account_id,))
            else:
                account_id = link_account
                if account_id is None:
                    account_id = self.db.execute("INSERT INTO accounts (created_at) VALUES (?)", (now,)).lastrowid
                    assert account_id is not None     # an INSERT always sets it
                self.db.execute("INSERT INTO characters (char_id, account_id, name, corp_id, corp_checked_at, "
                                "owner_hash, linked_at) VALUES (?,?,?,?,?,?,?)",
                                (character.char_id, account_id, character.name, corp_id, now,
                                 character.owner_hash, now))
            account = self.db.one("SELECT suspended_at, deleted_at FROM accounts WHERE id=?", (account_id,))
            if not account:
                raise AuthError("unauthorized")
            if account["suspended_at"] or account["deleted_at"]:
                raise AuthError("forbidden", "This account is suspended.")
        return account_id

    def _claim_link(self, code: str, state: str, account_id: int | None) -> int | None:
        """Link the alt behind a code to the account that started the linking.

        Args:
            code: The one-time code.
            state: The app's own state.
            account_id: The account of the app's session, None when it sent none.

        Returns:
            The account, or None if the code isn't one of a link.

        Raises:
            AuthError: ``unauthorized`` for an expired or mismatched code, or another account's.
        """
        row = self.db.one("SELECT * FROM pending_links WHERE code_hash=?", (token_hash(code),))
        self.db.execute("DELETE FROM pending_links WHERE code_hash=? OR expires_at < ?", (token_hash(code), iso(utc_now())))
        if not row:
            return None
        if stored_time(row["expires_at"]) < utc_now() or not hmac.compare_digest(row["state"].encode(), state.encode()) or row["account_id"] != account_id:
            raise AuthError("unauthorized", "The login code is invalid or has expired.")
        return self.attach_character(SsoCharacter(row["char_id"], row["name"], row["owner_hash"]), row["corp_id"],
                                     row["account_id"])

    def exchange_code(self, code: str, state: str, device: str, account_id: int | None = None, token: str | None = None,
                      verifier: str | None = None) -> str:
        """Trade a one-time login code for a session token (the code works once, for 60 s).

        Args:
            code: The code from the browser.
            state: The app's own state, as it gave it to :meth:`start_login`.
            device: The device's name, for the session list.
            account_id: The account of the session the app has already; needed to link an alt.
            token: That session's token. After linking, the new session has the same re-login due as this one.
            verifier: The secret behind a state that starts with ``PROOF_PREFIX``.

        Raises:
            AuthError: ``unauthorized`` for an unknown, used, expired or mismatched code.
        """
        if state.startswith(PROOF_PREFIX) and not hmac.compare_digest(state.encode(), proof_state(verifier or "").encode()):
            raise AuthError("unauthorized", "The login code is invalid or has expired.")
        linked = self._claim_link(code or "", state, account_id)
        if linked is not None:
            new = self.create_session(linked, device)
            if token:      # the alt proves nothing about a character that may be sold: what was due stays due
                self.db.execute("UPDATE sessions SET (relogin_due, deferred_at) = (SELECT relogin_due, deferred_at "
                                "FROM sessions WHERE token_hash=?) WHERE token_hash=?", (token_hash(token), token_hash(new)))
            return new
        with self.db.transaction():
            row = self.db.one("SELECT * FROM login_codes WHERE code_hash=?", (token_hash(code or ""),))
            self.db.execute("DELETE FROM login_codes WHERE code_hash=? OR expires_at < ?",
                            (token_hash(code or ""), iso(utc_now())))
            if not row or stored_time(row["expires_at"]) < utc_now() or not hmac.compare_digest(row["state"].encode(), state.encode()):
                raise AuthError("unauthorized", "The login code is invalid or has expired.")
            # noticed since this login: it may have been another character's, so it proves nothing about these
            self.db.execute("UPDATE transfer_checks SET quarantined=1 WHERE quarantined=0 AND char_id IN "
                            "(SELECT char_id FROM characters WHERE account_id=?)", (row["account_id"],))
            return self.create_session(row["account_id"], device)

    def create_link_code(self, account_id: int) -> str:
        """Return a short-lived code that starts "add a character" for this account."""
        code = new_secret(16)
        self.db.execute("DELETE FROM link_codes WHERE account_id=? OR expires_at < ?", (account_id, iso(utc_now())))
        self.db.execute("INSERT INTO link_codes (code_hash, account_id, expires_at) VALUES (?,?,?)",
                        (token_hash(code), account_id, iso(utc_now() + timedelta(minutes=LINK_CODE_MINUTES))))
        return code

    # ------------------------------------------------------------ sessions
    def create_session(self, account_id: int, device: str) -> str:
        """Start a session for a device and return its token (only the hash is stored)."""
        token = new_secret(32)
        now = utc_now()
        self.db.execute("INSERT INTO sessions (token_hash, account_id, device, created_at, last_used_at, expires_at) "
                        "VALUES (?,?,?,?,?,?)", (token_hash(token), account_id, (device or "")[:100], iso(now),
                                                 iso(now), iso(now + timedelta(days=SESSION_DAYS))))
        return token

    def session(self, token: str, touch: bool = True) -> dict:
        """Check a session token and return its row as a dict (with ``account_id``).

        Using a session renews its 90 days, but never past 90 days after the last SSO login:
        ``expires_at`` only moves on a new login or the one-time deferral.

        Raises:
            AuthError: ``unauthorized`` for an unknown, revoked or expired session, ``relogin_due`` when a
                fresh SSO login is needed (transfer check) and the deferral has run out or wasn't used.
        """
        row = self._valid_session(token_hash(token or ""))
        if touch:
            self.db.execute("UPDATE sessions SET last_used_at=? WHERE token_hash=?", (iso(utc_now()), row["token_hash"]))
        return row

    def session_problem(self, stored_hash: str) -> str | None:
        """Return why a session (by its token's hash) no longer works, as an error code, or None if it does."""
        try:
            self._valid_session(stored_hash)
        except AuthError as problem:
            return problem.code
        return None

    def _valid_session(self, stored_hash: str) -> dict:
        """Return the row of a session that works now; raises as :meth:`session` does."""
        row = self.db.one("SELECT * FROM sessions WHERE token_hash=?", (stored_hash,))
        if not row or row["revoked_at"]:
            raise AuthError("unauthorized")
        account = self.db.one("SELECT suspended_at, deleted_at FROM accounts WHERE id=?", (row["account_id"],))
        if not account or account["suspended_at"] or account["deleted_at"]:
            raise AuthError("unauthorized")
        now = utc_now()
        deferred_until = stored_time(row["deferred_at"]) + timedelta(hours=DEFER_HOURS) if row["deferred_at"] else None
        if stored_time(row["expires_at"]) < now and not (deferred_until and deferred_until > now):
            raise AuthError("relogin_due" if not row["deferred_at"] else "unauthorized")
        if row["relogin_due"] and not (deferred_until and deferred_until > now):
            raise AuthError("relogin_due")
        return dict(row)

    def account_of(self, token: str | None) -> int | None:
        """Return whose session a token is or was, for the log; it says nothing about whether it still works."""
        return self.db.value("SELECT account_id FROM sessions WHERE token_hash=?", (token_hash(token or ""),))

    def defer(self, token: str) -> str:
        """The one-time "Do it later": 36 more hours before a due re-login.

        Returns:
            When the deferral ends.

        Raises:
            AuthError: ``unauthorized`` for a bad session, ``forbidden`` if it was already used.
        """
        row = self.db.one("SELECT * FROM sessions WHERE token_hash=?", (token_hash(token or ""),))
        if not row or row["revoked_at"]:
            raise AuthError("unauthorized")
        if row["deferred_at"]:
            raise AuthError("forbidden", "The re-login was already put off once.")
        now = utc_now()
        self.db.execute("UPDATE sessions SET deferred_at=? WHERE token_hash=?", (iso(now), row["token_hash"]))
        return iso(now + timedelta(hours=DEFER_HOURS))

    def sessions(self, account_id: int) -> list[dict]:
        """Return the account's live sessions (devices), newest use first, with a short ID each."""
        return [{"id": row["token_hash"][:16], "device": row["device"], "created_at": row["created_at"],
                 "last_used_at": row["last_used_at"], "expires_at": row["expires_at"]}
                for row in self.db.all("SELECT * FROM sessions WHERE account_id=? AND revoked_at IS NULL "
                                       "ORDER BY last_used_at DESC", (account_id,))]

    def revoke(self, account_id: int, session_id: str | None = None, token: str | None = None) -> int:
        """Sign out a device (by short ID or token), or every device of the account.

        Returns:
            How many sessions were revoked.
        """
        now = iso(utc_now())
        which: str
        values: tuple[object, ...]
        if token is not None:
            which, values = "token_hash=?", (token_hash(token),)
        elif session_id is not None:
            which, values = "account_id=? AND substr(token_hash,1,16)=?", (account_id, session_id)
        else:
            which, values = "account_id=?", (account_id,)
        revoked = self.db.execute(f"UPDATE sessions SET revoked_at=? WHERE {which} AND revoked_at IS NULL",
                                  (now, *values)).rowcount
        self.on_revoked()
        return revoked

    # ------------------------------------------------------------ characters
    def characters(self, account_id: int) -> list[dict]:
        """Return the account's linked characters."""
        return [{"char_id": row["char_id"], "name": row["name"], "corp_id": row["corp_id"],
                 "needs_login": bool(row["quarantined"])}
                for row in self.db.all("SELECT c.*, t.quarantined FROM characters c LEFT JOIN transfer_checks t "
                                       "ON t.char_id = c.char_id WHERE c.account_id=? ORDER BY c.linked_at", (account_id,))]

    def remove_character(self, char_id: int, reason: str = "unlinked") -> int | None:
        """Take a character off its account and revoke the account's sessions.

        If it was the account's last character, the account is deleted (it leaves its maps).

        Returns:
            The account it was on, or None.
        """
        row = self.db.one("SELECT account_id FROM characters WHERE char_id=?", (char_id,))
        if not row:
            return None
        with self.db.transaction():
            self.db.execute("DELETE FROM characters WHERE char_id=?", (char_id,))
            self.db.execute("DELETE FROM transfer_checks WHERE char_id=?", (char_id,))
            self.revoke(row["account_id"])
            if reason == "transferred" and self.events is not None:
                self.events.account_lost_character(row["account_id"], char_id)
        return row["account_id"]

    def unlink(self, account_id: int, char_id: int) -> None:
        """Unlink an alt from the account (not the last character).

        Raises:
            AuthError: ``invalid`` if it isn't the account's or is its last character.
        """
        with self.db.transaction():            # a login on another thread may take a sold character away
            characters = [character["char_id"] for character in self.characters(account_id)]
            if char_id not in characters:
                raise AuthError("invalid", "That character isn't linked to this account.")
            if len(characters) == 1:
                raise AuthError("invalid", "The last character can't be unlinked; delete the account instead.")
            self.remove_character(char_id)

    def flag_transfers(self, corps: dict[int, int]) -> list[int]:
        """Record corp lookups; a character that entered or left an NPC corp must log in again (§6).

        Characters are sold while they are in an NPC corp. A login there proves nothing about a sale after it,
        so leaving needs one too, unless the player has logged in since.

        Args:
            corps: char_id -> corp_id from the affiliation poll.

        Returns:
            The characters newly flagged.
        """
        flagged, now = [], iso(utc_now())
        for char_id, corp_id in corps.items():
            with self.db.transaction():
                row = self.db.one("SELECT account_id, corp_id FROM characters WHERE char_id=?", (char_id,))
                if not row:
                    continue
                if row["corp_id"] is not None and is_npc_corp(corp_id) != is_npc_corp(row["corp_id"]):
                    if self.db.execute("INSERT OR IGNORE INTO transfer_checks (char_id) VALUES (?)", (char_id,)).rowcount:
                        self.db.execute("UPDATE sessions SET relogin_due=1 WHERE account_id=? AND revoked_at IS NULL",
                                        (row["account_id"],))
                        flagged.append(char_id)
                self.db.execute("UPDATE characters SET corp_id=?, corp_checked_at=? WHERE char_id=?", (corp_id, now, char_id))
        return flagged
