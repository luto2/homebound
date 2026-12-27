"""Tail the newest Local_* log per character and emit system changes.

`LogScanner` is Qt-free (poll() returns events) so it can be tested and replayed;
`LogWatcher` drives it when a log is written to (and from a QTimer in case that isn't noticed)
and re-emits as Qt signals.
"""
import logging
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from PySide6.QtCore import QFileSystemWatcher, QObject, QTimer, Signal

from ..validation import require_integer, require_type
from .parser import (BYTE_ORDER_MARK, FILE_PATTERN, LogFile, SystemChange, decode_log_bytes, parse_header, parse_system_change,
                     unlisted_system_sender)

# A log written within this is "recent": the character was probably playing. An older log's last system is
# still the last known location. Whether the client is open comes from its window (``ui/focus.py``), not the log.
RECENT_WINDOW = timedelta(minutes=30)
RELIST_SECONDS = 15.0                 # list the log folder at least this often, changed or not
REOPEN_SECONDS = 5.0                  # open a log at least this often: a network folder can report an old size
SETTLE_NANOSECONDS = 2_000_000_000    # a folder that changed within this is listed again: its time may be too coarse
# Windows reports the size of a file another program is writing only once it is opened, so there every log is
# opened on each poll; and it may not report the write at all, so the polls are closer together.
SIZE_IS_CURRENT = sys.platform != "win32"
POLL_INTERVAL_MS = 1000 if SIZE_IS_CURRENT else 200
log = logging.getLogger("homebound.logs")


@dataclass
class CharacterState:
    """What the scanner knows about one character's log."""

    character_id: int
    name: str | None = None
    file: LogFile | None = None
    opened_at: float = 0.0       # when the log was last opened (time.monotonic)
    offset: int = 0              # bytes consumed (always even, after BOM)
    pending: str = ""            # incomplete last line
    system: str | None = None
    last_seen: datetime | None = None    # time of the last system change in the log
    session_seen_change: bool = False
    last_written: datetime | None = None  # the newer of the log's file time and its session start
    recent: bool = False                 # last_written is within RECENT_WINDOW


@dataclass
class ScanResult:
    """What one poll found."""

    changes: list[SystemChange] = field(default_factory=list)
    characters_changed: bool = False


class LogScanner:
    """Reads new lines from the newest Local log of every character in a folder."""

    def __init__(self, log_directory: Path | str) -> None:
        """Create a scanner for a log folder (it doesn't need to exist yet)."""
        require_type(log_directory, (str, Path), "log_directory")
        self.log_directory = Path(log_directory)
        self.characters: dict[int, CharacterState] = {}
        self.unlisted_senders: set[str] = set()  # EVE-prefixed system-looking senders that were ignored
        self.ignored: set[int] = set()           # character IDs whose logs are skipped (test server copies)
        # the last listing: the folder's time, whether it had settled, when it was made, the newest log per character
        self._listing: tuple[int, bool, float, dict[int, LogFile]] | None = None

    def valid(self) -> bool:
        """Return whether the log folder exists."""
        return self.log_directory.is_dir()

    def ignore(self, character_ids: set[int]) -> bool:
        """Skip the logs of these characters from now on and forget what was read of them.

        Returns:
            True if a character the scanner knew was dropped.
        """
        require_type(character_ids, (set, frozenset), "character_ids")
        self.ignored |= character_ids
        self._listing = None
        dropped = [character_id for character_id in character_ids if character_id in self.characters]
        for character_id in dropped:
            del self.characters[character_id]
        return bool(dropped)

    def newest_files(self) -> dict[int, LogFile]:
        """Return the newest Local log of each character, by the start time in the file name."""
        newest: dict[int, LogFile] = {}
        try:
            names = os.listdir(self.log_directory)
        except OSError:
            return newest
        logs: dict[int, list[tuple[str, str]]] = {}       # per character: the start time as the name has it, the name
        for name in names:
            match = FILE_PATTERN.match(name)
            if match is not None and int(match[3]) not in self.ignored:
                logs.setdefault(int(match[3]), []).append((match[1] + match[2], name))
        for character_id, found in logs.items():
            while found and character_id not in newest:   # the times sort as text; a second round only for an impossible date
                latest = max(found)
                found.remove(latest)
                log_file = LogFile.from_path(self.log_directory / latest[1])
                if log_file:
                    newest[character_id] = log_file
        return newest

    def _current_files(self) -> dict[int, LogFile]:
        """Return :meth:`newest_files`, listing the folder again only when it may have changed.

        A new file changes the folder's own time. That time can be too coarse to tell two files made right after each
        other apart, so a folder that changed a moment ago is listed again, and every folder each RELIST_SECONDS.
        """
        try:
            modified = os.stat(self.log_directory).st_mtime_ns
        except OSError:
            self._listing = None
            return {}
        now = time.monotonic()
        if self._listing is not None:
            listed_modified, settled, listed_at, files = self._listing
            if modified == listed_modified and settled and now - listed_at < RELIST_SECONDS:
                return files
        settled = abs(time.time_ns() - modified) > SETTLE_NANOSECONDS
        files = self.newest_files()
        self._listing = (modified, settled, now, files)
        return files

    def poll(self, now: datetime | None = None) -> ScanResult:
        """Read everything written since the last poll.

        The first poll of an existing file only reports the last location (as ``first``), so old
        history doesn't create connections.

        Args:
            now: The current time (UTC) for the recent check, or None for the clock.

        Returns:
            The new system changes and whether the character list changed.
        """
        require_type(now, (datetime, type(None)), "now")
        now = now or datetime.now(timezone.utc)
        result = ScanResult()
        for character_id, log_file in self._current_files().items():
            state = self.characters.get(character_id)
            initial = state is None
            if state is None:
                state = self.characters[character_id] = CharacterState(character_id)
                result.characters_changed = True
            if state.file is None or state.file.path != log_file.path:
                # New session (login): start reading the new file from the top.
                state.file, state.offset, state.pending, state.session_seen_change = log_file, 0, "", False
                result.characters_changed = True
            try:
                status = os.stat(log_file.path)
            except OSError:
                result.changes += self._read(state, quiet=initial)
                continue
            if (status.st_size != state.offset or not SIZE_IS_CURRENT
                    or time.monotonic() - state.opened_at >= REOPEN_SECONDS):
                result.changes += self._read(state, quiet=initial)
            modified = datetime.fromtimestamp(status.st_mtime, timezone.utc)
            state.last_written = max(modified, log_file.started)
            recent = now - state.last_written < RECENT_WINDOW
            if recent != state.recent:
                state.recent = recent
                result.characters_changed = True
        return result

    def _read(self, state: CharacterState, quiet: bool) -> list[SystemChange]:
        """Read new bytes of one character's log.

        Args:
            state: The character; its offset and pending line are updated.
            quiet: First scan of an existing file: keep only the final location, as a non-jump.

        A file that got shorter than the offset was rewritten: it is read again from the top like
        a new file (header included, history collapsed to the last location).

        Returns:
            The system changes found.
        """
        if state.file is None:   # set by scan() right before each read
            return []
        read_header = state.name is None
        state.opened_at = time.monotonic()
        try:
            with open(state.file.path, "rb") as log:
                if os.fstat(log.fileno()).st_size < state.offset:
                    state.offset, state.pending, state.session_seen_change = 0, "", False
                    read_header = quiet = True
                log.seek(state.offset)
                data = log.read()
        except OSError:
            return []
        if state.offset == 0 and data.startswith(BYTE_ORDER_MARK):
            data, state.offset = data[2:], 2
        usable = len(data) - (len(data) % 2)
        if not usable:
            return []
        text = state.pending + decode_log_bytes(data[:usable])
        state.offset += usable
        lines = text.split("\n")
        state.pending = lines.pop()  # may be partial
        if read_header:
            name, _ = parse_header(text)
            if name:
                state.name = name
        changes: list[SystemChange] = []
        for line in lines:
            found = parse_system_change(line)
            if not found:
                if sender := unlisted_system_sender(line):
                    self.unlisted_senders.add(sender)
                continue
            timestamp, system = found
            first = not state.session_seen_change
            state.session_seen_change = True
            if system == state.system and not first:
                continue
            state.system, state.last_seen = system, timestamp
            changes.append(SystemChange(state.character_id, state.name or str(state.character_id), system,
                                        timestamp, first=first))
        if quiet and changes:
            last = changes[-1]
            changes = [SystemChange(last.character_id, last.character_name, last.system, last.at, first=True)]
        return changes


class LogWatcher(QObject):
    """Polls a :class:`LogScanner` on a timer and re-emits what it finds as Qt signals."""

    systemChanged = Signal(object)      # SystemChange
    charactersChanged = Signal()
    statusChanged = Signal(str, str)    # level ok|warn|err, text
    notice = Signal(str, str)           # a toast: level, text (shown once per session)

    def __init__(self, log_directory: str, interval_ms: int = POLL_INTERVAL_MS, parent: QObject | None = None) -> None:
        """Create a watcher; call :meth:`start` to begin polling.

        Args:
            log_directory: The Chatlogs folder.
            interval_ms: Poll interval in milliseconds.
            parent: Qt parent.
        """
        super().__init__(parent)
        require_integer(interval_ms, "interval_ms", minimum=1)
        self.scanner = LogScanner(log_directory)
        self._status: tuple[str, str] | None = None      # the last status line sent
        self.files = QFileSystemWatcher(self)
        self.files.fileChanged.connect(self.poll)
        self.files.directoryChanged.connect(self.poll)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.interval_ms = interval_ms
        self._warned_senders = False
        self._watching = False

    def start(self) -> None:
        """Poll once now, then as soon as a log is written to, and every ``interval_ms`` in case that isn't noticed."""
        self._status = None
        self._watching = True
        self.poll()
        self.timer.start(self.interval_ms)

    def stop(self) -> None:
        """Stop polling and watching."""
        self._watching = False
        self.timer.stop()
        if paths := self.files.files() + self.files.directories():
            self.files.removePaths(paths)

    def _watch_files(self) -> None:
        """Watch the folder (new logs) and the log of every character that is playing, and nothing else."""
        if not self._watching:
            return
        wanted = {str(self.scanner.log_directory)} | {
            str(state.file.path) for state in self.scanner.characters.values() if state.recent and state.file}
        watched = set(self.files.files() + self.files.directories())
        if gone := watched - wanted:
            self.files.removePaths(sorted(gone))
        if new := wanted - watched:
            self.files.addPaths(sorted(new))         # one that can't be watched is left to the timer

    def _send_status(self, level: str, text: str) -> None:
        """Send the status line if it says something new."""
        if (level, text) != self._status:
            self._status = (level, text)
            self.statusChanged.emit(level, text)

    def set_log_directory(self, log_directory: str) -> None:
        """Switch to another log folder and poll it at once; ignored characters stay ignored."""
        ignored = self.scanner.ignored
        self.scanner = LogScanner(log_directory)
        self.scanner.ignored = ignored
        self.poll()

    def poll(self) -> ScanResult | None:
        """Poll the scanner and emit its results.

        Returns:
            The scan result, or None if the log folder doesn't exist.
        """
        if not self.scanner.valid():
            self._send_status("err", "Log folder not found")
            return None
        result = self.scanner.poll()
        for change in result.changes:
            self.systemChanged.emit(change)
        if self.scanner.unlisted_senders and not self._warned_senders:
            self._warned_senders = True
            names = ", ".join(sorted(self.scanner.unlisted_senders))
            log.warning("Ignored Local chat from unlisted system sender(s): %s", names)
            self.notice.emit("warn", f"Local chat from “{names}” was ignored: that sender name is not one Homebound "
                                     "knows. Only the English game client is fully supported for now, so systems "
                                     "may not be tracked.")
        if result.characters_changed:
            self.charactersChanged.emit()
        self._watch_files()
        recent = sum(1 for character in self.scanner.characters.values() if character.recent)
        self._send_status("ok", f"Logs: {len(self.scanner.characters)} characters, {recent} active")
        return result

    @property
    def characters(self) -> dict[int, CharacterState]:
        """The characters the scanner knows, by ID."""
        return self.scanner.characters
