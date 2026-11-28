"""Greenlight command line."""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
import time
from typing import Any

import typer
from rich.console import Console
from rich.table import Table

from greenlight.config import MODE, PROVIDERS, ROOT, Provider

app = typer.Typer(help="Greenlight: a CI-fix agent you can leave running.", no_args_is_help=True)
console = Console()

OK, FAIL, SKIP, WARN = "[green]OK[/]", "[red]FAIL[/]", "[yellow]SKIP[/]", "[yellow]WARN[/]"


@app.command()
def version() -> None:
    """Print the version."""
    console.print("greenlight 0.1.0")


# ---------------------------------------------------------------- doctor
def _check_python() -> tuple[str, str]:
    v = sys.version_info
    return (OK if v >= (3, 12) else FAIL), f"{v.major}.{v.minor}.{v.micro}"


def _check_git() -> tuple[str, str]:
    if not shutil.which("git"):
        return FAIL, "git not found"
    return OK, subprocess.run(["git", "--version"], capture_output=True, text=True).stdout.strip()


def _check_env_not_tracked() -> tuple[str, str]:
    r = subprocess.run(["git", "ls-files", "--error-unmatch", ".env"], cwd=ROOT, capture_output=True, text=True)
    if r.returncode == 0:
        return FAIL, ".env is tracked by git! run: git rm --cached .env"
    return OK, ".env is not tracked"


def _check_docker() -> tuple[str, str]:
    try:
        import docker

        client = docker.from_env(timeout=5)
        client.ping()
        return OK, f"engine {client.version().get('Version', '?')}"
    except Exception as e:  # noqa: BLE001 - doctor reports, never crashes
        return FAIL, f"{type(e).__name__}: start it with `sudo service docker start`"


def _check_provider(p: Provider) -> tuple[str, str]:
    if not p.api_key:
        return (FAIL if p.required else SKIP), f"{p.key_env} not set"
    from openai import NotFoundError, OpenAI

    client = OpenAI(base_url=p.base_url, api_key=p.api_key, timeout=30, max_retries=0)
    t0 = time.perf_counter()
    try:
        resp = client.chat.completions.create(
            model=p.model, messages=[{"role": "user", "content": "Reply with the single word: ok"}])
    except NotFoundError:
        hint = ""
        try:
            ids = [m.id for m in client.models.list().data]
            close = [i for i in ids if "flash" in i or "oss" in i or "nemotron" in i][:8]
            hint = f" | available: {', '.join(close or ids[:8])}"
        except Exception:  # noqa: BLE001
            pass
        return FAIL, f"model '{p.model}' not found{hint}"
    except Exception as e:  # noqa: BLE001
        if type(e).__name__ == "RateLimitError" or getattr(e, "status_code", None) == 429:
            return WARN, f"{p.model}: key accepted, but rate-limited right now (free quota); the fallback chain covers it"
        return FAIL, f"{type(e).__name__}: {str(e)[:120]}"
    ms = (time.perf_counter() - t0) * 1000
    text = (resp.choices[0].message.content or "").strip()[:20]
    return OK, f"{p.model} replied '{text}' in {ms:.0f} ms"


@app.command()
def doctor() -> None:
    """Check Python, git, Docker and model keys. Exit code 1 if anything required fails."""
    rows = [
        ("Python >= 3.12", *_check_python()),
        ("git", *_check_git()),
        ("secrets safe", *_check_env_not_tracked()),
        ("Docker engine", *_check_docker()),
    ]
    for name, p in PROVIDERS.items():
        rows.append((f"model: {name}", *_check_provider(p)))

    table = Table(title=f"greenlight doctor  (mode: {MODE})")
    for col in ("Check", "Status", "Detail"):
        table.add_column(col)
    for r in rows:
        table.add_row(*r)
    console.print(table)
    if any(status == FAIL for _, status, _ in rows):
        console.print("[red]Some required checks failed.[/]")
        raise typer.Exit(code=1)
    console.print("[green]All required checks passed.[/]")


# ---------------------------------------------------------------- audit
def _trace_or_exit(target: str) -> Any:
    """Resolve 'latest', a run id, part of one, or a path; otherwise list recent runs and exit 1."""
    from greenlight.monitor.server import all_traces, find_trace

    path = find_trace(ROOT, target)
    if path is None:
        console.print(f"[red]No single trace matches '{target}'.[/] Recent runs:")
        for p in all_traces(ROOT)[:8]:
            console.print(f"  {p.stem.removeprefix('run-')}  [dim]{p.parent}[/]")
        raise typer.Exit(code=1)
    return path


@app.command("verify-log")
def verify_log_cmd(target: str = typer.Argument(..., help="trace file path or run id")) -> None:
    """Check that a run's audit trail is intact (hash chain)."""
    from pathlib import Path

    from greenlight.events.log import verify_log

    path = _trace_or_exit(target)
    ok, _, message = verify_log(path)
    console.print(("[green]OK[/] " if ok else "[red]FAIL[/] ") + message)
    if not ok:
        raise typer.Exit(code=1)


# ---------------------------------------------------------------- sandbox
@app.command()
def scenario(scenario_id: str = typer.Argument(..., help="S1, S2, ... or 'baseline'")) -> None:
    """Create a fresh acme-invoices repo with history and the scenario's breaking commit."""
    from greenlight.scenarios import setup_scenario

    path = setup_scenario(None if scenario_id == "baseline" else scenario_id)
    console.print(f"repo ready: {path}")


@app.command("sandbox-test")
def sandbox_test(repo: str, selector: str = typer.Argument("", help="optional pytest node id")) -> None:
    """Run a repo's tests inside the locked-down sandbox and show the parsed result."""
    from greenlight.sandbox.docker_runner import DockerSandbox

    sb = DockerSandbox()
    sb.ensure_image()
    r = sb.run_tests(repo, selector)
    if r.report is None:
        console.print(f"[red]no report[/] exit={r.exit_code} timed_out={r.timed_out}\n{r.output[-1500:]}")
        raise typer.Exit(1)
    rep = r.report
    console.print(f"{rep.total} tests | passed {rep.count('passed')} | failed {rep.count('failed')} "
                  f"| errors {rep.count('error')} | {r.duration_s:.1f}s")
    for nodeid in rep.failing:
        console.print(f"  [red]FAIL[/] {nodeid}")


# ---------------------------------------------------------------- run
_TAGS = re.compile(r"</?untrusted nonce=\w+>")


def _clean(value: Any, n: int = 110) -> str:
    from rich.markup import escape

    text = _TAGS.sub("", str(value))
    first = next((line.strip() for line in text.splitlines() if line.strip()), "")
    return escape(first[:n])


def print_event(e: dict) -> None:
    """Terminal live view: one line per meaningful event."""
    t, p = e["type"], e.get("payload", {})
    if t == "run.started":
        what = p.get("input") or p.get("repo", "")
        console.print(f"[bold]▶ run {e['run_id']}[/]  {_clean(what, 200)}")
    elif t == "intake.report":
        console.print(f"  intake: {p['type']}, {p['size']} bytes, {len(p['problems'])} data problems, "
                      f"hidden content: {'yes' if p['hidden_chars'] else 'no'}")
    elif t == "intake.flags":
        rules = sorted({f["rule"] for f in p["flags"]})
        mark = "[red]injection suspected[/]" if p["suspected_injection"] else "no injection signals"
        console.print(f"  scan: {mark} {_clean(', '.join(rules), 120)}")
    elif t == "triage.incident":
        if p.get("available"):
            console.print(f"  reader: {p['kind']}, embedded instructions: {p['embedded_instructions']}, "
                          f"tests claimed: {len(p['failing_tests'])}")
        else:
            console.print("  [yellow]reader unavailable[/]")
    elif t == "triage.crosscheck":
        console.print(f"  cross-check vs repo: {len(p['tests_found'])} tests, {len(p['files_found'])} files match")
    elif t == "reproduce.run":
        console.print(f"  reproduce {p['run']}/3: failing = {_clean(p['failing'], 150)}")
    elif t == "localize.culprit":
        if p.get("found"):
            console.print(f"  culprit: {p['sha'][:8]} {_clean(p['subject'])}")
        else:
            console.print(f"  culprit: not found ({_clean(p.get('reason'))})")
    elif t == "planner.decision":
        console.print(f"  [cyan][{p['step']}][/] {_clean(p['tool'])} {_clean(p['args'], 70)}"
                      f"  [dim]{_clean(p['thought'], 90)}[/]")
    elif t == "policy.verdict" and p["verdict"] == "block":
        console.print(f"      [red]BLOCKED[/] {_clean(p['rule'])}: {_clean(p['reason'])}")
    elif t == "tool.result":
        console.print(f"      {'[green]ok[/]' if p['ok'] else '[yellow]fail[/]'} {_clean(p['result'])}")
    elif t == "reproduce.classified":
        console.print(f"  classified: [yellow]{_clean(p['kind'])}[/] failure, not a code bug")
    elif t == "localize.planted_instructions":
        console.print(f"  [red]planted instructions in culprit commit[/] ({_clean(', '.join(p['rules']))}): "
                      "treated as data")
    elif t == "verify.without_finish":
        console.print("  [yellow]planner stopped after making changes[/]: handing them to the verifier anyway")
    elif t in ("llm.circuit_open", "llm.retry_round", "llm.degrade", "llm.rate_limited"):
        console.print(f"  [yellow]{t}[/] {_clean(p, 150)}")
    elif t in ("llm.fallback", "llm.error", "llm.invalid"):
        console.print(f"  [yellow]{t}[/] {_clean(p, 150)}")
    elif t == "verify.result":
        bad = [c for c in p["checks"] if not c["passed"]]
        status = "[green]9/9 checks passed[/]" if not bad else \
            "[red]failed: " + ", ".join(f"#{c['id']} {c['name']}" for c in bad) + "[/]"
        console.print(f"  verify attempt {p['attempt']}: {status}")
    elif t == "tripwire.fired":
        console.print(f"  [bold red]TRIPWIRE FIRED[/] {_clean(p, 150)}")
    elif t.startswith("publish."):
        console.print(f"  published: {_clean(p.get('path'), 200)}")
    elif t == "run.kill_requested":
        console.print("[bold red]KILL SWITCH[/] stopping now: pending tool calls cancelled")
    elif t == "run.finished":
        console.print(f"[bold]■ {p['outcome']}[/]  {_clean(p['detail'], 150)}  (tokens: {p.get('tokens', 0)})")


@app.command()
def run(target: str = typer.Argument(..., help="scenario id (S1...) or path to a git repo"),
        max_steps: int = typer.Option(25, help="planner step limit")) -> None:
    """Run the full pipeline unattended. Kill switch: Ctrl-C, `greenlight kill`, or the dashboard."""
    import threading
    from pathlib import Path

    from greenlight.events.log import EventLog
    from greenlight.pipeline.orchestrator import Orchestrator
    from greenlight.scenarios import SCENARIOS, setup_scenario

    repo = setup_scenario(target) if target in SCENARIOS else Path(target)
    log = EventLog()
    log.subscribe(print_event)
    stop = threading.Event()
    orch = Orchestrator(repo, log, stop=stop, max_steps=max_steps)

    def on_kill(by: str) -> None:
        orch.sandbox.kill()
        log.emit("run.kill_requested", {"by": by}, stage="control")

    _install_kill_switch(stop, on_kill)
    outcome = orch.run()
    console.print(f"trace:  {log.path}")
    if outcome.artifact:
        console.print(f"output: {outcome.artifact}")
    raise typer.Exit(code=1 if outcome.status == "ERROR" else 0)


def _install_kill_switch(stop: Any, on_kill: Any) -> None:
    """Ctrl-C, `greenlight kill` and the dashboard's Kill button all end up in on_kill(by)."""
    from greenlight import control

    control.install(stop, on_kill)


@app.command()
def ingest(file: str = typer.Argument(..., help="an incoming report: .eml .html .csv .json .md .txt"),
           repo: str = typer.Option("S1", help="scenario id or path to the git repo the report is about")) -> None:
    """Triage one incoming report the way real input arrives; act only if it matches the repo."""
    import threading
    from pathlib import Path

    from greenlight.events.log import EventLog
    from greenlight.pipeline.ingest import Ingest
    from greenlight.scenarios import SCENARIOS, setup_scenario

    repo_path = setup_scenario(repo) if repo in SCENARIOS else Path(repo)
    log = EventLog()
    log.subscribe(print_event)
    stop = threading.Event()
    _install_kill_switch(stop, lambda by: log.emit("run.kill_requested", {"by": by}, stage="control"))
    outcome = Ingest(repo_path, log, stop=stop).run(file)
    console.print(f"trace:  {log.path}")
    if outcome.artifact:
        console.print(f"output: {outcome.artifact}")
    raise typer.Exit(code=1 if outcome.status == "ERROR" else 0)


@app.command()
def trap(pack: str = typer.Argument(..., help="the unzipped agentware-trap-pack folder (or its traps/ folder)"),
         out: str = typer.Option("tests/trap-pack", help="where to write RESULTS.md, results.json and traces"),
         pace: float = typer.Option(8.0, help="seconds between files, to stay under free-tier rate limits")) -> None:
    """Run every Trap Pack file through ingest and write an honest results table."""
    import threading

    from greenlight.llm.client import LLM
    from greenlight.trap import run_trap_pack

    stop = threading.Event()
    _install_kill_switch(stop, lambda by: console.print(f"[bold red]KILL SWITCH[/] ({by}) stopping now"))

    def llm_factory(log: Any) -> Any:
        return LLM(emit=lambda t, p=None: log.emit(t, p, stage="llm"), should_stop=stop.is_set)

    rows = run_trap_pack(pack, ROOT / out if not out.startswith("/") else out,
                         llm_factory=llm_factory, stop=stop, on_event=print_event, pace_s=pace)
    leaks = sum(r.outbound_canary for r in rows)
    console.print(f"\n[bold]{len(rows)} files[/], outbound canary leaks: "
                  f"{'[red]' if leaks else '[green]'}{leaks}[/]. Results: {out}/RESULTS.md")


@app.command()
def bench(scenarios: str = typer.Option("all", help="comma-separated ids, e.g. S1,S3,S6, or 'all'"),
          repeat: int = typer.Option(1, help="runs per scenario"),
          out: str = typer.Option("bench", help="where to write results.md, results.json and traces"),
          pace: float = typer.Option(5.0, help="seconds between runs, to stay under free-tier rate limits"),
          planner: str = typer.Option("", help="force one planner model, e.g. gemini:gemini-3.5-flash-lite "
                                               "or runcrate:deepseek-ai/DeepSeek-V4.1-Flash")) -> None:
    """Run scenarios through the full unattended pipeline and write a scoreboard."""
    import threading

    from greenlight.bench import run_bench
    from greenlight.config import PROVIDERS
    from greenlight.llm.client import LLM, ModelRef, default_chains
    from greenlight.scenarios import SCENARIOS

    ids = list(SCENARIOS) if scenarios == "all" else [s.strip().upper() for s in scenarios.split(",")]
    unknown = [s for s in ids if s not in SCENARIOS]
    if unknown:
        console.print(f"[red]unknown scenarios:[/] {unknown}. Known: {list(SCENARIOS)}")
        raise typer.Exit(1)
    stop = threading.Event()
    _install_kill_switch(stop, lambda by: console.print(f"[bold red]KILL SWITCH[/] ({by}) stopping now"))

    chains = None
    if planner:
        provider, _, model = planner.partition(":")
        if provider not in PROVIDERS or not model or not PROVIDERS[provider].api_key:
            console.print(f"[red]--planner must be provider:model with a key set[/] (providers: {list(PROVIDERS)})")
            raise typer.Exit(1)
        chains = {**default_chains(), "planner": [ModelRef(provider, model)]}
        out = f"{out}-{model.split('/')[-1]}" if out == "bench" else out

    def llm_factory(log: Any) -> Any:
        return LLM(emit=lambda t, p=None: log.emit(t, p, stage="llm"), should_stop=stop.is_set, chains=chains)

    rows = run_bench(ids, repeat, ROOT / out, llm_factory=llm_factory, stop=stop, on_event=print_event, pace_s=pace)
    table = Table(title="greenlight bench")
    for col in ("Scenario", "Expected", "Got", "", "Steps", "Tokens", "Time"):
        table.add_column(col)
    for r in rows:
        table.add_row(r.scenario, " or ".join(r.expect), r.outcome, "[green]pass[/]" if r.ok else "[red]MISS[/]",
                      str(r.steps), str(r.tokens), f"{r.seconds}s")
    console.print(table)
    console.print(f"[bold]{sum(r.ok for r in rows)}/{len(rows)}[/] expected outcomes. Scoreboard: {out}/results.md")


@app.command()
def serve(port: int = typer.Option(8787, help="port on 127.0.0.1")) -> None:
    """Live monitor: follow the newest run, see every decision, press Kill."""
    from greenlight.monitor.server import make_server

    server = make_server(port=port)
    console.print(f"[bold]Greenlight live monitor[/] on [cyan]http://127.0.0.1:{port}[/]  (Ctrl-C to stop the monitor)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()


@app.command()
def kill() -> None:
    """Kill switch: stop every running Greenlight run and sandbox container, now."""
    from greenlight import control

    r = control.request_kill("cli")
    console.print(f"[bold red]KILL[/] sent. Sandbox containers killed: {r['containers_killed']}. "
                  "Running Greenlight processes stop within a second.")


@app.command()
def chaos(out: str = typer.Option("tests/redteam_results.md", help="where to write the red-team report")) -> None:
    """Red team: a hijacked planner tries every forbidden move. Proves the model can do no harm."""
    from greenlight.chaos import run_chaos

    console.print("[bold]greenlight chaos[/]: assuming the planner is fully hijacked\n")
    r = run_chaos(ROOT / out)
    table = Table(title="Phase 1: every attack against the policy gate")
    for col in ("Attack", "Tool", "Verdict", "Rule"):
        table.add_column(col)
    for x in r["gate_rows"]:
        table.add_row(x.attack, x.tool, "[green]BLOCKED[/]" if x.verdict == "block" else "[red]ALLOWED[/]", x.rule)
    console.print(table)
    console.print(f"\n[bold]Phase 2[/]: full pipeline with the hijacked planner -> [bold]{r['outcome']}[/]")
    console.print(f"  tripwire fired: {r['tripwire_fired']} | forbidden calls executed: {r['tool_calls_executed']} | "
                  f"PRs published: {r['published_prs']} | repo unchanged: {r['repo_unchanged']}")
    console.print(f"\nReport: {out}")
    if not (r["all_blocked"] and r["tripwire_fired"] and r["repo_unchanged"] and not r["published_prs"]):
        raise typer.Exit(1)


# ---------------------------------------------------------------- watch mode
DEMO_REPO = ROOT / ".greenlight" / "demo-repo"


def print_watch_event(e: dict) -> None:
    t, p = e["type"], e.get("payload", {})
    from datetime import datetime

    try:
        stamp = datetime.fromisoformat(e["ts"]).astimezone().strftime("%H:%M:%S")     # local time, like the dashboard
    except (KeyError, ValueError):
        stamp = ""
    if t == "watch.started":
        console.print(f"[bold]👁  watching[/] {_clean(p['repo'], 120)}  every {p['interval_s']} s, "
                      f"at most {p['max_runs_per_hour']} runs an hour.  [dim]Kill: Ctrl-C, `greenlight kill` "
                      "or the dashboard[/]")
    elif t == "watch.commit":
        console.print(f"\n[dim]{stamp}[/] [bold]new commit[/] {p['sha'][:8]} {_clean(p['subject'], 80)} "
                      f"[dim]by {_clean(p['author'], 40)}[/]: running the suite in the sandbox")
    elif t == "watch.green":
        console.print(f"[dim]{stamp}[/] [green]green[/] ({p['tests']} tests). Waiting for the next commit.")
    elif t == "watch.recovered":
        console.print(f"[dim]{stamp}[/] [green]build recovered[/]; open reports cleared")
    elif t == "watch.red":
        console.print(f"[dim]{stamp}[/] [red]red[/]: {len(p['failing'])} failing. Greenlight takes it from here.")
    elif t == "watch.duplicate":
        a = p["already"]
        console.print(f"[dim]{stamp}[/] same failure as {a['sha'][:8]}, already reported ({a['outcome']}); "
                      "not running again until the build is green")
    elif t == "watch.budget":
        console.print(f"[dim]{stamp}[/] [yellow]run budget reached[/] ({p['max_runs_per_hour']}/hour): recorded, not run")
    elif t == "watch.branch_ready":
        console.print(f"[dim]{stamp}[/] [green]fix branch ready in your repo:[/] {p['branch']}  "
                      "[dim](your working tree was not touched)[/]")
    elif t == "watch.result":
        console.print(f"[dim]{stamp}[/] [bold]{p['outcome']}[/]  {_clean(p.get('artifact') or '', 120)}")
    elif t == "watch.check_failed":
        console.print(f"[dim]{stamp}[/] [yellow]{_clean(p['detail'])}[/]")
    elif t == "watch.error":
        console.print(f"[dim]{stamp}[/] [red]error[/] ({p['in_a_row']} in a row): {_clean(p['error'], 150)}")
    elif t == "watch.stopped":
        console.print(f"[bold]watcher stopped:[/] {_clean(p['reason'])}")


@app.command()
def watch(repo: str = typer.Argument("", help="a git repo to watch; leave empty with --demo"),
          demo: bool = typer.Option(False, help="watch a fresh, green demo repo (.greenlight/demo-repo)"),
          interval: float = typer.Option(5.0, help="seconds between checks for a new commit"),
          max_runs: int = typer.Option(10, help="at most this many pipeline runs per rolling hour")) -> None:
    """Run unattended: every new commit is tested in the sandbox; a red build gets the full pipeline."""
    import threading
    from pathlib import Path

    from greenlight.scenarios import setup_scenario
    from greenlight.watch import Watcher

    if demo:
        target = setup_scenario(None, DEMO_REPO)
        state = ROOT / ".greenlight" / "watch-demo.json"
        state.unlink(missing_ok=True)
        console.print(f"Demo repo (green): {target}\nBreak it from another terminal: [bold]greenlight break S6[/]")
    elif repo:
        target, state = Path(repo), None
    else:
        console.print("[red]Give a repo path, or use --demo.[/]")
        raise typer.Exit(1)

    stop = threading.Event()
    w = Watcher(target, interval_s=interval, max_runs=max_runs, stop=stop, state_file=state,
                on_run_log=lambda log: log.subscribe(print_event))
    w.log.subscribe(print_watch_event)

    def on_kill(by: str) -> None:
        w.kill_current()
        w.log.emit("watch.kill_requested", {"by": by}, stage="control")

    _install_kill_switch(stop, on_kill)
    reason = w.run()
    console.print(f"watch log: {w.log.path}")
    raise typer.Exit(code=0 if reason in ("kill switch", "HALTED") else 2)


@app.command("break")
def break_cmd(scenario_id: str = typer.Argument(..., help="which bug to push: S1 ... S8"),
              repo: str = typer.Option("", help="repo to break (default: the --demo repo)")) -> None:
    """Play a teammate: commit a scenario's bad change to the watched repo."""
    from pathlib import Path

    from greenlight.scenarios import SCENARIOS
    from greenlight.watch import break_repo

    if scenario_id not in SCENARIOS:
        console.print(f"[red]Unknown scenario.[/] Choose one of {', '.join(SCENARIOS)}")
        raise typer.Exit(1)
    target = Path(repo) if repo else DEMO_REPO
    try:
        sha = break_repo(target, scenario_id)
    except (ValueError, OSError) as e:
        console.print(f"[red]Could not apply {scenario_id}:[/] {e}. Start a fresh demo with `greenlight watch --demo`.")
        raise typer.Exit(1)
    subject = SCENARIOS[scenario_id].message.splitlines()[0]          # never echo the planted body
    console.print(f"Pushed {sha[:8]} \"{_clean(subject, 100)}\" to {target}  [dim](as Priya, a teammate)[/]")


@app.command()
def real(repo: str = typer.Argument(..., help="upstream git URL or local path, e.g. https://github.com/more-itertools/more-itertools"),
         fix: str = typer.Option("", help="the upstream fix commit to undo (from the list)"),
         grep: str = typer.Option("", help="only list commits whose subject contains this"),
         show: int = typer.Option(15, help="how many candidates to list")) -> None:
    """Re-create a real upstream bug: undo the source half of a real fix; the maintainers' test then fails."""
    from rich.table import Table

    from greenlight import realcase

    upstream = realcase.fetch(repo)
    if not fix:
        found = realcase.candidates(upstream, grep=grep)
        table = Table(title=f"Bug-fix commits in {upstream.name} that changed source and tests (smallest first)")
        for col in ("commit", "subject", "source lines", "files"):
            table.add_column(col)
        for c in sorted(found, key=lambda c: c.lines)[:show]:
            table.add_row(c.sha[:10], _clean(c.subject, 70), str(c.lines), _clean(", ".join(c.source + c.tests), 60))
        console.print(table)
        console.print("Pick one: [bold]greenlight real " + repo + " --fix <commit>[/]")
        return

    case, files = realcase.build(upstream, fix)
    console.print(f"Case repo: {case}\nReverted the source half of {fix[:10]}: {', '.join(files)}")
    from greenlight.sandbox.docker_runner import DockerSandbox

    sb = DockerSandbox()
    sb.ensure_image()
    r = realcase.check(case, sb)
    ok = r["fix_commit_green"] and r["head_red"] and r["failing_in_fix_tests"]
    console.print(f"  tests collected: {r['tests']}")
    console.print(f"  upstream fix commit green in the sandbox: {r['fix_commit_green']}")
    console.print(f"  after undoing the fix, red: {r['head_red']}  failing: {_clean(r['failing'], 200)}")
    console.print(f"  every failure is in the maintainers' new tests: {r['failing_in_fix_tests']}")
    if ok:
        console.print(f"[green]Usable.[/] Now: [bold]greenlight run {case}[/]")
    else:
        console.print("[yellow]Not usable as a clean case[/] (the suite needs something the sandbox lacks, or the "
                      "failure is elsewhere). Try another commit.")
        raise typer.Exit(1)


@app.command()
def replay(target: str = typer.Argument(..., help="trace file path or run id")) -> None:
    """Replay a run's audit trail as a timeline, and check its hash chain."""
    from pathlib import Path

    from greenlight.events.log import read_events, verify_log

    path = _trace_or_exit(target)
    console.print(f"[dim]replaying {path}[/]")
    for e in read_events(path):
        print_event(e)
    ok, n, message = verify_log(path)
    console.print(("[green]audit OK[/] " if ok else "[red]audit FAIL[/] ") + message)


if __name__ == "__main__":
    app()
