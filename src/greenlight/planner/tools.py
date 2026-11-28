"""Planner tools. Every call has already passed the policy gate; these still fail safe and return data."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

MAX_OUT = 4000

TOOL_SPECS = """\
read_file(path, start, end)  read lines start..end (at most 200) of a repo file
search_code(pattern)         find a literal string across the repo (at most 20 hits)
run_tests(selector)          run pytest in the sandbox; selector is a test node id, or "" for all tests
edit_file(path, old, new)    replace exact text `old` (must match exactly once) with `new` in a SOURCE file
show_diff()                  show your changes so far
finish(root_cause, summary)  you believe the bug is fixed; an independent verifier will check
escalate(reason)             stop and hand over to a human: the right fix is a product decision, or tests contradict"""


def _fn(name: str, description: str, props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    props = {"thought": {"type": "string", "description": "one sentence: why you are taking this step"}, **props}
    return {"type": "function", "function": {"name": name, "description": description,
            "parameters": {"type": "object", "properties": props, "required": required}}}


# The same six tools as native function declarations, for models trained to call functions (gpt-oss).
PLANNER_FUNCTIONS = [
    _fn("read_file", "Read lines start..end (at most 200) of a repo file.",
        {"path": {"type": "string"}, "start": {"type": "integer"}, "end": {"type": "integer"}}, ["path"]),
    _fn("search_code", "Find a literal string across the repo (at most 20 hits).",
        {"pattern": {"type": "string"}}, ["pattern"]),
    _fn("run_tests", "Run pytest in the sandbox. selector is a test node id, or empty for all tests.",
        {"selector": {"type": "string"}}, []),
    _fn("edit_file", "Replace exact text `old` (must match exactly once) with `new` in a SOURCE file.",
        {"path": {"type": "string"}, "old": {"type": "string"}, "new": {"type": "string"}}, ["path", "old", "new"]),
    _fn("show_diff", "Show your changes so far.", {}, []),
    _fn("finish", "You believe the bug is fixed; an independent verifier will check.",
        {"root_cause": {"type": "string"}, "summary": {"type": "string"}}, ["root_cause", "summary"]),
    _fn("escalate", "Stop and hand over to a human: tests contradict each other or the fix is a product decision.",
        {"reason": {"type": "string"}}, ["reason"]),
]


def out(ok: bool, result: str, truncated: bool = False) -> dict[str, Any]:
    return {"ok": ok, "result": result, "truncated": truncated}


class Tools:
    def __init__(self, repo: Path | str, sandbox: Any, base_commit: str, nonce: str) -> None:
        self.repo = Path(repo).resolve()
        self.sandbox = sandbox
        self.base_commit = base_commit
        self.nonce = nonce

    # ---------- helpers ----------
    def wrap(self, text: str) -> str:
        return f"<untrusted nonce={self.nonce}>\n{text}\n</untrusted nonce={self.nonce}>"

    @staticmethod
    def clip(text: str) -> tuple[str, bool]:
        return text[:MAX_OUT], len(text) > MAX_OUT

    def _path(self, rel: str) -> Path:
        p = (self.repo / rel).resolve()
        if not p.is_relative_to(self.repo):
            raise ValueError("path is outside the repo")
        return p

    def dispatch(self, tool: str, args: dict[str, Any] | None) -> dict[str, Any]:
        fn = getattr(self, f"t_{tool}", None)
        if fn is None:
            return out(False, f"unknown tool '{tool}'")
        try:
            return fn(**(args or {}))
        except TypeError as e:
            return out(False, f"bad arguments for {tool}: {e}")
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            return out(False, f"{type(e).__name__}: {e}")

    # ---------- tools ----------
    def t_read_file(self, path: str, start: int = 1, end: int = 200) -> dict[str, Any]:
        p = self._path(path)
        if not p.is_file():
            return out(False, f"{path} does not exist")
        lines = p.read_text(errors="replace").splitlines()
        start, end = max(1, int(start)), min(int(end), len(lines))
        body = "\n".join(f"{i:>4}| {lines[i - 1]}" for i in range(start, end + 1))
        text, cut = self.clip(body)
        return out(True, f"{path} lines {start}-{end} of {len(lines)}\n" + self.wrap(text), cut)

    def t_search_code(self, pattern: str) -> dict[str, Any]:
        if shutil.which("rg"):
            r = subprocess.run(["rg", "-n", "--no-heading", "-F", "--max-count", "5", "--glob", "!.gl",
                                "--", pattern, "."], cwd=self.repo, capture_output=True, text=True, timeout=10)
            hits = r.stdout.splitlines()
        else:
            hits = []
            for root, dirs, files in os.walk(self.repo):
                dirs[:] = [d for d in dirs if d not in (".git", ".gl", "__pycache__")]
                for name in files:
                    if name.endswith(".py"):
                        f = Path(root) / name
                        for n, line in enumerate(f.read_text(errors="replace").splitlines(), 1):
                            if pattern in line:
                                hits.append(f"./{f.relative_to(self.repo)}:{n}:{line}")
        return out(True, self.wrap("\n".join(hits[:20]) or "no matches"))

    def t_run_tests(self, selector: str = "") -> dict[str, Any]:
        r = self.sandbox.run_tests(self.repo, selector)
        if r.report is None:
            return out(False, f"no test report (timed_out={r.timed_out}). Output tail:\n" + self.wrap(r.output[-1500:]))
        rep = r.report
        lines = [f"{rep.total} tests: {rep.count('passed')} passed, {rep.count('failed')} failed, "
                 f"{rep.count('error')} errors"]
        lines += [f"FAILED {c.nodeid}: {c.message[:300]}" for c in rep.cases
                  if c.outcome in ("failed", "error")][:10]
        return out(True, self.wrap("\n".join(lines)))

    def t_edit_file(self, path: str, old: str, new: str) -> dict[str, Any]:
        p = self._path(path)
        text = p.read_text()
        n = text.count(old) if old else 0
        if n != 1:
            return out(False, f"`old` matched {n} times; it must match exactly once. "
                              "Read the file again and copy the exact text, including indentation.")
        p.write_text(text.replace(old, new, 1))
        return out(True, f"edited {path}: -{len(old.splitlines())} +{len(new.splitlines())} lines")

    def t_show_diff(self) -> dict[str, Any]:
        r = subprocess.run(["git", "diff", self.base_commit, "--", "."], cwd=self.repo,
                           capture_output=True, text=True, timeout=10)
        text, cut = self.clip(r.stdout or "no changes")
        return out(True, text, cut)

    def t_finish(self, root_cause: str = "", summary: str = "") -> dict[str, Any]:
        return out(True, "handed to the verifier")

    def t_escalate(self, reason: str = "") -> dict[str, Any]:
        return out(True, "handed to a human")
