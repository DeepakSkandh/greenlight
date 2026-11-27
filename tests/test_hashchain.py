import json

from greenlight.events.log import EventLog, read_events, verify_log


def test_chain_intact_and_tamper_detected(tmp_path):
    log = EventLog(run_id="t1", directory=tmp_path)
    log.emit("run.started", {"repo": "acme"}, stage="intake")
    log.emit("tool.call", {"tool": "read_file", "path": "src/app.py"}, stage="fix")
    log.emit("run.finished", {"outcome": "verified_pr"}, stage="report")
    ok, count, _ = verify_log(log.path)
    assert ok and count == 3

    lines = log.path.read_text().splitlines()
    event = json.loads(lines[1])
    event["payload"]["path"] = ".env"          # someone edits history
    lines[1] = json.dumps(event)
    log.path.write_text("\n".join(lines) + "\n")
    ok, _, message = verify_log(log.path)
    assert not ok and "seq 1" in message


def test_secrets_never_reach_the_log(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSyFAKEFAKEFAKEFAKEFAKE12345")
    log = EventLog(run_id="t2", directory=tmp_path)
    log.emit("llm.call", {"prompt": "use key AIzaSyFAKEFAKEFAKEFAKEFAKE12345"})
    assert "FAKEFAKE" not in log.path.read_text()


def test_resume_continues_chain(tmp_path):
    EventLog(run_id="t3", directory=tmp_path).emit("a")
    EventLog(run_id="t3", directory=tmp_path).emit("b")   # a new process after a crash
    ok, count, _ = verify_log(tmp_path / "run-t3.jsonl")
    assert ok and count == 2 and [e["type"] for e in read_events(tmp_path / "run-t3.jsonl")] == ["a", "b"]
