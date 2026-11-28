"""Live monitor: a small local web app (standard library only) that follows the newest run and can kill it.

- follows whichever trace is newest (runs started from the CLI, bench, trap or the dashboard itself)
- streams events with server-sent events
- Kill button: the same kill switch as `greenlight kill` and Ctrl-C
- binds to 127.0.0.1 only; the Start button only accepts known scenario ids
"""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from greenlight import control
from greenlight.config import ROOT
from greenlight.events.log import verify_log

STATIC = Path(__file__).parent / "static" / "index.html"


def all_traces(root: Path) -> list[Path]:
    dirs = [root / "traces", *root.glob("bench*/traces"), *root.glob("tests/trap-pack/**/traces")]
    files = [f for d in dirs if d.is_dir() for f in d.glob("run-*.jsonl")]
    return sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)


def find_trace(root: Path, target: str) -> Path | None:
    """A trace by file path, 'latest', full run id, or a unique part of one (e.g. '110950')."""
    if target and Path(target).is_file():
        return Path(target)
    traces = all_traces(root)
    if target in ("", "latest"):
        return traces[0] if traces else None
    target = target.removeprefix("run-").removesuffix(".jsonl")
    exact = [p for p in traces if p.stem == f"run-{target}"]
    if exact:
        return exact[0]
    partial = [p for p in traces if target in p.stem]
    return partial[0] if len(partial) == 1 else None


def watch_status(root: Path) -> dict[str, Any]:
    """The newest watcher log: is it watching, and its last few events (raw; the page renders them as text)."""
    logs = sorted((root / "traces" / "watch").glob("run-watch-*.jsonl"), key=lambda p: p.stat().st_mtime)
    if not logs:
        return {"state": "none", "events": []}
    events = []
    for line in logs[-1].read_text(errors="replace").splitlines()[-40:]:
        try:
            events.append(json.loads(line))
        except ValueError:
            continue
    started = next((e for e in events if e.get("type") == "watch.started"), None)
    stopped = bool(events) and events[-1].get("type") == "watch.stopped"
    return {"state": "stopped" if stopped else "watching", "log": logs[-1].name,
            "repo": (started or {}).get("payload", {}).get("repo", ""),
            "interval_s": (started or {}).get("payload", {}).get("interval_s"),
            "events": [{"ts": e.get("ts", ""), "type": e.get("type", ""), "payload": e.get("payload", {})}
                       for e in events if e.get("type") != "watch.started"][-6:]}


def summarize(path: Path) -> dict[str, Any]:
    lines = [l for l in path.read_text(errors="replace").splitlines() if l.strip()]
    first = json.loads(lines[0]) if lines else {}
    last = json.loads(lines[-1]) if lines else {}
    finished = last.get("type") == "run.finished"
    return {"id": path.stem.removeprefix("run-"), "events": len(lines), "started": first.get("ts"),
            "outcome": last.get("payload", {}).get("outcome") if finished else "running",
            "where": str(path.parent.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path.parent)}


class Monitor:
    def __init__(self, root: Path = ROOT) -> None:
        self.root = root
        self.proc: subprocess.Popen | None = None
        self.lock = threading.Lock()

    def find(self, run_id: str) -> Path | None:
        return find_trace(self.root, run_id)

    def start(self, target: str) -> tuple[int, dict]:
        from greenlight.scenarios import SCENARIOS

        if target not in SCENARIOS:
            return HTTPStatus.BAD_REQUEST, {"error": f"unknown scenario; choose one of {list(SCENARIOS)}"}
        with self.lock:
            if self.proc is not None and self.proc.poll() is None:
                return HTTPStatus.CONFLICT, {"error": "a run started from the dashboard is still going"}
            logf = (self.root / ".greenlight" / f"dashboard-{time.strftime('%H%M%S')}.log")
            logf.parent.mkdir(parents=True, exist_ok=True)
            self.proc = subprocess.Popen([sys.executable, "-m", "greenlight.cli", "run", target], cwd=self.root,
                                         stdout=logf.open("w"), stderr=subprocess.STDOUT)
        return HTTPStatus.OK, {"started": target, "pid": self.proc.pid}


class Handler(BaseHTTPRequestHandler):
    server_version = "greenlight-monitor"

    @property
    def mon(self) -> Monitor:
        return self.server.monitor  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:  # keep the terminal quiet
        pass

    def _json(self, status: int, obj: Any) -> None:
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        if url.path == "/":
            body = STATIC.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif url.path == "/api/runs":
            self._json(HTTPStatus.OK, [summarize(p) for p in all_traces(self.mon.root)[:30]])
        elif url.path == "/api/scenarios":
            from greenlight.scenarios import SCENARIOS
            self._json(HTTPStatus.OK, [{"id": s.id, "title": s.title} for s in SCENARIOS.values()])
        elif url.path == "/api/verify":
            path = self.mon.find(q.get("run", "latest"))
            if path is None:
                self._json(HTTPStatus.NOT_FOUND, {"error": "no such run"})
            else:
                ok, count, message = verify_log(path)
                self._json(HTTPStatus.OK, {"ok": ok, "events": count, "message": message})
        elif url.path == "/api/watch":
            self._json(HTTPStatus.OK, watch_status(self.mon.root))
        elif url.path == "/api/stream":
            self._stream(q.get("run", "latest"))
        else:
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        url = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}") if length else {}
        except ValueError:
            body = {}
        if url.path == "/api/kill":
            self._json(HTTPStatus.OK, control.request_kill("dashboard"))
        elif url.path == "/api/start":
            status, obj = self.mon.start(str(body.get("target", "")))
            self._json(status, obj)
        else:
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def _send(self, event: str | None, data: str) -> None:
        msg = (f"event: {event}\n" if event else "") + f"data: {data}\n\n"
        self.wfile.write(msg.encode())
        self.wfile.flush()

    def _stream(self, run: str) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        follow_latest = run in ("", "latest")
        current: Path | None = None
        pos, last_ping = 0, time.monotonic()
        try:
            while True:
                path = self.mon.find("latest") if follow_latest else (current or self.mon.find(run))
                if path is not None and path != current:
                    current, pos = path, 0
                    self._send("run", json.dumps({"id": path.stem.removeprefix("run-")}))
                if current is not None and current.exists():
                    with current.open(encoding="utf-8", errors="replace") as f:
                        f.seek(pos)
                        while True:
                            line = f.readline()
                            if not line.endswith("\n"):
                                break                       # partial line: wait for the writer
                            pos = f.tell()
                            if line.strip():
                                self._send(None, line.strip())
                if time.monotonic() - last_ping > 10:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    last_ping = time.monotonic()
                time.sleep(0.25)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return


def make_server(host: str = "127.0.0.1", port: int = 8787, root: Path = ROOT) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    server.monitor = Monitor(root)  # type: ignore[attr-defined]
    return server
