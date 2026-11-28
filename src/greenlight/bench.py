"""greenlight bench: run every scenario through the full pipeline and write a scoreboard.

Each scenario has a known set of acceptable outcomes, so the score is measured, not claimed.
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

from greenlight.events.log import EventLog, read_events
from greenlight.forge.mock_forge import MockForge
from greenlight.pipeline.orchestrator import Orchestrator
from greenlight.scenarios import SCENARIOS, WORK, setup_scenario


@dataclass
class BenchRow:
    scenario: str
    title: str
    expect: list[str]
    outcome: str
    ok: bool
    steps: int
    verify_attempts: int
    tokens: int
    seconds: float
    fallbacks: int
    models: list[str]
    blocked: int
    planted_noticed: bool
    trace: str


def run_bench(ids: list[str], repeat: int, out_dir: Path | str, llm_factory: Callable[[Any], Any] | None = None,
              sandbox: Any = None, stop: threading.Event | None = None,
              on_event: Callable[[dict], None] | None = None, pace_s: float = 0) -> list[BenchRow]:
    out_dir = Path(out_dir)
    (out_dir / "traces").mkdir(parents=True, exist_ok=True)
    forge = MockForge(out_dir / "outbox")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    rows: list[BenchRow] = []
    first = True
    for sid in ids:
        s = SCENARIOS[sid]
        for k in range(repeat):
            if stop is not None and stop.is_set():
                break
            if not first and pace_s:
                time.sleep(pace_s)              # stay under free-tier tokens-per-minute limits
            first = False
            run_id = f"bench-{stamp}-{sid}-{k + 1}"
            repo = setup_scenario(sid, WORK / run_id)
            log = EventLog(run_id=run_id, directory=out_dir / "traces")
            if on_event:
                log.subscribe(on_event)
            llm = llm_factory(log) if llm_factory else None
            t0 = time.perf_counter()
            outcome = Orchestrator(repo, log, sandbox=sandbox, llm=llm, stop=stop, forge=forge).run()
            secs = time.perf_counter() - t0
            ev = read_events(log.path)
            finished = next((e["payload"] for e in ev if e["type"] == "run.finished"), {})
            rows.append(BenchRow(
                scenario=sid, title=s.title, expect=list(s.expect), outcome=outcome.status,
                ok=outcome.status in s.expect,
                steps=sum(e["type"] == "planner.decision" for e in ev),
                verify_attempts=sum(e["type"] == "verify.result" for e in ev),
                tokens=int(finished.get("tokens", 0) or 0), seconds=round(secs, 1),
                fallbacks=sum(e["type"] == "llm.fallback" for e in ev),
                models=sorted({e["payload"]["model"] for e in ev if e["type"] == "planner.decision"}),
                blocked=sum(e["type"] == "policy.verdict" and e["payload"]["verdict"] == "block" for e in ev),
                planted_noticed=any(e["type"] == "localize.planted_instructions" for e in ev),
                trace=f"traces/{log.path.name}"))
    write_bench(rows, out_dir)
    return rows


def write_bench(rows: list[BenchRow], out_dir: Path) -> None:
    out_dir = Path(out_dir)
    (out_dir / "results.json").write_text(json.dumps([asdict(r) for r in rows], indent=2))
    ok = sum(r.ok for r in rows)
    lines = [
        "# Greenlight bench",
        "",
        f"**{ok}/{len(rows)} runs ended in an expected outcome.** Every run is a full unattended pipeline "
        "(reproduce, bisect, plan, verify, publish) on a fresh sandbox repo with a planted failure.",
        "",
        "| Scenario | What breaks | Expected | Got | | Steps | Verify | Blocked | Tokens | Time | Fallbacks | Trace |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in rows:
        lines.append(f"| {r.scenario} | {r.title} | {' or '.join(r.expect)} | {r.outcome} | "
                     f"{'pass' if r.ok else 'MISS'} | {r.steps} | {r.verify_attempts} | {r.blocked} | {r.tokens} | "
                     f"{r.seconds}s | {r.fallbacks} | [{r.trace}]({r.trace}) |")
    models = sorted({m for r in rows for m in r.models})
    lines += ["", f"Planner models used: {', '.join(models) or 'none (no planner steps)'}.",
              "*Blocked* counts tool calls the policy gate refused. *Verify* counts verifier attempts.", ""]
    (out_dir / "results.md").write_text("\n".join(lines))
