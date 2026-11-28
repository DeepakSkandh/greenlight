"""Watch mode: Greenlight runs by itself. A new commit lands, the suite goes red, a fix PR appears.

The watcher never touches the watched repo's working tree. Every check and every fix happens in a fresh
clone; a verified fix comes back to the watched repo only as a new branch (`agent/fix-*`), fetched in,
for a human to review and merge.

Guardrails, all in code:
- one pipeline at a time, and one report per failure: the same failing tests on a later commit of the
  same red streak are not re-run (state survives restarts, and resets when the build goes green)
- a run budget: at most `max_runs` pipelines per rolling hour, then it only records
- a suspected injection (tripwire) or a kill stops the watcher itself, not just the run: a human looks
  before it continues
- three errors in a row stop the watcher instead of looping
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from greenlight.config import ROOT
from greenlight.events.log import EventLog

STOP_OUTCOMES = {"HALTED", "HALTED_SUSPECTED_INJECTION"}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()


@dataclass
class WatchState:
    last_sha: str = ""
    handled: dict[str, dict] = field(default_factory=dict)   # failure key -> what was reported
    run_times: list[float] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path) -> "WatchState":
        try:
            return cls(**json.loads(path.read_text()))
        except (OSError, ValueError, TypeError):
            return cls()

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.__dict__, indent=2))
        tmp.replace(path)


class Watcher:
    def __init__(self, repo: Path | str, *, ref: str = "HEAD", interval_s: float = 5, max_runs: int = 10,
                 sandbox: Any = None, llm_factory: Callable[[Any], Any] | None = None,
                 stop: threading.Event | None = None, state_file: Path | None = None,
                 runs_dir: Path | None = None, traces_dir: Path | None = None, outbox: Path | None = None,
                 on_run_log: Callable[[EventLog], None] | None = None) -> None:
        self.repo = Path(repo).resolve()
        _git(self.repo, "rev-parse", "--git-dir")                      # fails early if not a git repo
        self.ref, self.interval_s, self.max_runs = ref, interval_s, max_runs
        self.stop = stop or threading.Event()
        if sandbox is None:
            from greenlight.sandbox.docker_runner import DockerSandbox
            sandbox = DockerSandbox()
        self.sandbox = sandbox
        self.llm_factory = llm_factory
        key = hashlib.sha256(str(self.repo).encode()).hexdigest()[:10]
        self.state_file = state_file or ROOT / ".greenlight" / f"watch-{key}.json"
        self.runs_dir = runs_dir or ROOT / ".greenlight" / "watch-runs"
        self.traces_dir = traces_dir
        self.outbox = outbox
        self.on_run_log = on_run_log
        self.state = WatchState.load(self.state_file)
        self.log = EventLog(run_id=f"watch-{time.strftime('%Y%m%d-%H%M%S')}",
                            directory=(traces_dir or ROOT / "traces") / "watch")
        self.current: Any = None                                        # the running Orchestrator, if any
        self.exit_reason = ""

    # ------------------------------------------------------------------ loop
    def run(self) -> str:
        self.log.emit("watch.started", {"repo": str(self.repo), "ref": self.ref, "interval_s": self.interval_s,
                                        "max_runs_per_hour": self.max_runs}, stage="watch")
        errors = 0
        while not self.stop.is_set():
            try:
                action = self.poll_once()
                errors = 0
            except Exception as e:  # noqa: BLE001 - one bad cycle must not kill the watcher
                errors += 1
                action = "error"
                self.log.emit("watch.error", {"error": f"{type(e).__name__}: {str(e)[:300]}", "in_a_row": errors},
                              stage="watch")
                if errors >= 3:
                    self.exit_reason = "3 errors in a row"
                    break
            if action in STOP_OUTCOMES:
                self.exit_reason = action
                break
            self.stop.wait(self.interval_s * (2 ** min(errors, 3)))
        if self.stop.is_set() and not self.exit_reason:
            self.exit_reason = "kill switch"
        self.log.emit("watch.stopped", {"reason": self.exit_reason}, stage="watch")
        return self.exit_reason

    # ------------------------------------------------------------------ one cycle
    def poll_once(self) -> str:
        head = _git(self.repo, "rev-parse", self.ref)
        if head == self.state.last_sha:
            return "idle"
        subject = _git(self.repo, "log", "-1", "--format=%s", head)
        author = _git(self.repo, "log", "-1", "--format=%an", head)
        self.log.emit("watch.commit", {"sha": head, "subject": subject[:120], "author": author[:60]}, stage="watch")

        clone = self._clone(head)
        try:
            check = self.sandbox.run_tests(clone)
            if self.stop.is_set():
                return "HALTED"
            report = check.report
            if report is None or report.total == 0:
                self._remember(head)
                self.log.emit("watch.check_failed", {"sha": head, "detail": "the test run produced no report"},
                              stage="watch")
                return "no-report"
            if report.green:
                if self.state.handled:
                    self.log.emit("watch.recovered", {"sha": head, "cleared": len(self.state.handled)}, stage="watch")
                self.state.handled = {}
                self._remember(head)
                self.log.emit("watch.green", {"sha": head, "tests": report.total}, stage="watch")
                return "green"

            failing = sorted(c.nodeid for c in report.cases if c.outcome in ("failed", "error"))
            key = hashlib.sha256("\n".join(failing).encode()).hexdigest()[:12]
            self.log.emit("watch.red", {"sha": head, "failing": failing[:20], "key": key}, stage="watch")
            if key in self.state.handled:
                self._remember(head)
                self.log.emit("watch.duplicate", {"sha": head, "already": self.state.handled[key]}, stage="watch")
                return "duplicate"
            now = time.time()
            self.state.run_times = [t for t in self.state.run_times if now - t < 3600]
            if len(self.state.run_times) >= self.max_runs:
                self._remember(head)
                self.log.emit("watch.budget", {"sha": head, "max_runs_per_hour": self.max_runs}, stage="watch")
                return "budget"

            self.state.run_times.append(now)
            self.state.save(self.state_file)
            outcome = self._pipeline(clone, head, subject, author)
            self.state.handled[key] = {"sha": head, "outcome": outcome.status, "artifact": outcome.artifact,
                                       "run": self._last_run_id}
            self._remember(head)
            return outcome.status
        finally:
            shutil.rmtree(clone, ignore_errors=True)

    # ------------------------------------------------------------------ helpers
    def _clone(self, sha: str) -> Path:
        dest = self.runs_dir / f"{sha[:8]}-{time.strftime('%H%M%S')}"
        shutil.rmtree(dest, ignore_errors=True)
        dest.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "-q", "--no-hardlinks", str(self.repo), str(dest)],
                       check=True, capture_output=True)
        _git(dest, "checkout", "-q", "--detach", sha)
        return dest

    def _pipeline(self, clone: Path, sha: str, subject: str, author: str) -> Any:
        from greenlight.forge.mock_forge import MockForge
        from greenlight.pipeline.orchestrator import Orchestrator

        log = EventLog(directory=self.traces_dir) if self.traces_dir else EventLog()
        self._last_run_id = log.run_id
        if self.on_run_log:
            self.on_run_log(log)
        self.log.emit("watch.run", {"sha": sha, "run": log.run_id}, stage="watch")
        llm = self.llm_factory(log) if self.llm_factory else None
        self.current = Orchestrator(clone, log, sandbox=self.sandbox, llm=llm, stop=self.stop,
                                    forge=MockForge(self.outbox),
                                    trigger={"mode": "watch", "commit": sha, "subject": subject[:120],
                                             "author": author[:60]})
        try:
            outcome = self.current.run()
        finally:
            self.current = None
        if outcome.status == "VERIFIED_PR":
            branch = _git(clone, "rev-parse", "--abbrev-ref", "HEAD")
            # Bring the fix back as a branch only. The watched working tree and its HEAD are not touched.
            _git(self.repo, "fetch", "-q", str(clone), f"{branch}:{branch}")
            self.log.emit("watch.branch_ready", {"branch": branch, "sha": sha}, stage="watch")
        self.log.emit("watch.result", {"sha": sha, "outcome": outcome.status, "artifact": outcome.artifact,
                                       "run": log.run_id}, stage="watch")
        return outcome

    def _remember(self, sha: str) -> None:
        self.state.last_sha = sha
        self.state.save(self.state_file)

    def kill_current(self) -> None:
        if self.current is not None:
            self.current.sandbox.kill()

    _last_run_id = ""


def break_repo(repo: Path | str, scenario_id: str) -> str:
    """Play a teammate: commit one scenario's breaking change on top of `repo`. Returns the new sha."""
    import os

    from greenlight.scenarios import SCENARIOS

    repo = Path(repo)
    s = SCENARIOS[scenario_id]
    if _git(repo, "status", "--porcelain"):
        raise ValueError("the repo has uncommitted changes; not committing on top of them")
    files: dict[str, str] = {}                         # apply every edit in memory first: all or nothing
    for e in s.edits:
        path = repo / e.file
        text = files.get(e.file, path.read_text() if path.exists() else "")
        if e.append:
            files[e.file] = text + e.new
        elif e.old in text:
            files[e.file] = text.replace(e.old, e.new) if e.all else text.replace(e.old, e.new, 1)
        else:
            raise ValueError(f"{scenario_id} does not apply here (is it already broken this way?)")
    for name, text in files.items():
        (repo / name).write_text(text)
    env = {**os.environ, "GIT_AUTHOR_NAME": "Priya (teammate)", "GIT_AUTHOR_EMAIL": "priya@acme.test",
           "GIT_COMMITTER_NAME": "Priya (teammate)", "GIT_COMMITTER_EMAIL": "priya@acme.test"}
    for args in (["add", "-A"], ["commit", "-q", "-m", s.message]):
        subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True)
    return _git(repo, "rev-parse", "HEAD")
