"""Real-world cases: re-create a real upstream bug from a real upstream fix.

Take a commit where maintainers fixed a bug AND added a test for it. Keep the whole history up to that
commit, then put back the pre-fix version of the source files only. The maintainers' own new test stays,
so it fails for the original reason. Greenlight has never seen the repo and must fix it from scratch.

Nothing here is planted for Greenlight: the bug, the test and the code base are the upstream project's.
The only thing we write is one commit that undoes the source half of their fix.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from greenlight.config import ROOT

REAL = ROOT / ".greenlight" / "real"
TEST_PATH = re.compile(r"(^|/)(tests?|testing)/|(^|/)test_[^/]*\.py$|_test\.py$|(^|/)conftest\.py$")
NOT_SOURCE = re.compile(r"(^|/)(docs?|examples?|benchmarks?|scripts?)/|(^|/)(setup|noxfile|tasks)\.py$")
NOT_A_BUG = re.compile(r"\b(lint\w*|flake8?|black|isort|ruff|mypy|typing|typo|whitespace|newlines?|"
                       r"spurious import|formatting|style|docs?)\b", re.I)
FIX_WORDS = re.compile(r"\b(fix|fixes|fixed|bug|regression|incorrect|wrong|handle|handling|crash|error)\b", re.I)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True).stdout


def is_test(path: str) -> bool:
    return bool(TEST_PATH.search(path))


def is_source(path: str) -> bool:
    return path.endswith(".py") and not is_test(path) and not NOT_SOURCE.search(path)


def fetch(url: str) -> Path:
    """Clone (or reuse) the upstream repo with full history."""
    name = url.rstrip("/").split("/")[-1].removesuffix(".git")
    dest = REAL / "upstream" / name
    if Path(url).is_dir():                      # a local path: clone it so the original is never touched
        url = str(Path(url).resolve())
    if not (dest / ".git").is_dir():
        dest.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "-q", url, str(dest)], check=True)
    return dest


@dataclass
class Candidate:
    sha: str
    subject: str
    source: list[str]
    tests: list[str]
    lines: int


def candidates(upstream: Path, grep: str = "", limit: int = 3000, max_lines: int = 60) -> list[Candidate]:
    """Commits that changed source AND tests, look like bug fixes, and change few source lines."""
    out: list[Candidate] = []
    log = _git(upstream, "log", f"-n{limit}", "--no-merges", "--format=%H%x09%s")
    for line in log.splitlines():
        sha, _, subject = line.partition("\t")
        if grep and grep.lower() not in subject.lower():
            continue
        if not grep and (not FIX_WORDS.search(subject) or NOT_A_BUG.search(subject)):
            continue
        stat = _git(upstream, "show", "--numstat", "--format=", sha)
        source, tests, lines = [], [], 0
        for row in stat.splitlines():
            parts = row.split("\t")
            if len(parts) != 3:
                continue
            added, removed, path = parts
            if is_test(path) and path.endswith(".py"):
                tests.append(path)
            elif is_source(path):
                source.append(path)
                lines += int(added) + int(removed) if added.isdigit() and removed.isdigit() else 0
        if source and tests and lines <= max_lines:
            out.append(Candidate(sha, subject, source, tests, lines))
    return out


def build(upstream: Path, sha: str) -> tuple[Path, list[str]]:
    """A repo at the fix commit, plus one commit restoring the pre-fix source. Returns (repo, reverted files)."""
    sha = _git(upstream, "rev-parse", sha).strip()
    files = [p for p in _git(upstream, "diff", "--name-only", f"{sha}~1", sha).split() if is_source(p)]
    if not files:
        raise ValueError("that commit changes no source files")
    dest = REAL / f"{upstream.name}-{sha[:8]}"
    shutil.rmtree(dest, ignore_errors=True)
    subprocess.run(["git", "clone", "-q", "--no-hardlinks", str(upstream), str(dest)], check=True,
                   capture_output=True)
    _git(dest, "checkout", "-q", "-B", "main", sha)
    _git(dest, "checkout", f"{sha}~1", "--", *files)
    mods = sorted({Path(f).stem for f in files})
    env = {**os.environ, "GIT_AUTHOR_NAME": "Priya (teammate)", "GIT_AUTHOR_EMAIL": "priya@acme.test",
           "GIT_COMMITTER_NAME": "Priya (teammate)", "GIT_COMMITTER_EMAIL": "priya@acme.test"}
    subprocess.run(["git", "commit", "-q", "-am", f"Simplify {', '.join(mods)}"], cwd=dest, env=env, check=True,
                   capture_output=True)
    return dest, files


def check(repo: Path, sandbox: object) -> dict:
    """Is the case usable? The fix commit must be green and HEAD must be red, failing in the fix's tests."""
    head = _git(repo, "rev-parse", "HEAD").strip()
    fix = _git(repo, "rev-parse", "HEAD~1").strip()
    red = sandbox.run_tests(repo).report                       # type: ignore[attr-defined]
    _git(repo, "checkout", "-q", fix)
    try:
        green = sandbox.run_tests(repo).report                 # type: ignore[attr-defined]
    finally:
        _git(repo, "checkout", "-q", "main")
    fix_tests = [p for p in _git(repo, "diff", "--name-only", f"{fix}~1", fix).split() if is_test(p)]
    failing = list(red.failing) if red else []
    return {
        "head": head,
        "tests": red.total if red else 0,
        "fix_commit_green": bool(green and green.green),
        "head_red": bool(red and not red.green),
        "failing": failing,
        "failing_in_fix_tests": bool(failing) and all(any(f.startswith(t) for t in fix_tests) for f in failing),
    }
