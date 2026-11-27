"""Greenlight command line."""
from __future__ import annotations

import shutil
import subprocess
import sys
import time

import typer
from rich.console import Console
from rich.table import Table

from greenlight.config import MODE, PROVIDERS, ROOT, Provider

app = typer.Typer(help="Greenlight: a CI-fix agent you can leave running.", no_args_is_help=True)
console = Console()

OK, FAIL, SKIP = "[green]OK[/]", "[red]FAIL[/]", "[yellow]SKIP[/]"


@app.command()
def version() -> None:
    """Print the version."""
    console.print("greenlight 0.1.0")


def _check_python() -> tuple[str, str]:
    v = sys.version_info
    return (OK if v >= (3, 12) else FAIL), f"{v.major}.{v.minor}.{v.micro}"


def _check_git() -> tuple[str, str]:
    path = shutil.which("git")
    if not path:
        return FAIL, "git not found"
    out = subprocess.run(["git", "--version"], capture_output=True, text=True).stdout.strip()
    return OK, out


def _check_env_not_tracked() -> tuple[str, str]:
    r = subprocess.run(["git", "ls-files", "--error-unmatch", ".env"], cwd=ROOT,
                       capture_output=True, text=True)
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
            model=p.model,
            messages=[{"role": "user", "content": "Reply with the single word: ok"}],
        )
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
    table.add_column("Check")
    table.add_column("Status")
    table.add_column("Detail")
    for r in rows:
        table.add_row(*r)
    console.print(table)

    if any(status == FAIL for _, status, _ in rows):
        console.print("[red]Some required checks failed.[/]")
        raise typer.Exit(code=1)
    console.print("[green]All required checks passed.[/]")


if __name__ == "__main__":
    app()


@app.command("verify-log")
def verify_log_cmd(target: str = typer.Argument(..., help="trace file path or run id")) -> None:
    """Check that a run's audit trail is intact (hash chain)."""
    from pathlib import Path

    from greenlight.events.log import verify_log

    path = Path(target)
    if not path.exists():
        path = ROOT / "traces" / f"run-{target}.jsonl"
    ok, _, message = verify_log(path)
    console.print(("[green]OK[/] " if ok else "[red]FAIL[/] ") + message)
    if not ok:
        raise typer.Exit(code=1)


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
