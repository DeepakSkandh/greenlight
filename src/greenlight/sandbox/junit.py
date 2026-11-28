"""Parse pytest JUnit XML into a structured report. The file is written by untrusted code, so cap its size."""
from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

MAX_BYTES = 2_000_000


@dataclass
class TestCase:
    __test__ = False          # tell pytest this is not a test class
    nodeid: str
    outcome: str              # passed | failed | error | skipped
    message: str = ""


@dataclass
class TestReport:
    __test__ = False
    cases: list[TestCase] = field(default_factory=list)

    def count(self, outcome: str) -> int:
        return sum(1 for c in self.cases if c.outcome == outcome)

    @property
    def total(self) -> int:
        return len(self.cases)

    @property
    def green(self) -> bool:
        return self.total > 0 and self.count("failed") == 0 and self.count("error") == 0

    @property
    def failing(self) -> list[str]:
        return [c.nodeid for c in self.cases if c.outcome in ("failed", "error")]


def _nodeid(classname: str, name: str) -> str:
    if not classname:                                        # collection error: name is the module, dotted
        return name.replace(".", "/") + ".py"
    parts = classname.split(".")
    if len(parts) > 1 and parts[-1][:1].isupper():          # tests.test_x.TestThing
        return "/".join(parts[:-1]) + f".py::{parts[-1]}::{name}"
    return "/".join(parts) + f".py::{name}"


def parse_junit(path: Path | str) -> TestReport:
    path = Path(path)
    if path.stat().st_size > MAX_BYTES:
        raise ValueError("junit report too large")
    root = ET.parse(path).getroot()
    report = TestReport()
    for tc in root.iter("testcase"):
        outcome, message = "passed", ""
        for tag in ("failure", "error", "skipped"):
            child = tc.find(tag)
            if child is not None:
                outcome = {"failure": "failed", "error": "error", "skipped": "skipped"}[tag]
                msg, text = (child.get("message") or ""), (child.text or "")
                if text and (not msg or msg in ("collection failure", "failed on setup with")):
                    msg = f"{msg}\n{text[-400:]}".strip()       # the traceback tail holds the real error
                message = msg[:500]
                break
        report.cases.append(TestCase(_nodeid(tc.get("classname", ""), tc.get("name", "")), outcome, message))
    return report
