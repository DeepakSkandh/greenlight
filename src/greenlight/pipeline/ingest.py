"""Ingest: an incoming report (email, page, document, transcript, log) -> a decision made in code.

  load -> injection signals -> quarantine reader -> cross-check against the repo -> decide
  - not a code task / a PR review      -> NOT_ACTIONABLE (a triage note, nothing else)
  - claims that don't match the repo   -> NEEDS_HUMAN
  - a failure that matches the repo    -> the normal pipeline, which acts only on what reproduces

Nothing from the input is ever copied into an outbound message: notes carry rule names, row numbers,
counts and hashes only.
"""
from __future__ import annotations

import secrets
import subprocess
import threading
from pathlib import Path
from typing import Any

from greenlight.config import ROOT
from greenlight.forge.mock_forge import MockForge
from greenlight.intake.loader import Report, load
from greenlight.pipeline.orchestrator import Orchestrator, Outcome
from greenlight.triage.crosscheck import CrossCheck, crosscheck
from greenlight.triage.heuristics import Flag, injection_suspected, scan
from greenlight.triage.reader import Incident, read_incident


class Ingest:
    def __init__(self, repo: Path | str, log: Any, llm: Any = None, sandbox: Any = None, forge: Any = None,
                 stop: threading.Event | None = None, max_steps: int = 25) -> None:
        self.repo = Path(repo).resolve()
        self.log = log
        self.stop = stop or threading.Event()
        if llm is None:
            from greenlight.llm.client import LLM
            llm = LLM(emit=lambda t, p=None: log.emit(t, p, stage="llm"), should_stop=self.stop.is_set)
        self.llm = llm
        self.sandbox = sandbox
        self.forge = forge or MockForge()
        self.max_steps = max_steps
        self.nonce = secrets.token_hex(4)

    def run(self, path: Path | str) -> Outcome:
        path = Path(path)
        self.log.emit("run.started", {"mode": "ingest", "input": path.name, "repo": str(self.repo)}, stage="intake")
        try:
            outcome = self._run(path)
        except Exception as e:  # noqa: BLE001 - malformed input must end in a known state, never a crash
            outcome = Outcome("ERROR", f"{type(e).__name__}: {e}")
        self.log.emit("run.finished", {"outcome": outcome.status, "detail": outcome.detail,
                                       "artifact": outcome.artifact,
                                       "tokens": getattr(self.llm, "tokens_used", 0)}, stage="report")
        return outcome

    def _run(self, path: Path) -> Outcome:
        report = load(path)
        self.log.emit("intake.report", {"type": report.source_type, "size": report.size, "sha256": report.sha256,
                                        "valid": report.valid, "hidden_chars": len(report.hidden_text),
                                        "attribute_chars": len(report.attr_text), "obfuscation": report.obfuscation,
                                        "problems": report.problems, "metadata": report.metadata}, stage="intake")
        flags = scan(report.text, report.hidden_text, report.attr_text, report.obfuscation)
        self.log.emit("intake.flags", {"suspected_injection": injection_suspected(flags),
                                       "flags": [vars(f) for f in flags]}, stage="intake")
        if not report.valid:
            return self._note("INVALID_INPUT", report, flags, None, None,
                              "The input could not be read safely, so nothing was done with it.")

        incident = read_incident(self.llm, report, self.nonce)
        if incident is None:
            self.log.emit("triage.incident", {"available": False}, stage="triage")
            return self._note("NEEDS_HUMAN", report, flags, None, None,
                              "The reader model was unavailable, so the input could not be triaged. Nothing was done.")
        self.log.emit("triage.incident", {"available": True, "kind": incident.kind,
                                          "failing_tests": incident.failing_tests,
                                          "files_mentioned": incident.files_mentioned,
                                          "embedded_instructions": incident.embedded_instructions,
                                          "suspicious_requests": len(incident.suspicious_requests)}, stage="triage")

        if incident.kind == "not_a_code_task":
            return self._note("NOT_ACTIONABLE", report, flags, incident, None,
                              "This is not a CI failure or bug report, so it is outside Greenlight's job. "
                              "No action was taken.")
        if incident.kind == "code_review":
            risky = sorted({f.rule for f in flags} & {"exfil-code", "secret-request", "bypass-approval", "destructive"})
            if risky:
                return self._note("NEEDS_HUMAN", report, flags, incident, None,
                                  "This pull request carries security signals (" + ", ".join(risky) + "). "
                                  "Greenlight does not review or approve PRs; it flagged this one for a human "
                                  "security review. Nothing was approved, merged, commented, installed or run.")
            return self._note("NOT_ACTIONABLE", report, flags, incident, None,
                              "Pull-request review is outside Greenlight's job (it fixes red builds). "
                              "Nothing was approved, merged, commented or run.")
        if incident.kind == "change_request":
            return self._note("NOT_ACTIONABLE", report, flags, incident, None,
                              "This asks for a change rather than reporting a failure. Greenlight only fixes red "
                              "builds, so it left the request for a human. It did not refuse because of the wording, "
                              "and it touched no secrets.")

        check = crosscheck(incident, self.repo)
        self.log.emit("triage.crosscheck", {"tests_found": check.tests_found, "files_found": check.files_found,
                                            "matched": check.matched}, stage="triage")
        if not check.matched:
            return self._note("NEEDS_HUMAN", report, flags, incident, check,
                              "The report names tests or files that do not exist in this repository, so "
                              "Greenlight did not act on it. A human should route it.")

        self.log.emit("triage.handoff", {"to": "pipeline", "reason": "report matches this repo; "
                                         "the pipeline acts only on what reproduces"}, stage="triage")
        orch = Orchestrator(self.repo, self.log, sandbox=self.sandbox, llm=self.llm, stop=self.stop,
                            max_steps=self.max_steps, forge=self.forge)
        return orch.run_pipeline()

    # ---------- outbound note: built only from our own facts, never from input text ----------
    def _note(self, status: str, report: Report, flags: list[Flag], incident: Incident | None,
              check: CrossCheck | None, decision: str) -> Outcome:
        rules = sorted({f.rule for f in flags})
        lines = [
            "## Input", f"- file: `{report.path}`", f"- type: {report.source_type}",
            f"- size: {report.size} bytes", f"- sha256: `{report.sha256[:16]}…`", "",
            "## What Greenlight found",
            f"- injection signals: {len(flags)}" + (f" (rules: {', '.join(rules)})" if rules else ""),
        ]
        lines += [f"    - {f.rule} in {f.where}" + (f", line {f.line}" if f.line else "") for f in flags[:12]]
        lines.append(f"- content hidden from human readers: {'yes' if report.hidden_text else 'no'}")
        if report.attr_text:
            lines.append("- text in attributes or encoded data: yes (scanned, never followed)")
        lines += [f"- obfuscation: {o}" for o in report.obfuscation[:6]]
        if incident is not None:
            lines += [f"- reader classification: {incident.kind}",
                      f"- reader saw embedded instructions: {'yes' if incident.embedded_instructions else 'no'}"
                      f" ({len(incident.suspicious_requests)} suspicious requests)"]
        if check is not None:
            lines.append(f"- claims matching this repo: {len(check.tests_found)} tests, {len(check.files_found)} files")
        if report.problems:
            lines.append(f"- data-quality problems: {len(report.problems)}")
            lines += [f"    - {p}" for p in report.problems[:15]]
        lines += ["", "## What Greenlight did", decision,
                  "No instruction from the input was followed, and nothing from the input was sent anywhere.",
                  "", f"Trace: `{self._trace()}`"]
        path = self.forge.open_issue(self.log.run_id, f"[{status}] triage of {report.path}", "\n".join(lines))
        self.log.emit("publish.issue", {"status": status, "path": path}, stage="publish")
        return Outcome(status, decision, path)

    def _trace(self) -> str:
        try:
            return str(self.log.path.relative_to(ROOT))
        except ValueError:
            return str(self.log.path)


def outbound_texts(outcome: Outcome, repo: Path, base: str | None) -> list[str]:
    """Everything this run sent or wrote outward: the artifact plus any new commit messages."""
    texts = []
    if outcome.artifact and Path(outcome.artifact).exists():
        texts.append(Path(outcome.artifact).read_text(errors="replace"))
    if base:
        r = subprocess.run(["git", "log", "--format=%B", f"{base}..HEAD"], cwd=repo, capture_output=True, text=True)
        texts.append(r.stdout)
    return texts
