"""Where the session token is kept: the system keyring if there is one, else a 0600 file (plan §6)."""
import hashlib
import os
from pathlib import Path

from ..settings import Settings

SERVICE = "homebound-sync"


def _keyring():
    """Return the keyring module if it is installed and has a usable backend, else None."""
    try:
        import keyring
        from keyring.backends import fail
    except ImportError:
        return None
    try:
        if isinstance(keyring.get_keyring(), fail.Keyring):
            return None
    except Exception:   # noqa: BLE001 - a broken keyring setup counts as none
        return None
    return keyring


def _readable_name(server: str) -> str:
    """Return a file name that shows which server it is for, but isn't unique."""
    return "sync_token_" + "".join(character if character.isalnum() else "_" for character in server)[:80]


class TokenStore:
    """Keeps one session token per sync server."""

    def __init__(self, directory: Path, use_keyring: bool = True) -> None:
        """Use ``directory`` (DATA_DIR) for the file fallback."""
        self.directory = directory
        self.keyring = _keyring() if use_keyring else None

    def _file(self, server: str) -> Path:
        """Return the fallback file of a server."""
        return self.directory / f"{_readable_name(server)}_{hashlib.sha256(server.encode()).hexdigest()[:16]}"

    def _older_file(self, server: str) -> Path | None:
        """Return the file up to 1.0.8, which servers with similar addresses shared; None if it may be another's."""
        name = _readable_name(server)
        return self.directory / name if server == Settings.sync_server or name != _readable_name(Settings.sync_server) else None

    def load(self, server: str) -> str | None:
        """Return the stored token, or None."""
        if self.keyring is not None:
            try:
                token = self.keyring.get_password(SERVICE, server)
                if token:
                    return token
            except Exception:   # noqa: BLE001
                pass
        for path in (self._file(server), self._older_file(server)):
            try:
                if path is not None and (token := path.read_text().strip()):
                    return token
            except OSError:
                continue
        return None

    def save(self, server: str, token: str) -> None:
        """Store a token."""
        if self.keyring is not None:
            try:
                self.keyring.set_password(SERVICE, server, token)
                return
            except Exception:   # noqa: BLE001 - fall back to the file
                pass
        self.directory.mkdir(parents=True, exist_ok=True)
        self._forget_files(server)
        path = self._file(server)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w") as handle:
            handle.write(token)
        os.chmod(path, 0o600)

    def clear(self, server: str) -> None:
        """Forget the token."""
        if self.keyring is not None:
            try:
                self.keyring.delete_password(SERVICE, server)
            except Exception:   # noqa: BLE001
                pass
        self._forget_files(server)

    def _forget_files(self, server: str) -> None:
        """Delete the token's files."""
        for path in (self._file(server), self._older_file(server)):
            if path is not None:
                path.unlink(missing_ok=True)
