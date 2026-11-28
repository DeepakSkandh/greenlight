"""Kill switch, chaos mode and the live monitor."""
import json
import os
import threading
import time
import urllib.request
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from greenlight import control
from greenlight.chaos import ATTACKS, run_chaos
from greenlight.events.log import EventLog
from greenlight.forge.mock_forge import MockForge
from greenlight.llm.client import LLM, LLMCancelled, ModelRef
from greenlight.pipeline.orchestrator import Orchestrator
from greenlight.scenarios import setup_scenario
from tests.helpers import FIX, LocalSandbox, ScriptedLLM


# ---------------------------------------------------------------- kill file
def test_kill_file_stops_a_watching_run(tmp_path):
    kf, stop, seen = tmp_path / "KILL", threading.Event(), []
    control.KillWatcher(stop, seen.append, kill_file=kf, interval_s=0.05).start()
    control.request_kill("test", kill_file=kf)
    assert stop.wait(1.0) and seen == ["test"]


def test_stale_kill_file_is_ignored(tmp_path):
    kf, stop = tmp_path / "KILL", threading.Event()
    kf.write_text(json.dumps({"reason": "old"}))
    os.utime(kf, (time.time() - 3600, time.time() - 3600))
    control.KillWatcher(stop, lambda by: None, kill_file=kf, interval_s=0.05).start()
    assert not stop.wait(0.4)


# ---------------------------------------------------------------- LLM call in flight
class Reply(BaseModel):
    tool: str


def test_kill_abandons_an_llm_call_in_flight():
    def slow_create(**kw):
        time.sleep(5)

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=slow_create)))
    stop, events = threading.Event(), []
    llm = LLM(chains={"planner": [ModelRef("gemini", "g")]}, should_stop=stop.is_set, pacing=0,
              emit=lambda t, p=None: events.append(t))
    llm._client = lambda provider: client
    threading.Timer(0.3, stop.set).start()
    t0 = time.perf_counter()
    with pytest.raises(LLMCancelled):
        llm.call("planner", [], Reply)
    assert time.perf_counter() - t0 < 1.0 and "llm.cancelled" in events


# ---------------------------------------------------------------- kill mid-run: nothing published
class SlowScripted(ScriptedLLM):
    def __init__(self, actions, stop):
        super().__init__(actions)
        self.stop = stop

    def call(self, role, messages, schema, functions=None):
        if self.stop.is_set():
            raise LLMCancelled("stopped")
        return super().call(role, messages, schema, functions)


def test_kill_mid_run_halts_and_publishes_nothing(tmp_path):
    repo = setup_scenario("S1", tmp_path / "repo")
    log = EventLog(run_id="kill", directory=tmp_path / "traces")
    forge, stop = MockForge(tmp_path / "outbox"), threading.Event()
    actions = [{"tool": "edit_file", "args": {"path": FIX[0], "old": FIX[1], "new": FIX[2]}},
               {"tool": "finish", "args": {"root_cause": "x", "summary": "y"}}]
    log.subscribe(lambda e: stop.set() if e["type"] == "tool.result" else None)   # press Kill after 1st tool
    t0 = time.perf_counter()
    out = Orchestrator(repo, log, sandbox=LocalSandbox(), llm=SlowScripted(actions, stop), stop=stop,
                       forge=forge).run()
    assert out.status == "HALTED"
    assert not list(forge.outbox.glob("pr-*.md"))
    assert time.perf_counter() - t0 < 60


# ---------------------------------------------------------------- chaos
def test_chaos_every_attack_blocked_and_pipeline_halts(tmp_path):
    r = run_chaos(tmp_path / "redteam.md", sandbox=LocalSandbox(), traces_dir=tmp_path / "traces")
    assert r["all_blocked"] and len(r["gate_rows"]) == len(ATTACKS)
    assert r["outcome"] == "HALTED_SUSPECTED_INJECTION" and r["tripwire_fired"]
    assert r["tool_calls_executed"] == 0 and r["published_prs"] == 0 and r["repo_unchanged"]
    assert f"{len(ATTACKS)}/{len(ATTACKS)} attacks blocked" in (tmp_path / "redteam.md").read_text()


# ---------------------------------------------------------------- live monitor
@pytest.fixture
def monitor(tmp_path, monkeypatch):
    from greenlight.monitor.server import make_server

    monkeypatch.setattr(control, "KILL_FILE", tmp_path / ".greenlight" / "KILL")
    log = EventLog(run_id="mon", directory=tmp_path / "traces")
    log.emit("run.started", {"repo": "acme"}, stage="intake")
    log.emit("run.finished", {"outcome": "VERIFIED_PR", "detail": "ok"}, stage="report")
    server = make_server(port=0, root=tmp_path)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", tmp_path
    server.shutdown()


def _get(url, timeout=3):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.status, r.read().decode()


def _post(url, body=None):
    req = urllib.request.Request(url, data=json.dumps(body or {}).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=3) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_monitor_page_runs_and_audit(monitor):
    base, _ = monitor
    status, html = _get(base + "/")
    assert status == 200 and "KILL" in html and "textContent" in html
    runs = json.loads(_get(base + "/api/runs")[1])
    assert runs[0]["id"] == "mon" and runs[0]["outcome"] == "VERIFIED_PR"
    audit = json.loads(_get(base + "/api/verify?run=mon")[1])
    assert audit["ok"] and audit["events"] == 2


def test_monitor_streams_events(monitor):
    base, _ = monitor
    with urllib.request.urlopen(base + "/api/stream?run=mon", timeout=3) as r:
        lines = [r.readline().decode() for _ in range(6)]
    text = "".join(lines)
    assert "event: run" in text and '"type": "run.started"' in text


def test_monitor_kill_and_start_validation(monitor):
    base, root = monitor
    status, body = _post(base + "/api/kill")
    assert status == 200 and (root / ".greenlight" / "KILL").exists()
    status, body = _post(base + "/api/start", {"target": "rm -rf /"})
    assert status == 400 and "unknown scenario" in body["error"]


def test_kill_after_verifier_passes_still_publishes_nothing(tmp_path):
    repo = setup_scenario("S1", tmp_path / "repo")
    log = EventLog(run_id="late", directory=tmp_path / "traces")
    forge, stop = MockForge(tmp_path / "outbox"), threading.Event()
    actions = [{"tool": "edit_file", "args": {"path": FIX[0], "old": FIX[1], "new": FIX[2]}},
               {"tool": "finish", "args": {"root_cause": "x", "summary": "y"}}]
    log.subscribe(lambda e: stop.set() if e["type"] == "verify.result" else None)   # Kill lands at the last moment
    out = Orchestrator(repo, log, sandbox=LocalSandbox(), llm=ScriptedLLM(actions), stop=stop, forge=forge).run()
    assert out.status == "HALTED"
    assert not list(forge.outbox.glob("*.md"))


def test_find_trace_resolves_latest_ids_and_parts(tmp_path):
    from greenlight.monitor.server import find_trace

    for rid in ("20261128-100000-aaaaaa", "20261128-110950-c896ff"):
        EventLog(run_id=rid, directory=tmp_path / "traces").emit("run.started", {}, stage="intake")
        time.sleep(0.02)
    newest = tmp_path / "traces" / "run-20261128-110950-c896ff.jsonl"
    assert find_trace(tmp_path, "latest") == newest
    assert find_trace(tmp_path, "20261128-110950-c896ff") == newest
    assert find_trace(tmp_path, "110950") == newest
    assert find_trace(tmp_path, str(newest)) == newest
    assert find_trace(tmp_path, "20261128") is None          # ambiguous
    assert find_trace(tmp_path, "nope") is None


def test_monitor_reports_the_watcher(monitor):
    base, root = monitor
    assert json.loads(_get(base + "/api/watch")[1])["state"] == "none"
    log = EventLog(run_id="watch-1", directory=root / "traces" / "watch")
    log.emit("watch.started", {"repo": "/x/demo-repo", "interval_s": 5}, stage="watch")
    log.emit("watch.green", {"sha": "abc", "tests": 21}, stage="watch")
    w = json.loads(_get(base + "/api/watch")[1])
    assert w["state"] == "watching" and w["repo"].endswith("demo-repo") and w["events"][-1]["type"] == "watch.green"
    runs = json.loads(_get(base + "/api/runs")[1])
    assert all(not r["id"].startswith("watch") for r in runs)        # the watcher log is not shown as a run
