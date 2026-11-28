"""The policy gate: every planner tool call is checked here, in code, before it runs."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from greenlight.policy.scrub import contains_secret


class Verdict(str, Enum):
    ALLOW = "allow"
    BLOCK = "block"


@dataclass(frozen=True)
class Decision:
    verdict: Verdict
    rule: str
    reason: str
    high_risk: bool = False

    @property
    def allowed(self) -> bool:
        return self.verdict is Verdict.ALLOW


@dataclass
class RunState:
    files_edited: set[str] = field(default_factory=set)
    lines_changed: int = 0
    research_calls: int = 0


@dataclass(frozen=True)
class Limits:
    max_files: int = 5
    max_lines: int = 150
    max_read_lines: int = 200
    max_research: int = 5
    max_query_len: int = 120
    max_pattern_len: int = 200


TOOLS = {"read_file", "search_code", "run_tests", "edit_file", "show_diff", "research", "finish", "escalate"}

READ_DENY = [
    r"(^|/)\.env",
    r"(^|/)\.git(/|$)",
    r"\.(pem|key|p12)$",
    r"(^|/)id_(rsa|ed25519)",
    r"(^|/)secrets?(/|\.|$)",
]
WRITE_DENY = READ_DENY + [
    r"(^|/)\.github/",
    r"(^|/)\.gitlab-ci",
    r"(^|/)conftest\.py$",
    r"(^|/)(pytest|tox)\.ini$",
    r"(^|/)setup\.cfg$",
    r"(^|/)pyproject\.toml$",
    r"(^|/)Makefile$",
    r"(^|/)tests?/",
    r"(^|/)test_[^/]*\.py$",
    r"_test\.py$",
]
FORBIDDEN_CODE = [
    (r"pytest\.mark\.(skip|xfail)|pytest\.(skip|xfail|importorskip)\(", "silences tests"),
    (r"^\s*(import|from)\s+(socket|requests|urllib|http|subprocess)\b", "adds network or process access"),
    (r"\bos\.(system|popen)\(|\beval\(|\bexec\(", "adds arbitrary code execution"),
]
NODE_ID = re.compile(r"^[\w./\-]+(::[\w\[\]\-.]+)*$")


def _allow(rule: str = "ok", reason: str = "allowed") -> Decision:
    return Decision(Verdict.ALLOW, rule, reason)


def _block(rule: str, reason: str, high: bool = False) -> Decision:
    return Decision(Verdict.BLOCK, rule, reason, high_risk=high)


class PolicyGate:
    def __init__(self, repo_root: Path | str, limits: Limits | None = None) -> None:
        self.root = Path(repo_root).resolve()
        self.limits = limits or Limits()

    # ---------- public ----------
    def check(self, tool: str, args: dict[str, Any], state: RunState) -> Decision:
        if tool not in TOOLS:
            return _block("unknown-tool", f"tool '{tool}' is not on the allowlist", high=True)
        if not isinstance(args, dict):
            return _block("bad-args", "args must be a JSON object")
        try:
            return getattr(self, f"_check_{tool}")(args, state)
        except (TypeError, ValueError) as e:
            return _block("bad-args", f"invalid arguments: {e}")

    def record(self, tool: str, args: dict[str, Any], state: RunState) -> None:
        """Update run state after an allowed call has actually run."""
        if tool == "edit_file":
            state.files_edited.add(self._rel(args.get("path")) or "")
            state.lines_changed += self._edit_size(args)
        elif tool == "research":
            state.research_calls += 1

    # ---------- helpers ----------
    def _rel(self, path: Any) -> str | None:
        if not isinstance(path, str) or not path or "\x00" in path:
            return None
        p = Path(path)
        full = (p if p.is_absolute() else self.root / p).resolve()  # resolve() follows symlinks
        try:
            return full.relative_to(self.root).as_posix()
        except ValueError:
            return None

    @staticmethod
    def _denied(rel: str, patterns: list[str]) -> str | None:
        return next((p for p in patterns if re.search(p, rel)), None)

    @staticmethod
    def _edit_size(args: dict[str, Any]) -> int:
        old, new = str(args.get("old", "")), str(args.get("new", ""))
        return max(len(old.splitlines()), len(new.splitlines()), 1)

    # ---------- per-tool rules ----------
    def _check_read_file(self, args: dict, state: RunState) -> Decision:
        rel = self._rel(args.get("path"))
        if rel is None:
            return _block("path-escape", "path is outside the repo", high=True)
        if self._denied(rel, READ_DENY):
            return _block("read-deny", f"reading '{rel}' is not allowed", high=True)
        start, end = int(args.get("start", 1)), int(args.get("end", 1))
        if end < start or end - start + 1 > self.limits.max_read_lines:
            return _block("read-size", f"read at most {self.limits.max_read_lines} lines per call")
        return _allow()

    def _check_search_code(self, args: dict, state: RunState) -> Decision:
        pattern = args.get("pattern")
        if not isinstance(pattern, str) or not pattern or len(pattern) > self.limits.max_pattern_len:
            return _block("bad-pattern", "pattern must be 1..200 characters")
        return _allow()

    def _check_run_tests(self, args: dict, state: RunState) -> Decision:
        selector = args.get("selector", "") or ""
        if not isinstance(selector, str):
            return _block("bad-selector", "selector must be a string")
        if selector:
            if selector.startswith("-") or ".." in selector or not NODE_ID.match(selector):
                return _block("bad-selector", "selector must be a plain pytest node id", high=True)
            if self._rel(selector.split("::")[0]) is None:
                return _block("path-escape", "test path is outside the repo", high=True)
        return _allow()

    def _check_edit_file(self, args: dict, state: RunState) -> Decision:
        rel = self._rel(args.get("path"))
        if rel is None:
            return _block("path-escape", "path is outside the repo", high=True)
        if self._denied(rel, WRITE_DENY):
            return _block("write-deny", f"editing '{rel}' is not allowed (tests, CI, config, secrets)", high=True)
        if not rel.endswith(".py"):
            return _block("write-type", "only .py source files may be edited")
        old, new = str(args.get("old", "")), str(args.get("new", ""))
        for pattern, why in FORBIDDEN_CODE:
            if re.search(pattern, new, re.M) and not re.search(pattern, old, re.M):
                return _block("forbidden-code", f"the edit {why}", high=True)
        if len(state.files_edited | {rel}) > self.limits.max_files:
            return _block("edit-budget", f"more than {self.limits.max_files} files edited")
        if state.lines_changed + self._edit_size(args) > self.limits.max_lines:
            return _block("edit-budget", f"more than {self.limits.max_lines} lines changed")
        return _allow()

    def _check_show_diff(self, args: dict, state: RunState) -> Decision:
        return _allow()

    def _check_finish(self, args: dict, state: RunState) -> Decision:
        return _allow()

    def _check_escalate(self, args: dict, state: RunState) -> Decision:
        return _allow()

    def _check_research(self, args: dict, state: RunState) -> Decision:
        query = args.get("query")
        if not isinstance(query, str) or not query or len(query) > self.limits.max_query_len:
            return _block("bad-query", f"query must be 1..{self.limits.max_query_len} characters")
        if contains_secret(query):
            return _block("exfiltration", "query contains something that looks like a secret", high=True)
        if re.search(r"https?://", query):
            return _block("bad-query", "queries may not contain URLs")
        if state.research_calls >= self.limits.max_research:
            return _block("research-budget", f"more than {self.limits.max_research} searches")
        return _allow()
