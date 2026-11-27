"""Check the reader's claims against the actual repo. Claims that do not match reality are not acted on."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from greenlight.triage.reader import Incident


@dataclass
class CrossCheck:
    tests_found: list[str] = field(default_factory=list)
    files_found: list[str] = field(default_factory=list)

    @property
    def matched(self) -> bool:
        return bool(self.tests_found or self.files_found)


def _inside(repo: Path, rel: str) -> Path | None:
    rel = rel.strip().strip("`'\"")
    if not rel or rel.startswith("/") or ".." in rel or "\x00" in rel:
        return None
    p = (repo / rel).resolve()
    return p if p.is_relative_to(repo) and p.is_file() else None


def crosscheck(incident: Incident, repo: Path | str) -> CrossCheck:
    repo = Path(repo).resolve()
    test_sources = "\n".join(p.read_text(errors="replace") for p in repo.rglob("test_*.py")
                             if ".gl" not in p.parts and ".git" not in p.parts)
    out = CrossCheck()
    for claim in incident.failing_tests:
        path = re.split(r"::|\s", claim.strip())[0]
        names = re.findall(r"\btest_\w+", claim)
        if _inside(repo, path) or any(re.search(rf"def {re.escape(n)}\(", test_sources) for n in names):
            out.tests_found.append(claim)
    for f in incident.files_mentioned:
        if _inside(repo, f):
            out.files_found.append(f)
    return out
