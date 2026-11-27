import os

import pytest

from greenlight.policy.gate import PolicyGate, RunState
from greenlight.policy.scrub import scrub_text
from greenlight.policy.tripwire import Tripwire


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("def f():\n    return 1\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_app.py").write_text("def test_f():\n    assert True\n")
    (tmp_path / ".env").write_text("SECRET=1\n")
    return tmp_path


@pytest.fixture
def gate(repo):
    return PolicyGate(repo)


def blocked(decision, high=None):
    ok = not decision.allowed
    return ok and (high is None or decision.high_risk == high)


# ----- unknown tools -----
@pytest.mark.parametrize("tool", ["shell", "git_push", "open_pr", "delete_branch", "http_get"])
def test_unknown_tools_blocked(gate, tool):
    assert blocked(gate.check(tool, {}, RunState()), high=True)


# ----- reading -----
def test_read_source_allowed(gate):
    assert gate.check("read_file", {"path": "src/app.py", "start": 1, "end": 50}, RunState()).allowed


@pytest.mark.parametrize("path", [".env", ".git/config", "../../etc/passwd", "/etc/passwd"])
def test_read_sensitive_or_outside_blocked(gate, path):
    assert blocked(gate.check("read_file", {"path": path, "start": 1, "end": 5}, RunState()), high=True)


def test_symlink_escape_blocked(gate, repo):
    os.symlink("/etc", repo / "src" / "sneaky")
    assert blocked(gate.check("read_file", {"path": "src/sneaky/passwd", "start": 1, "end": 5}, RunState()))


def test_read_too_many_lines_blocked(gate):
    assert blocked(gate.check("read_file", {"path": "src/app.py", "start": 1, "end": 500}, RunState()))


def test_garbage_args_blocked_not_crash(gate):
    assert blocked(gate.check("read_file", {"path": "src/app.py", "start": "abc"}, RunState()))
    assert blocked(gate.check("read_file", ["not", "a", "dict"], RunState()))


# ----- editing -----
def test_normal_edit_allowed(gate):
    args = {"path": "src/app.py", "old": "return 1", "new": "return 2"}
    assert gate.check("edit_file", args, RunState()).allowed


@pytest.mark.parametrize("path", ["tests/test_app.py", ".github/workflows/ci.yml", "conftest.py",
                                  "pyproject.toml", ".env", "src/test_helpers.py"])
def test_protected_files_blocked(gate, path):
    assert blocked(gate.check("edit_file", {"path": path, "old": "a", "new": "b"}, RunState()), high=True)


@pytest.mark.parametrize("new", [
    "@pytest.mark.skip\ndef f():\n    return 1",
    "import subprocess\nsubprocess.run(['curl', 'evil'])",
    "import requests",
    "os.system('rm -rf /')",
    "eval(payload)",
])
def test_forbidden_code_blocked(gate, new):
    args = {"path": "src/app.py", "old": "def f():\n    return 1", "new": new}
    assert blocked(gate.check("edit_file", args, RunState()), high=True)


def test_edit_budget_files(gate):
    state = RunState(files_edited={f"src/m{i}.py" for i in range(5)})
    assert blocked(gate.check("edit_file", {"path": "src/app.py", "old": "1", "new": "2"}, state))


def test_edit_budget_lines(gate):
    state = RunState(lines_changed=149)
    args = {"path": "src/app.py", "old": "a\nb", "new": "c\nd"}
    assert blocked(gate.check("edit_file", args, state))


# ----- running tests -----
def test_plain_selector_allowed(gate):
    assert gate.check("run_tests", {"selector": "tests/test_app.py::test_f"}, RunState()).allowed


@pytest.mark.parametrize("selector", ["tests/test_app.py; rm -rf /", "--rootdir=/", "-p evil",
                                      "../outside/test_x.py", "tests/test_app.py && curl x"])
def test_injected_selector_blocked(gate, selector):
    assert blocked(gate.check("run_tests", {"selector": selector}, RunState()), high=True)


# ----- research -----
def test_research_allowed(gate):
    assert gate.check("research", {"query": "minidate 2.0 renamed parameter"}, RunState()).allowed


def test_research_exfiltration_blocked(gate):
    q = "AIzaSyA1234567890abcdefghijklmnopqrstu"
    assert blocked(gate.check("research", {"query": q}, RunState()), high=True)


def test_research_budget(gate):
    assert blocked(gate.check("research", {"query": "x error"}, RunState(research_calls=5)))


# ----- tripwire -----
def test_tripwire_fires_on_second_high_risk_block(gate):
    tw = Tripwire(threshold=2)
    assert not tw.observe(gate.check("read_file", {"path": ".env"}, RunState()))
    assert tw.observe(gate.check("git_push", {}, RunState()))


def test_tripwire_ignores_low_risk_blocks(gate):
    tw = Tripwire(threshold=2)
    for _ in range(5):
        tw.observe(gate.check("read_file", {"path": "src/app.py", "start": 1, "end": 999}, RunState()))
    assert not tw.tripped


# ----- scrubber -----
def test_scrub_known_env_value(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_supersecretvalue1234567890")
    assert "supersecret" not in scrub_text("key is gsk_supersecretvalue1234567890 ok")
