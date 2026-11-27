"""Append-only, hash-chained JSONL event log: the audit trail and the monitor's feed."""
from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from greenlight.config import ROOT
from greenlight.policy.scrub import scrub

GENESIS = "0" * 64


def _canonical(obj: dict) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _digest(event: dict) -> str:
    body = {k: v for k, v in event.items() if k != "hash"}
    return hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()


class EventLog:
    def __init__(self, run_id: str | None = None, directory: Path | str | None = None) -> None:
        self.run_id = run_id or f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        self.dir = Path(directory) if directory else ROOT / "traces"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / f"run-{self.run_id}.jsonl"
        self._seq = 0
        self._prev = GENESIS
        self._lock = threading.Lock()
        self._subscribers: list[Callable[[dict], None]] = []
        if self.path.exists():  # resume after a crash: continue the chain
            events = read_events(self.path)
            if events:
                self._seq = events[-1]["seq"] + 1
                self._prev = events[-1]["hash"]

    def subscribe(self, fn: Callable[[dict], None]) -> None:
        self._subscribers.append(fn)

    def emit(self, type: str, payload: dict[str, Any] | None = None, stage: str | None = None) -> dict:
        with self._lock:
            event = {
                "seq": self._seq,
                "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                "run_id": self.run_id,
                "stage": stage,
                "type": type,
                "payload": scrub(payload or {}),
                "prev_hash": self._prev,
            }
            event = json.loads(_canonical(event))  # normalise types so the hash is reproducible
            event["hash"] = _digest(event)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(event, ensure_ascii=False) + "\n")
                f.flush()
            self._seq += 1
            self._prev = event["hash"]
        for fn in self._subscribers:
            try:
                fn(event)
            except Exception:  # noqa: BLE001 - a broken subscriber must never break the run
                pass
        return event


def read_events(path: Path | str) -> list[dict]:
    with Path(path).open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def verify_log(path: Path | str) -> tuple[bool, int, str]:
    """Check seq order, the prev_hash links and every hash. Returns (ok, count, message)."""
    prev = GENESIS
    events = read_events(path)
    for i, event in enumerate(events):
        if event.get("seq") != i:
            return False, i, f"seq gap at line {i + 1}"
        if event.get("prev_hash") != prev:
            return False, i, f"broken link at seq {i}"
        if _digest(event) != event.get("hash"):
            return False, i, f"tampered event at seq {i}"
        prev = event["hash"]
    return True, len(events), f"chain intact: {len(events)} events"
