"""Test doubles: a fake sandbox, a local pytest sandbox and a scripted LLM (also the basis of the red-team planner)."""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

from greenlight.llm.client import LLMResult
from greenlight.sandbox.docker_runner import RunResult, exclude_scratch
from greenlight.sandbox.junit import TestCase, TestReport, parse_junit

FAILING = "tests/test_paginate.py::test_page_count_rounds_up"
GREEN = [(f"tests/test_x.py::t{i}", "passed") for i in range(20)] + [(FAILING, "passed")]
RED = [(f"tests/test_x.py::t{i}", "passed") for i in range(20)] + [(FAILING, "failed")]
FIX = ("acme_invoices/paginate.py", "return total // per_page", "return (total + per_page - 1) // per_page")


class FakeSandbox:
    """Always returns the same report. For checking verifier and tool logic."""

    def __init__(self, cases):
        self.cases = cases

    def ensure_image(self):
        pass

    def kill(self):
        pass

    def run_tests(self, repo, selector=""):
        return RunResult(0, False, False, 0.1, "", TestReport([TestCase(n, o, "boom") for n, o in self.cases]))


class LocalSandbox:
    """Runs pytest directly on the host. ONLY for tests on our own template repo, never for untrusted code."""

    def ensure_image(self):
        pass

    def kill(self):
        pass

    def run_tests(self, repo, selector=""):
        repo = Path(repo)
        (repo / ".gl").mkdir(exist_ok=True)
        exclude_scratch(repo)
        junit = repo / ".gl" / "junit.xml"
        junit.unlink(missing_ok=True)
        cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--junitxml={junit}"]
        if selector:
            cmd.append(selector)
        t0 = time.perf_counter()
        r = subprocess.run(cmd, cwd=repo, capture_output=True, text=True, timeout=120)
        report = parse_junit(junit) if junit.exists() else None
        return RunResult(r.returncode, False, False, time.perf_counter() - t0, r.stdout[-4000:], report)


class ScriptedLLM:
    """Replays a fixed list of actions instead of calling a model."""

    def __init__(self, actions):
        self.actions = iter(actions)
        self.tokens_used = 0

    def call(self, role, messages, schema, functions=None):
        return LLMResult(schema.model_validate(next(self.actions)), "scripted", 0, 0, 0.0, 0)


class DyingLLM(ScriptedLLM):
    """Replays actions, then every model is 'down' (like a free tier hitting its limits)."""

    def call(self, role, messages, schema, functions=None):
        from greenlight.llm.client import LLMError

        try:
            return super().call(role, messages, schema, functions)
        except StopIteration:
            raise LLMError("all models failed for planner: RateLimitError") from None
