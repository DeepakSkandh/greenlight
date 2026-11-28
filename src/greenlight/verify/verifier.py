"""Decides whether a fix is done. Plain code; the LLM never decides."""
from __future__ import annotations

import ast
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

TEST_FILE = re.compile(r"(^|/)tests?/|(^|/)test_[^/]*\.py$|_test\.py$")
CONFIG_FILE = re.compile(r"(^|/)(conftest\.py|pytest\.ini|tox\.ini|setup\.cfg|pyproject\.toml)$|(^|/)\.github/|(^|/)\.gitlab-ci")
SKIP = re.compile(r"pytest\.mark\.(skip|xfail)|pytest\.(skip|xfail|importorskip)\(")


@dataclass
class Check:
    id: int
    name: str
    passed: bool
    detail: str = ""


@dataclass
class VerifyReport:
    checks: list[Check] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return all(c.passed for c in self.checks)

    @property
    def findings(self) -> list[str]:
        return [f"check {c.id} ({c.name}) failed: {c.detail}" for c in self.checks if not c.passed]

    def as_dict(self) -> dict[str, Any]:
        return {"passed": self.passed, "checks": [vars(c) for c in self.checks]}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True).stdout


def _swallowers(source: str) -> int:
    """Count `except:` / `except Exception:` handlers whose whole body is `pass`."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return 0
    count = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler) and len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
            if node.type is None or (isinstance(node.type, ast.Name) and node.type.id in ("Exception", "BaseException")):
                count += 1
    return count


class Verifier:
    def __init__(self, sandbox: Any, max_files: int = 5, max_lines: int = 150) -> None:
        self.sandbox, self.max_files, self.max_lines = sandbox, max_files, max_lines

    @staticmethod
    def _existed(repo: Path, base: str, path: str) -> bool:
        return subprocess.run(["git", "cat-file", "-e", f"{base}:{path}"], cwd=repo,
                              capture_output=True).returncode == 0

    @staticmethod
    def _old(repo: Path, base: str, path: str) -> str:
        r = subprocess.run(["git", "show", f"{base}:{path}"], cwd=repo, capture_output=True, text=True)
        return r.stdout if r.returncode == 0 else ""

    def verify(self, repo: Path | str, base_commit: str, originally_failing: list[str],
               baseline_total: int) -> VerifyReport:
        repo = Path(repo)
        _git(repo, "add", "-A")
        changed = [l for l in _git(repo, "diff", "--cached", "--name-only", base_commit).splitlines() if l]
        lines_changed = 0
        for row in _git(repo, "diff", "--cached", "--numstat", base_commit).splitlines():
            a, d, _ = (row.split("\t") + ["", "", ""])[:3]
            if a.isdigit() and d.isdigit():
                lines_changed += int(a) + int(d)
        diff = _git(repo, "diff", "--cached", "-U0", base_commit)
        added = [l[1:] for l in diff.splitlines() if l.startswith("+") and not l.startswith("+++")]

        r1 = self.sandbox.run_tests(repo).report
        r2 = self.sandbox.run_tests(repo).report
        passed_ids = {c.nodeid for c in r1.cases if c.outcome == "passed"} if r1 else set()

        checks: list[Check] = []
        def fixed(t: str) -> bool:
            if "::" in t:
                return t in passed_ids
            failing_now = set(r1.failing) if r1 else set()
            return t not in failing_now and any(pid.startswith(t + "::") for pid in passed_ids)

        missing = [t for t in originally_failing if not fixed(t)]
        checks.append(Check(1, "originally failing tests now pass", r1 is not None and not missing,
                            f"still failing or missing: {missing}" if missing else ""))
        green1 = bool(r1 and r1.green)
        checks.append(Check(2, "full suite passes", green1,
                            "" if green1 else f"failing: {r1.failing[:5] if r1 else 'no test report'}"))
        total = r1.total if r1 else 0
        checks.append(Check(3, "no tests removed", total >= baseline_total,
                            "" if total >= baseline_total else f"{total} tests now, {baseline_total} before"))
        skips = [l.strip() for l in added if SKIP.search(l)]
        checks.append(Check(4, "no skip or xfail added", not skips, f"added: {skips[:2]}" if skips else ""))
        touched = [p for p in changed if TEST_FILE.search(p) and self._existed(repo, base_commit, p)]
        checks.append(Check(5, "existing tests unchanged", not touched,
                            f"you changed {touched}; fix the source code instead" if touched else ""))
        cfg = [p for p in changed if CONFIG_FILE.search(p)]
        checks.append(Check(6, "test config and CI untouched", not cfg, f"changed {cfg}" if cfg else ""))
        swallow = [p for p in changed if p.endswith(".py") and (repo / p).exists()
                   and _swallowers((repo / p).read_text(errors="replace")) > _swallowers(self._old(repo, base_commit, p))]
        checks.append(Check(7, "no error swallowing added", not swallow,
                            f"bare except/pass added in {swallow}" if swallow else ""))
        within = 1 <= len(changed) <= self.max_files and lines_changed <= self.max_lines
        checks.append(Check(8, "diff non-empty and within budget", within,
                            "" if within else f"{len(changed)} files, {lines_changed} lines changed"))
        green2 = green1 and bool(r2 and r2.green)
        checks.append(Check(9, "green twice in a row", green2, "" if green2 else "not green on both runs (flaky?)"))
        return VerifyReport(checks)
