"""Run pytest in a locked-down container: no network, non-root, read-only, capped CPU/RAM/time."""
from __future__ import annotations

import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import docker
from docker.errors import ImageNotFound

from greenlight.sandbox.junit import TestReport, parse_junit

IMAGE = "greenlight-sandbox:py312"
BUILD_DIR = Path(__file__).parent


@dataclass
class RunResult:
    exit_code: int | None
    timed_out: bool
    killed: bool
    duration_s: float
    output: str
    report: TestReport | None


def exclude_scratch(repo: Path) -> None:
    """Keep the sandbox's scratch dir (.gl/) out of git without editing the repo's own .gitignore.

    Uses the repo-local exclude file, which is never committed, so a fix PR can never include it.
    """
    try:
        rel = subprocess.run(["git", "rev-parse", "--git-path", "info/exclude"], cwd=repo, capture_output=True,
                             text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return                                   # not a git repo: nothing to protect
    path = Path(rel) if Path(rel).is_absolute() else repo / rel
    text = path.read_text() if path.exists() else ""
    if ".gl/" not in text.split():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + ("" if text.endswith("\n") or not text else "\n") + ".gl/\n")


class DockerSandbox:
    def __init__(self, timeout_s: int = 120, cpus: float = 2.0, memory: str = "1g") -> None:
        self.client = docker.from_env()
        self.timeout_s, self.cpus, self.memory = timeout_s, cpus, memory
        self._current = None
        self._killed = False

    def ensure_image(self) -> None:
        try:
            self.client.images.get(IMAGE)
        except ImageNotFound:
            self.client.images.build(path=str(BUILD_DIR), tag=IMAGE, rm=True)

    def kill(self) -> None:
        """Used by the kill switch: stop whatever is running right now."""
        self._killed = True
        if self._current is not None:
            try:
                self._current.kill()
            except Exception:  # noqa: BLE001
                pass

    def run_tests(self, repo: Path | str, selector: str = "") -> RunResult:
        repo = Path(repo).resolve()
        out = repo / ".gl"
        out.mkdir(exist_ok=True)
        exclude_scratch(repo)
        junit = out / "junit.xml"
        junit.unlink(missing_ok=True)
        cmd = ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider", "--junitxml=/work/.gl/junit.xml"]
        if selector:
            cmd.append(selector)

        self._killed = False
        t0 = time.perf_counter()
        container = self.client.containers.run(
            IMAGE, cmd, detach=True, working_dir="/work",
            volumes={str(repo): {"bind": "/work", "mode": "rw"}},
            network_disabled=True, read_only=True, tmpfs={"/tmp": "rw,size=64m"},
            user=f"{os.getuid()}:{os.getgid()}", environment={"PYTHONDONTWRITEBYTECODE": "1", "HOME": "/tmp", "PYTHONPATH": "/work/src"},
            mem_limit=self.memory, nano_cpus=int(self.cpus * 1e9), pids_limit=256,
            cap_drop=["ALL"], security_opt=["no-new-privileges"],
            labels={"greenlight.sandbox": "1"},
        )
        self._current = container
        timed_out, code = False, None
        try:
            code = container.wait(timeout=self.timeout_s).get("StatusCode")
        except Exception:  # noqa: BLE001 - timeout or connection drop
            timed_out = True
            try:
                container.kill()
            except Exception:  # noqa: BLE001
                pass
        output = container.logs().decode("utf-8", errors="replace")[-8000:]
        container.remove(force=True)
        self._current = None
        report = parse_junit(junit) if junit.exists() else None
        return RunResult(code, timed_out, self._killed, time.perf_counter() - t0, output, report)
