"""The app's log file."""
import logging
import sys

from homebound.platform.log import LOG_FILE, set_up_log


def test_uncaught_errors_and_warnings_reach_the_file(tmp_path, monkeypatch) -> None:
    """The traceback is in the file and still goes to the terminal; info lines stay out."""
    shown: list = []
    monkeypatch.setattr(sys, "excepthook", lambda *error: shown.append(error))
    handlers = logging.getLogger().handlers[:]
    set_up_log(tmp_path / "data")
    added = [handler for handler in logging.getLogger().handlers if handler not in handlers]
    try:
        logging.getLogger("homebound.test").info("quiet")
        logging.getLogger("homebound.test").warning("loud")
        try:
            raise ValueError("boom")
        except ValueError as error:
            sys.excepthook(ValueError, error, error.__traceback__)
        sys.excepthook(KeyboardInterrupt, KeyboardInterrupt(), None)
    finally:
        for handler in added:
            logging.getLogger().removeHandler(handler)
            handler.close()
    text = (tmp_path / "data" / LOG_FILE).read_text("utf-8")
    assert "loud" in text and "ValueError: boom" in text and "quiet" not in text and "KeyboardInterrupt" not in text
    assert len(shown) == 2


def test_a_folder_that_cannot_be_written_is_no_problem(tmp_path) -> None:
    """The app starts without a log file."""
    (tmp_path / "file").write_text("")
    handlers = logging.getLogger().handlers[:]
    set_up_log(tmp_path / "file")
    assert logging.getLogger().handlers == handlers
