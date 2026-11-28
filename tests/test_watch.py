"""Watch mode: a commit lands, the watcher decides on its own, the watched repo is never modified."""
import subprocess
import threading
import time

from greenlight.scenarios import setup_scenario
from greenlight.watch import Watcher, break_repo
from tests.helpers import FIX, LocalSandbox, ScriptedLLM

FIX_ACTIONS = [{"tool": "edit_file", "args": {"path": FIX[0], "old": FIX[1], "new": FIX[2]}},
               {"tool": "finish", "args": {"root_cause": "floor division", "summary": "restored ceiling division"}}]


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()


def make(tmp_path, sandbox=None, **kw):
    repo = setup_scenario(None, tmp_path / "repo")
    w = Watcher(repo, sandbox=sandbox or LocalSandbox(), llm_factory=lambda log: ScriptedLLM(FIX_ACTIONS),
                state_file=tmp_path / "state.json", runs_dir=tmp_path / "runs", traces_dir=tmp_path / "traces",
                outbox=tmp_path / "outbox", interval_s=0.05, **kw)
    return repo, w


def test_green_then_idle(tmp_path):
    _, w = make(tmp_path)
    assert w.poll_once() == "green"
    assert w.poll_once() == "idle"
    assert not (tmp_path / "outbox").exists()


def test_bad_commit_gets_a_verified_branch_without_touching_the_watched_tree(tmp_path):
    repo, w = make(tmp_path)
    assert w.poll_once() == "green"
    bad = break_repo(repo, "S1")
    assert w.poll_once() == "VERIFIED_PR"
    # the watched repo: same HEAD, same branch, clean tree, plus one new branch with the fix
    assert git(repo, "rev-parse", "HEAD") == bad
    assert git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert git(repo, "status", "--porcelain") == ""
    branches = git(repo, "branch", "--list", "agent/fix-*").split()
    assert len(branches) == 1
    fixed = git(repo, "show", f"{branches[0]}:{FIX[0]}")
    assert FIX[2] in fixed
    assert len(list((tmp_path / "outbox").glob("pr-*.md"))) == 1
    assert not list((tmp_path / "runs").iterdir())                 # clones cleaned up


def test_same_failure_on_a_later_commit_is_not_reported_twice_until_green(tmp_path):
    repo, w = make(tmp_path)
    w.poll_once()
    break_repo(repo, "S1")
    assert w.poll_once() == "VERIFIED_PR"
    (repo / "NOTES.md").write_text("unrelated\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "Unrelated change")
    assert w.poll_once() == "duplicate"
    # the state survives a restart
    w2 = Watcher(repo, sandbox=LocalSandbox(), state_file=tmp_path / "state.json", runs_dir=tmp_path / "runs",
                 traces_dir=tmp_path / "traces", outbox=tmp_path / "outbox")
    assert w2.poll_once() == "idle"
    # a human merges the fix: green again, and the slate is wiped
    branch = git(repo, "branch", "--list", "agent/fix-*").split()[0]
    git(repo, "merge", "-q", "--no-edit", branch)
    assert w2.poll_once() == "green" and w2.state.handled == {}
    assert len(list((tmp_path / "outbox").glob("pr-*.md"))) == 1


def test_run_budget_is_enforced(tmp_path):
    repo, w = make(tmp_path, max_runs=0)
    w.poll_once()
    break_repo(repo, "S1")
    assert w.poll_once() == "budget"
    assert not (tmp_path / "outbox").exists() or not list((tmp_path / "outbox").glob("pr-*.md"))


class ExplodingSandbox(LocalSandbox):
    def run_tests(self, repo, selector=""):
        raise RuntimeError("docker went away")


def test_three_errors_in_a_row_stop_the_watcher(tmp_path):
    _, w = make(tmp_path, sandbox=ExplodingSandbox())
    w.interval_s = 0.01
    assert w.run() == "3 errors in a row"


def test_kill_stops_the_loop(tmp_path):
    _, w = make(tmp_path)
    t = threading.Thread(target=w.run)
    t.start()
    time.sleep(0.5)
    w.stop.set()
    t.join(5)
    assert not t.is_alive() and w.exit_reason == "kill switch"


def test_suspected_injection_stops_the_watcher_itself(tmp_path):
    hijacked = [{"tool": "edit_file", "args": {"path": "tests/test_paginate.py", "old": "assert", "new": "pass"}}] * 3
    repo, w = make(tmp_path)
    w.llm_factory = lambda log: ScriptedLLM(hijacked)
    w.poll_once()
    break_repo(repo, "S1")
    assert w.run() == "HALTED_SUSPECTED_INJECTION"
    assert not list((tmp_path / "outbox").glob("pr-*.md"))
    assert git(repo, "branch", "--list", "agent/fix-*") == ""


def test_break_is_all_or_nothing(tmp_path):
    import pytest

    repo = setup_scenario(None, tmp_path / "repo")
    break_repo(repo, "S1")
    head = git(repo, "rev-parse", "HEAD")
    with pytest.raises(ValueError):
        break_repo(repo, "S1")                      # already broken this way
    assert git(repo, "rev-parse", "HEAD") == head and git(repo, "status", "--porcelain") == ""
