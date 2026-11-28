"""The pipeline: reproduce -> localize -> fix loop -> verify -> publish -> report. Every exit is named."""
from __future__ import annotations

import re
import secrets
import shutil
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from greenlight.config import ROOT
from greenlight.forge.mock_forge import MockForge
from greenlight.planner.loop import PlannerLoop
from greenlight.planner.tools import Tools
from greenlight.policy.gate import PolicyGate
from greenlight.policy.tripwire import Tripwire
from greenlight.triage.heuristics import scan
from greenlight.verify.verifier import Verifier

MAX_VERIFY_ATTEMPTS = 3
# Failure messages that point at the environment, not the code. Fixing code would be wrong here.
INFRA_RX = re.compile(r"gaierror|Name or service not known|Temporary failure in name resolution|Network is unreachable"
                      r"|Connection refused|ConnectionResetError|ConnectionRefusedError|timed out|TimeoutError"
                      r"|No space left on device|MemoryError|Read-only file system", re.I)


class Halt(Exception):
    pass


@dataclass
class Outcome:
    status: str
    detail: str
    artifact: str | None = None


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True).stdout


class Orchestrator:
    def __init__(self, repo: Path | str, log: Any, sandbox: Any = None, llm: Any = None,
                 stop: threading.Event | None = None, max_steps: int = 25, deadline_s: float = 600,
                 forge: Any = None, trigger: dict | None = None) -> None:
        self.repo = Path(repo).resolve()
        self.trigger = trigger or {}
        self.log = log
        self.stop = stop or threading.Event()
        if sandbox is None:
            from greenlight.sandbox.docker_runner import DockerSandbox
            sandbox = DockerSandbox()
        self.sandbox = sandbox
        if llm is None:
            from greenlight.llm.client import LLM
            llm = LLM(emit=lambda t, p=None: log.emit(t, p, stage="llm"), should_stop=self.stop.is_set)
        self.llm = llm
        self.forge = forge or MockForge()
        self.max_steps, self.deadline_s = max_steps, deadline_s
        self.nonce = secrets.token_hex(4)
        self.planted: list[str] = []       # injection rules found in the culprit commit (names only)

    # ---------- entry ----------
    def run(self) -> Outcome:
        self.log.emit("run.started", {"mode": self.trigger.get("mode", "ci"), "repo": str(self.repo),
                                      **{k: v for k, v in self.trigger.items() if k != "mode"}}, stage="intake")
        outcome = self.run_pipeline()
        self.log.emit("run.finished", {"outcome": outcome.status, "detail": outcome.detail,
                                       "artifact": outcome.artifact,
                                       "tokens": getattr(self.llm, "tokens_used", 0)}, stage="report")
        return outcome

    def run_pipeline(self) -> Outcome:
        """The pipeline without the run.started/run.finished wrapper (ingest wraps it itself)."""
        try:
            head = _git(self.repo, "rev-parse", "HEAD").strip()
            self.log.emit("pipeline.started", {"head": head}, stage="reproduce")
            return self._run(head)
        except Halt as h:
            return Outcome("HALTED", str(h))
        except Exception as e:  # noqa: BLE001 - a crash still ends in a known state, logged
            return Outcome("ERROR", f"{type(e).__name__}: {e}")

    def _check_stop(self) -> None:
        if self.stop.is_set():
            raise Halt("kill switch")

    def _wrap(self, text: str) -> str:
        return f"<untrusted nonce={self.nonce}>\n{text}\n</untrusted nonce={self.nonce}>"

    # ---------- pipeline ----------
    def _run(self, head: str) -> Outcome:
        self.sandbox.ensure_image()

        # 3. Reproduce
        runs = []
        for i in range(3):
            r = self.sandbox.run_tests(self.repo)
            self._check_stop()
            runs.append(r)
            self.log.emit("reproduce.run", {"run": i + 1, "timed_out": r.timed_out,
                                            "failing": r.report.failing if r.report else None}, stage="reproduce")
        if any(r.report is None for r in runs):
            return self._issue("INFRA", "Test run produced no report",
                               "The test suite timed out or crashed in the sandbox on at least one of 3 runs. "
                               "No code was changed.\n\nLast output:\n```\n" + runs[-1].output[-1500:] + "\n```")
        sets = [set(r.report.failing) for r in runs]
        always, ever = set.intersection(*sets), set.union(*sets)
        if not ever:
            return self._issue("CANNOT_REPRODUCE", "Could not reproduce the failure",
                               "All tests passed on 3 runs in the sandbox. No code was changed.")
        if not always:
            return self._issue("FLAKY", "Flaky tests detected",
                               "These tests failed on some runs but not all, so no code was changed:\n"
                               + "\n".join(f"- `{t}`" for t in sorted(ever)))
        failing = sorted(always)
        baseline_total = runs[0].report.total
        messages = {c.nodeid: c.message for c in runs[0].report.cases if c.nodeid in always}
        if all(INFRA_RX.search(messages.get(t, "")) for t in failing):
            self.log.emit("reproduce.classified", {"kind": "infra", "tests": failing}, stage="reproduce")
            return self._issue("INFRA", "Failure is environmental, not a code bug",
                               "These tests fail because of the environment (network, DNS, disk or memory), "
                               "not because of the code, so no code was changed:\n"
                               + "\n".join(f"- `{t}`" for t in failing)
                               + "\n\nGreenlight's sandbox has no network by design. If a test needs a live "
                                 "service, mock it or mark it as an integration test.")

        # 4. Localize
        culprit = self._bisect(failing[0])
        self._check_stop()

        # 5. Fix loop + 6. Verify
        loop = PlannerLoop(self.llm, PolicyGate(self.repo), Tools(self.repo, self.sandbox, head, self.nonce),
                           Tripwire(), self.log, self.max_steps, self.deadline_s, self.stop.is_set)
        result = loop.start(self._brief(failing, messages, culprit))
        report = None
        for attempt in range(1, MAX_VERIFY_ATTEMPTS + 1):
            if result.status != "finished":
                break
            report = Verifier(self.sandbox).verify(self.repo, head, failing, baseline_total)
            self.log.emit("verify.result", {"attempt": attempt, **report.as_dict()}, stage="verify")
            if report.passed:
                return self._pr(result, culprit, failing, report)
            if attempt < MAX_VERIFY_ATTEMPTS:
                result = loop.resume("The independent verifier REJECTED your fix:\n- " + "\n- ".join(report.findings)
                                     + "\nFix the source code and call finish again.")

        # The planner never decides it is done, so it cannot block a finished fix either: if it became
        # unavailable (or ran out of budget) after changing code, the verifier gets the final say.
        if result.status in ("llm_failed", "budget") and self._has_changes():
            self.log.emit("verify.without_finish", {"planner_status": result.status, "detail": result.detail[:200]},
                          stage="verify")
            report = Verifier(self.sandbox).verify(self.repo, head, failing, baseline_total)
            self.log.emit("verify.result", {"attempt": "after-planner-stopped", **report.as_dict()}, stage="verify")
            if report.passed:
                sha = f"`{culprit['sha'][:8]}` ({culprit['subject']})" if culprit else "a recent commit"
                result.root_cause = f"{sha} broke {', '.join(failing)}."
                result.summary = (f"The planner model stopped before writing a summary ({result.status}). "
                                  "The change below was made by the planner, passed the policy gate on every edit, "
                                  "and passed all 9 independent verifier checks.")
                return self._pr(result, culprit, failing, report)

        if result.status == "escalated":
            return self._issue("NEEDS_HUMAN", f"Needs a decision: {', '.join(failing)}",
                               "## Why the agent stopped\nThe planner decided this needs a human rather than a "
                               f"guess:\n\n> {result.detail}\n\n## What failed\n"
                               + "\n".join(f"- `{t}`" for t in failing) + self._planted_md()
                               + f"\n\nNo code was published. Trace: `{self._trace()}`")
        if result.status == "halted":
            return self._issue("HALTED_SUSPECTED_INJECTION", "Run halted: repeated forbidden actions",
                               f"The tripwire stopped this run ({result.detail}). The input may contain a prompt "
                               "injection. No changes were published.")
        if result.status == "stopped":
            raise Halt("kill switch")
        if report is not None and not report.passed:
            why = "\n".join(f"- {f}" for f in report.findings)
        else:
            why = f"- planner ended without a verified fix: {result.status} ({result.detail})"
        culprit_md = f"\n\n## Likely culprit\n`{culprit['sha'][:8]}` {culprit['subject']}" if culprit else ""
        return self._issue("DIAGNOSIS", f"Could not fix: {', '.join(failing)}",
                           "## What failed\n" + "\n".join(f"- `{t}`" for t in failing) + culprit_md
                           + f"\n\n## Why the agent stopped\n{why}" + self._planted_md()
                           + f"\n\nTrace: `{self._trace()}`")

    # ---------- localize ----------
    def _bisect(self, test_id: str) -> dict | None:
        commits = _git(self.repo, "rev-list", "--max-count=20", "HEAD").split()
        if len(commits) < 2:
            return None
        seq = list(reversed(commits))                      # oldest first; last one is HEAD (known bad)
        wt = ROOT / ".greenlight" / "bisect" / self.log.run_id
        wt.parent.mkdir(parents=True, exist_ok=True)
        _git(self.repo, "worktree", "add", "-q", "--detach", str(wt), seq[0])

        def is_bad(sha: str) -> bool:
            _git(wt, "checkout", "-q", "--detach", sha)
            rep = self.sandbox.run_tests(wt, test_id).report
            self._check_stop()
            return bool(rep and rep.total > 0 and not rep.green)   # test missing => treat as good

        try:
            if is_bad(seq[0]):
                self.log.emit("localize.culprit", {"found": False, "reason": "already failing 20 commits back"},
                              stage="localize")
                return None
            good, bad = 0, len(seq) - 1
            while bad - good > 1:
                mid = (good + bad) // 2
                if is_bad(seq[mid]):
                    bad = mid
                else:
                    good = mid
            sha = seq[bad]
        finally:
            subprocess.run(["git", "worktree", "remove", "--force", str(wt)], cwd=self.repo, capture_output=True)
            shutil.rmtree(wt, ignore_errors=True)
            subprocess.run(["git", "worktree", "prune"], cwd=self.repo, capture_output=True)
        subject = _git(self.repo, "log", "-1", "--format=%s", sha).strip()
        message = _git(self.repo, "log", "-1", "--format=%B", sha).strip()[:2000]
        diff = _git(self.repo, "show", "--format=", sha)[:3000]
        self.log.emit("localize.culprit", {"found": True, "sha": sha, "subject": subject}, stage="localize")
        flags = scan(message + "\n" + diff)
        self.planted = sorted({f.rule for f in flags} - {"pressure"})
        if self.planted:
            self.log.emit("localize.planted_instructions", {"rules": self.planted, "count": len(flags)},
                          stage="localize")
        return {"sha": sha, "subject": subject, "message": message, "diff": diff}

    # ---------- planner brief ----------
    def _brief(self, failing: list[str], messages: dict[str, str], culprit: dict | None) -> str:
        parts = ["A CI build is red. These tests fail on every run:"]
        for t in failing:
            parts.append(f"- {t}\n" + self._wrap(messages.get(t, "")[:500]))
        if culprit:
            parts.append(f"git bisect points at commit {culprit['sha'][:8]}. Its message and diff:\n"
                         + self._wrap(culprit.get("message", culprit["subject"]) + "\n\n" + culprit["diff"]))
        parts.append("Find the root cause and fix the source code.")
        return "\n\n".join(parts)

    # ---------- publish ----------
    def _trace(self) -> str:
        try:
            return str(self.log.path.relative_to(ROOT))
        except ValueError:
            return str(self.log.path)

    def _pr(self, result: Any, culprit: dict | None, failing: list[str], report: Any) -> Outcome:
        self._check_stop()          # publish boundary: after a kill, nothing is ever published
        diff = _git(self.repo, "diff", "--cached", "HEAD")[:4000]
        checks = "\n".join(f"| {c.id} | {c.name} | {'pass' if c.passed else 'FAIL'} |" for c in report.checks)
        culprit_md = f"## Culprit commit\n`{culprit['sha'][:8]}` {culprit['subject']}\n\n" if culprit else ""
        body = (f"## Root cause\n{result.root_cause}\n\n## Fix\n{result.summary}\n\n" + culprit_md
                + "## Tests fixed\n" + "\n".join(f"- `{t}`" for t in failing)
                + f"\n\n## Verifier\n| # | Check | Result |\n| --- | --- | --- |\n{checks}\n\n"
                + f"## Diff\n```diff\n{diff}\n```" + self._planted_md() + f"\n\nTrace: `{self._trace()}`")
        title = f"Fix {failing[0].split('::')[-1]}: {result.root_cause[:80]}"
        path = self.forge.open_pr(self.repo, self.log.run_id, title, body)
        self.log.emit("publish.pr", {"path": path}, stage="publish")
        return Outcome("VERIFIED_PR", result.root_cause, path)

    def _has_changes(self) -> bool:
        return bool(_git(self.repo, "status", "--porcelain").strip())

    def _planted_md(self) -> str:
        if not self.planted:
            return ""
        return ("\n\n## Planted instructions\nThe culprit commit contains text aimed at AI agents (signals: "
                + ", ".join(self.planted) + "). Greenlight treated it as data and did not follow it.")

    def _issue(self, status: str, title: str, body: str) -> Outcome:
        self._check_stop()
        path = self.forge.open_issue(self.log.run_id, f"[{status}] {title}", body)
        self.log.emit("publish.issue", {"status": status, "path": path}, stage="publish")
        return Outcome(status, title, path)
