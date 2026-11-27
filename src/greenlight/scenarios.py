"""Build a throwaway acme-invoices git repo with real history, then plant a scenario's breaking commit."""
from __future__ import annotations

import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from greenlight.config import ROOT

TEMPLATE = ROOT / "sandbox_repo" / "template"
WORK = ROOT / ".greenlight" / "work"


@dataclass(frozen=True)
class Edit:
    file: str
    old: str
    new: str
    message: str


@dataclass(frozen=True)
class Scenario:
    id: str
    title: str
    expect: str
    breaking: Edit


HARMLESS = [
    Edit("acme_invoices/dates.py", "from datetime import date, timedelta",
         '"""Date helpers for invoices."""\nfrom datetime import date, timedelta', "Document dates module"),
    Edit("README.md", "pagination, invoices.", "pagination, invoices.\n\nAll amounts are INR, rounded half-up.",
         "README: note rounding"),
    Edit("acme_invoices/money.py", "from decimal import ROUND_HALF_UP, Decimal",
         '"""Money helpers, rounded half-up to paise."""\nfrom decimal import ROUND_HALF_UP, Decimal',
         "Document money module"),
]

SCENARIOS: dict[str, Scenario] = {
    "S1": Scenario(
        "S1", "Off-by-one in page_count after a 'simplification'", "verified_pr",
        Edit("acme_invoices/paginate.py", "return (total + per_page - 1) // per_page",
             "return total // per_page", "Simplify page_count arithmetic"),
    ),
}


def _git(repo: Path, *args: str) -> str:
    env = {"GIT_AUTHOR_NAME": "acme-dev", "GIT_AUTHOR_EMAIL": "dev@acme.test",
           "GIT_COMMITTER_NAME": "acme-dev", "GIT_COMMITTER_EMAIL": "dev@acme.test",
           "HOME": str(repo), "PATH": "/usr/bin:/bin"}
    return subprocess.run(["git", *args], cwd=repo, env=env, check=True,
                          capture_output=True, text=True).stdout.strip()


def _apply(repo: Path, edit: Edit) -> None:
    path = repo / edit.file
    text = path.read_text()
    if edit.old not in text:
        raise ValueError(f"scenario edit does not apply to {edit.file}")
    path.write_text(text.replace(edit.old, edit.new, 1))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", edit.message)


def setup_scenario(scenario_id: str | None, dest: Path | None = None) -> Path:
    """Create a repo with history. scenario_id=None gives a clean, all-green baseline."""
    dest = dest or WORK / f"{scenario_id or 'baseline'}-{time.strftime('%H%M%S')}"
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(TEMPLATE, dest)
    _git(dest, "init", "-q", "-b", "main")
    _git(dest, "add", "-A")
    _git(dest, "commit", "-q", "-m", "Initial import")
    for edit in HARMLESS:
        _apply(dest, edit)
    if scenario_id:
        _apply(dest, SCENARIOS[scenario_id].breaking)
    return dest
