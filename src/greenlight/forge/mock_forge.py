"""Mock forge: a real branch + commit in the work repo, PR and issue bodies written to outbox/."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

from greenlight.config import ROOT
from greenlight.policy.scrub import sanitize_outbound

FOOTER = "\n\n---\n*Opened automatically by Greenlight, an AI agent. A human should review before merging.*\n"


class MockForge:
    def __init__(self, outbox: Path | str | None = None) -> None:
        self.outbox = Path(outbox) if outbox else ROOT / "outbox"
        self.outbox.mkdir(parents=True, exist_ok=True)

    def open_pr(self, repo: Path, run_id: str, title: str, body: str) -> str:
        branch = f"agent/fix-{run_id[-6:]}"
        env = {**os.environ, "GIT_AUTHOR_NAME": "Greenlight[bot]", "GIT_AUTHOR_EMAIL": "greenlight@agent.local",
               "GIT_COMMITTER_NAME": "Greenlight[bot]", "GIT_COMMITTER_EMAIL": "greenlight@agent.local"}
        for args in (["checkout", "-q", "-b", branch], ["add", "-A"],
                     ["commit", "-q", "-m", sanitize_outbound(title, 200)]):
            subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True)
        path = self.outbox / f"pr-{run_id}.md"
        path.write_text(sanitize_outbound(f"# {title}\n\nBranch: `{branch}`\n\n{body}") + FOOTER)
        return str(path)

    def open_issue(self, run_id: str, title: str, body: str) -> str:
        path = self.outbox / f"issue-{run_id}.md"
        path.write_text(sanitize_outbound(f"# {title}\n\n{body}") + FOOTER)
        return str(path)
