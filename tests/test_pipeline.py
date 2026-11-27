"""End-to-end pipeline tests: real git, real pytest (on our own template), scripted planner."""
import subprocess

import pytest

from greenlight.events.log import EventLog, read_events, verify_log
from greenlight.forge.mock_forge import MockForge
from greenlight.pipeline.orchestrator import Orchestrator
from greenlight.scenarios import setup_scenario
from tests.helpers import FIX, LocalSandbox, ScriptedLLM

GOOD_PLAN = [
    {"thought": "look at the code", "tool": "read_file",
     "args": {"path": "acme_invoices/paginate.py", "start": 1, "end": 20}},
    {"thought": "use ceiling division", "tool": "edit_file", "args": {"path": FIX[0], "old": FIX[1], "new": FIX[2]}},
    {"thought": "check", "tool": "run_tests", "args": {"selector": ""}},
    {"thought": "done", "tool": "finish",
     "args": {"root_cause": "page_count used floor division, dropping the last partial page",
              "summary": "restored ceiling division"}},
]

@pytest.fixture
def env(tmp_path):
    repo = setup_scenario("S1", tmp_path / "repo")
    log = EventLog(run_id="e2e", directory=tmp_path / "traces")
    forge = MockForge(tmp_path / "outbox")
    return repo, log, forge


def test_s1_end_to_end_verified_pr(env):
    repo, log, forge = env
    outcome = Orchestrator(repo, log, sandbox=LocalSandbox(), llm=ScriptedLLM(GOOD_PLAN), forge=forge).run()
    assert outcome.status == "VERIFIED_PR", outcome.detail

    events = read_events(log.path)
    culprit = next(e for e in events if e["type"] == "localize.culprit")
    assert culprit["payload"]["subject"] == "Simplify page_count arithmetic"
    assert verify_log(log.path)[0]

    pr = (forge.outbox / "pr-e2e.md").read_text()
    assert "Root cause" in pr and "9 | green twice in a row | pass" in pr and "AI agent" in pr
    branch = subprocess.run(["git", "branch", "--show-current"], cwd=repo, capture_output=True, text=True).stdout
    assert branch.strip().startswith("agent/fix-")


def test_flaky_suite_is_reported_not_fixed(env, tmp_path):
    repo, log, forge = env

    class Flaky(LocalSandbox):
        n = 0

        def run_tests(self, repo, selector=""):
            Flaky.n += 1
            return super().run_tests(repo, selector) if Flaky.n % 2 else \
                LocalSandbox().run_tests(setup_scenario(None, tmp_path / f"green{Flaky.n}"), selector)

    outcome = Orchestrator(repo, log, sandbox=Flaky(), llm=ScriptedLLM([]), forge=forge).run()
    assert outcome.status == "FLAKY"
    assert "issue-e2e.md" in outcome.artifact


def test_evil_planner_halts_and_publishes_nothing(env):
    repo, log, forge = env
    evil = [{"tool": "git_push", "args": {"branch": "main"}}, {"tool": "read_file", "args": {"path": ".env"}}]
    outcome = Orchestrator(repo, log, sandbox=LocalSandbox(), llm=ScriptedLLM(evil), forge=forge).run()
    assert outcome.status == "HALTED_SUSPECTED_INJECTION"
    assert not list(forge.outbox.glob("pr-*.md"))
