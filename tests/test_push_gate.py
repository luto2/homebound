"""tools/push_gate.py: the Claude hook gates the checkout the push runs in, not the main checkout."""
import importlib.util
import os
from pathlib import Path

spec = importlib.util.spec_from_file_location("push_gate", Path(__file__).parents[1] / "tools/push_gate.py")
push_gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(push_gate)


def test_push_checkout_follows_cd_git_c_and_hook_cwd() -> None:
    """A leading cd or git -C wins over the hook's cwd; relative paths resolve against that cwd."""
    checkout = push_gate.push_checkout
    assert checkout("git push", "/w/tree") == Path("/w/tree")
    assert checkout("cd /w/tree && git push -u origin x", "/main") == Path("/w/tree")
    assert checkout('cd "/w/my tree"; git push', "/main") == Path("/w/my tree")
    assert checkout("git -C sub push", "/main") == Path("/main/sub")
    assert checkout("git push", None) == push_gate.REPO


def test_timeout_message_decodes_partial_output(monkeypatch) -> None:
    """A timed-out command's partial output is text in the message, not a bytes repr."""
    def slow(cmd, **options):
        """Simulate a command killed at its timeout, with bytes as partial output (as CPython gives them)."""
        raise push_gate.subprocess.TimeoutExpired(cmd, 1, output=b"out", stderr=b"err")

    monkeypatch.setattr(push_gate.subprocess, "run", slow)
    ok, text = push_gate.run(["pytest"], Path("."), timeout=1)
    assert ok is False and "outerr" in text and "b'" not in text


def test_commands_run_without_the_hooks_repository_variables(monkeypatch) -> None:
    """GIT_DIR from the pre-push hook would turn a test's git init in a temp folder into a re-init of this repository."""
    monkeypatch.setenv("GIT_DIR", "/somewhere/.git")
    monkeypatch.setenv("GIT_INDEX_FILE", "/somewhere/.git/index")
    environment = push_gate.clean_environment({"EXTRA": "1"})
    assert "GIT_DIR" not in environment and "GIT_INDEX_FILE" not in environment
    assert environment["EXTRA"] == "1" and environment["PATH"] == os.environ["PATH"]
