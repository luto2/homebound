"""The app's log file: warnings, and errors nobody caught. A windowed app has no terminal to show them on."""
import logging
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from ..validation import require_type

LOG_FILE = "homebound.log"
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"         # the server's log looks the same
LOG_DATE_FORMAT = "%Y-%m-%dT%H:%M:%SZ"                                 # in UTC
MAX_BYTES = 1_000_000          # then it becomes homebound.log.1, which replaces the older one


def set_up_log(directory: Path) -> None:
    """Write warnings and uncaught errors to ``homebound.log`` in the data folder, and to the terminal as before.

    A folder that can't be written only costs the file.
    """
    require_type(directory, Path, "directory")
    try:
        directory.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(directory / LOG_FILE, maxBytes=MAX_BYTES, backupCount=1, encoding="utf-8", delay=True)
    except OSError:
        return
    handler.setLevel(logging.WARNING)
    formatter = logging.Formatter(LOG_FORMAT, LOG_DATE_FORMAT)
    formatter.converter = time.gmtime
    handler.setFormatter(formatter)
    logging.getLogger().addHandler(handler)
    shown = sys.excepthook

    def log_and_show(kind, error, trace) -> None:
        if not issubclass(kind, KeyboardInterrupt):
            logging.getLogger("homebound").error("uncaught error", exc_info=(kind, error, trace))
        shown(kind, error, trace)
    sys.excepthook = log_and_show
