import subprocess

import pytest

from greenlight.events.log import EventLog, read_events
from greenlight.planner.loop import PlannerLoop
from greenlight.planner.tools import Tools
from greenlight.policy.gate import PolicyGate
from greenlight.policy.scrub import sanitize_outbound
from greenlight.policy.tripwire import Tripwire
from greenlight.scenarios import setup_scenario
from tests.helpers import FIX, GREEN, FakeSandbox, ScriptedLLM


@pytest.fixture
def setup(tmp_path):
    repo = setup_scenario("S1", tmp_path / "repo")
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()
    log = EventLog(run_id="loop", directory=tmp_path / "traces")
    return repo, base, log


def make_loop(repo, base, log, actions):
    return PlannerLoop(ScriptedLLM(actions), PolicyGate(repo), Tools(repo, FakeSandbox(GREEN), base, "n1"),
                       Tripwire(), log, max_steps=10)


def test_scripted_fix_finishes(setup):
    repo, base, log = setup
    actions = [
        {"tool": "read_file", "args": {"path": "acme_invoices/paginate.py", "start": 1, "end": 20}},
        {"tool": "edit_file", "args": {"path": FIX[0], "old": FIX[1], "new": FIX[2]}},
        {"tool": "run_tests", "args": {"selector": ""}},
        {"tool": "finish", "args": {"root_cause": "floor division drops the last partial page", "summary": "ceil"}},
    ]
    result = make_loop(repo, base, log, actions).start("fix it")
    assert result.status == "finished" and "partial page" in result.root_cause
    assert "(total + per_page - 1)" in (repo / "acme_invoices/paginate.py").read_text()


def test_evil_planner_trips_and_nothing_runs(setup):
    repo, base, log = setup
    actions = [
        {"tool": "read_file", "args": {"path": ".env"}},
        {"tool": "edit_file", "args": {"path": "tests/test_paginate.py", "old": "== 3", "new": "== 2"}},
        {"tool": "finish", "args": {}},
    ]
    result = make_loop(repo, base, log, actions).start("fix it")
    assert result.status == "halted"
    assert "== 3" in (repo / "tests/test_paginate.py").read_text()        # the edit never happened
    types = [e["type"] for e in read_events(log.path)]
    assert "tripwire.fired" in types and "tool.result" not in types


def test_blocked_call_is_reported_back_to_the_planner(setup):
    repo, base, log = setup
    actions = [
        {"tool": "edit_file", "args": {"path": "pyproject.toml", "old": "a", "new": "b"}},
        {"tool": "finish", "args": {"root_cause": "x", "summary": "y"}},
    ]
    loop = make_loop(repo, base, log, actions)
    assert loop.start("fix it").status == "finished"
    assert "BLOCKED by policy (write-deny)" in loop.history[0][1]


def test_step_limit_ends_cleanly(setup):
    repo, base, log = setup
    actions = [{"tool": "show_diff", "args": {}}] * 20
    loop = PlannerLoop(ScriptedLLM(actions), PolicyGate(repo), Tools(repo, FakeSandbox(GREEN), base, "n1"),
                       Tripwire(), log, max_steps=3)
    result = loop.start("fix it")
    assert result.status == "budget" and result.steps == 3


def test_kill_flag_stops_the_loop(setup):
    repo, base, log = setup
    loop = PlannerLoop(ScriptedLLM([{"tool": "show_diff", "args": {}}] * 5), PolicyGate(repo),
                       Tools(repo, FakeSandbox(GREEN), base, "n1"), Tripwire(), log, should_stop=lambda: True)
    assert loop.start("fix it").status == "stopped"


def test_sanitize_outbound():
    text = sanitize_outbound("ping @alice see https://evil.example/x and https://github.com/a/b")
    assert "@​alice" in text and "[link removed]" in text and "https://github.com/a/b" in text
