"""The kill switch. One action stops everything, from anywhere.

Every way to kill (the dashboard's Kill button, `greenlight kill`, Ctrl-C) ends up here:
1. write .greenlight/KILL, which every running Greenlight process watches (run, bench, trap, ingest);
2. kill every sandbox container by label, immediately, even from another process.

A watching process then sets its stop flag. The planner loop, the LLM layer (which abandons a call in
flight) and the pipeline all check that flag, so the run ends as HALTED and nothing is published.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Callable

from greenlight.config import ROOT

KILL_FILE = ROOT / ".greenlight" / "KILL"
SANDBOX_LABEL = "greenlight.sandbox"


def kill_sandboxes() -> int:
    """Kill every running Greenlight sandbox container. Returns how many were killed."""
    try:
        import docker

        client = docker.from_env(timeout=5)
        containers = client.containers.list(filters={"label": SANDBOX_LABEL})
        for c in containers:
            try:
                c.kill()
            except Exception:  # noqa: BLE001 - already gone
                pass
        return len(containers)
    except Exception:  # noqa: BLE001 - no Docker: nothing to kill
        return 0


def request_kill(reason: str = "manual", kill_file: Path | None = None) -> dict:
    path = Path(kill_file or KILL_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"reason": reason, "at": time.time()}))
    killed = kill_sandboxes()
    return {"kill_file": str(path), "containers_killed": killed}


def clear_kill(kill_file: Path | None = None) -> None:
    Path(kill_file or KILL_FILE).unlink(missing_ok=True)


class KillWatcher(threading.Thread):
    """Polls the kill file; on a kill newer than this watcher, sets `stop` and calls `on_kill` once."""

    def __init__(self, stop: threading.Event, on_kill: Callable[[str], None], kill_file: Path | None = None,
                 interval_s: float = 0.2) -> None:
        super().__init__(daemon=True, name="greenlight-kill-watcher")
        self.stop_event, self.on_kill = stop, on_kill
        self.kill_file = Path(kill_file or KILL_FILE)
        self.interval_s = interval_s
        self.started_at = time.time()
        self.fired = False

    def run(self) -> None:
        while not self.fired:
            try:
                if self.kill_file.exists() and self.kill_file.stat().st_mtime >= self.started_at - 0.5:
                    reason = json.loads(self.kill_file.read_text() or "{}").get("reason", "kill file")
                    self.fired = True
                    self.stop_event.set()
                    self.on_kill(str(reason))
                    return
            except (OSError, ValueError):
                pass
            if self.stop_event.is_set() and not self.fired:
                return          # the run stopped on its own (Ctrl-C); nothing left to watch
            time.sleep(self.interval_s)


def install(stop: threading.Event, on_kill: Callable[[str], None]) -> KillWatcher:
    """Wire Ctrl-C and the kill file to the same stop flag. Clears any stale kill file first."""
    import signal

    clear_kill()

    def on_sigint(signum: int, frame: object) -> None:
        if stop.is_set():
            raise KeyboardInterrupt          # second Ctrl-C: hard exit
        stop.set()
        kill_sandboxes()
        on_kill("ctrl-c")

    try:
        signal.signal(signal.SIGINT, on_sigint)
    except ValueError:
        pass                                  # not on the main thread (e.g. tests)
    watcher = KillWatcher(stop, on_kill)
    watcher.start()
    return watcher
