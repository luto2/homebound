"""Test-quality review by Jev (TypeSafe System One), with no agent: the script picks the code, Jev only judges it.

1. ``changed_functions``: the functions a diff adds or modifies, found deterministically from the
   ``git diff -U0`` hunks and ``ast`` of the new file.
2. ``review``: one Jev ``choice`` question per changed test function. The state is the test's source plus the
   source of the ``homebound`` functions it calls. A confident "bad" answer is a finding; an answer below
   ``CONFIDENT`` is "unsure" (the Sonnet reviewer covers it).

Runs in shadow mode for now: ``push_gate.py`` logs the result next to the Sonnet reviewer's and has Haiku
compare the two; it never decides the gate. Needs ``JEV_API_KEY`` in the environment or in the
gitignored ``.env`` of the main checkout.
"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

URL = "https://api.typesafe.ai/v1/systemone"
CONFIDENT = 0.8   # ponytail: one threshold for every verdict; tune from the shadow log
STATE_LIMIT = 30_000   # characters of called-code source sent with one test

HUNK = re.compile(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@", re.MULTILINE)

VERDICTS = {
    "good": "the test goes red if the behaviour it names breaks",
    "never_fails": "it can never fail: always-true or missing assertions, asserts a value the test just set, "
                   "or a condition that also accepts the starting state",
    "asserts_bug": "it asserts buggy behaviour as correct, or checks something weaker than its name or docstring says",
    "artificially_green": "skip/xfail without a reason, try/except swallowing the failure, mocking the unit under "
                          "test, or loosened tolerances to dodge a flaky result",
    "wrong_target": "it does not test what its name or docstring claims; the behaviour could be removed and it "
                    "would still pass",
}


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


def functions_in(source: str) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    return [n for n in ast.walk(ast.parse(source)) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]


def touched_lines(diff: str) -> set[int]:
    """New-side line numbers a ``-U0`` diff of one file adds or modifies; a pure deletion touches the line after it."""
    lines = set()
    for match in HUNK.finditer(diff):
        start, count = int(match.group(1)), int(match.group(2) or 1)
        lines.update(range(start, start + count) if count else (start, start + 1))
    return lines


def changed_functions(cwd: Path, base: str, sha: str) -> list[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef, str]]:
    """(file, node, file source) for every function in a changed ``.py`` file whose lines the diff touches."""
    result = []
    for path in git(cwd, "diff", "--name-only", "--diff-filter=AM", f"{base}..{sha}", "--", "*.py").split():
        lines = touched_lines(git(cwd, "diff", "-U0", f"{base}..{sha}", "--", path))
        source = git(cwd, "show", f"{sha}:{path}")
        try:
            nodes = functions_in(source)
        except SyntaxError:
            continue   # the tests fail on it anyway
        result += [(path, n, source) for n in nodes if lines & set(range(n.lineno, (n.end_lineno or n.lineno) + 1))]
    return result


def called_names(node: ast.AST) -> set[str]:
    names = set()
    for call in (n for n in ast.walk(node) if isinstance(n, ast.Call)):
        func = call.func
        names.add(func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", ""))
    return names - {""}


def homebound_index(root: Path) -> dict[str, list[str]]:
    """Function name -> sources of every ``homebound`` function with that name (methods included)."""
    index: dict[str, list[str]] = {}
    for path in (root / "homebound").rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        try:
            nodes = functions_in(source)
        except SyntaxError:
            continue
        for n in nodes:
            index.setdefault(n.name, []).append(f"# {path.relative_to(root)}\n{ast.get_source_segment(source, n)}")
    return index


def ask_jev(api_key: str, state: dict, instructions: str, criteria: dict[str, str]) -> tuple[str, float]:
    body = {"model": "jev-latest", "state": state,
            "questions": {"q": {"type": "choice", "instructions": instructions, "criteria": criteria}}}
    request = urllib.request.Request(URL, data=json.dumps(body).encode(), method="POST",
                                     headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=60) as response:
        answer = json.load(response)["answers"]["q"]
    return answer["choice"], float(answer["probabilities"][answer["choice"]])


def key_from_dotenv(root: Path) -> str:
    """``JEV_API_KEY=…`` from the gitignored ``.env`` of the main checkout (shared by every worktree)."""
    common = Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
    try:
        lines = (common.parent / ".env").read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    values = dict(line.split("=", 1) for line in lines if "=" in line and not line.lstrip().startswith("#"))
    return values.get("JEV_API_KEY", "").strip().strip("\"'")


def review(root: Path, base: str, sha: str) -> dict:
    """{"findings": [...], "unsure": [...], "good": [...]} for the changed test functions; raises on Jev errors."""
    api_key = os.environ.get("JEV_API_KEY") or key_from_dotenv(root)
    if not api_key:
        raise RuntimeError("JEV_API_KEY is not set (environment or .env in the main checkout)")
    index = homebound_index(root)
    result: dict[str, list] = {"findings": [], "unsure": [], "good": []}
    for path, node, source in changed_functions(root, base, sha):
        if not (path.startswith("tests/") and node.name.startswith("test")):
            continue
        called = [s for name in sorted(called_names(node)) for s in index.get(name, [])]
        state = {"test": ast.get_source_segment(source, node), "file": path,
                 "code_under_test": "\n\n".join(called)[:STATE_LIMIT]}
        choice, probability = ask_jev(api_key, state, "If the behaviour this test names broke, would it go red?",
                                      VERDICTS)
        entry = {"file": path, "line": node.lineno, "test": node.name, "verdict": choice,
                 "probability": round(probability, 2)}
        if probability < CONFIDENT:
            result["unsure"].append(entry)
        elif choice == "good":
            result["good"].append(entry)
        else:
            result["findings"].append({**entry, "problem": VERDICTS[choice]})
    return result


if __name__ == "__main__":   # manual run: python3 tools/jev_review.py <base> <sha>
    import sys
    print(json.dumps(review(Path.cwd(), sys.argv[1], sys.argv[2]), indent=2))
