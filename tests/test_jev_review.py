"""tools/jev_review.py: the diff picks exactly the changed functions, and only confident Jev answers are findings."""
import importlib.util
import subprocess
from pathlib import Path

spec = importlib.util.spec_from_file_location("jev_review", Path(__file__).parents[1] / "tools/jev_review.py")
jev_review = importlib.util.module_from_spec(spec)
spec.loader.exec_module(jev_review)

BEFORE = '''def test_kept():
    assert 1 + 1 == 2


def test_edited():
    assert True


def test_shrunk():
    x = 1
    assert x == 1
'''
AFTER = BEFORE.replace("assert True", "assert 2 * 2 == 4").replace("    x = 1\n", "") + '''

def test_added():
    assert 3 == 3
'''


def repository(tmp_path: Path) -> tuple[str, str]:
    """A repo with tests/test_x.py at two commits; returns (base, sha)."""
    def git(*args: str) -> str:
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=tmp_path,
                              capture_output=True, text=True, check=True).stdout.strip()
    git("init", "-q")
    (tmp_path / "tests").mkdir()
    (tmp_path / "homebound").mkdir()
    (tmp_path / "tests/test_x.py").write_text(BEFORE)
    git("add", "."), git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    (tmp_path / "tests/test_x.py").write_text(AFTER)
    git("commit", "-qam", "change")
    return base, git("rev-parse", "HEAD")


def test_changed_functions_are_the_edited_shrunk_and_added_ones(tmp_path) -> None:
    """An edit, a deleted line and a new function count; an untouched function does not."""
    base, sha = repository(tmp_path)
    names = [node.name for _, node, _ in jev_review.changed_functions(tmp_path, base, sha)]
    assert sorted(names) == ["test_added", "test_edited", "test_shrunk"]


def test_only_confident_bad_verdicts_are_findings(tmp_path, monkeypatch) -> None:
    """Jev's answer below CONFIDENT goes to unsure, a confident 'good' passes, a confident bad one is a finding."""
    base, sha = repository(tmp_path)
    answers = {"test_added": ("never_fails", 0.95), "test_edited": ("never_fails", 0.5), "test_shrunk": ("good", 0.9)}
    monkeypatch.setenv("JEV_API_KEY", "key")
    monkeypatch.setattr(jev_review, "ask_jev",
                        lambda key, state, instructions, criteria: answers[state["test"].split("(")[0][4:]])
    result = jev_review.review(tmp_path, base, sha)
    assert [f["test"] for f in result["findings"]] == ["test_added"]
    assert [u["test"] for u in result["unsure"]] == ["test_edited"]
    assert [g["test"] for g in result["good"]] == ["test_shrunk"]


def test_key_comes_from_the_dotenv_of_the_main_checkout(tmp_path) -> None:
    """Without .env there is no key; with one, the quoted value is read and comments are skipped."""
    repository(tmp_path)
    assert jev_review.key_from_dotenv(tmp_path / "tests") == ""
    (tmp_path / ".env").write_text('# JEV_API_KEY=old\nJEV_API_KEY="abc=1"\n')
    assert jev_review.key_from_dotenv(tmp_path / "tests") == "abc=1"
