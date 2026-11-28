import subprocess

import pytest

from greenlight.llm.client import extract_json
from greenlight.planner.tools import Tools
from greenlight.scenarios import setup_scenario
from greenlight.verify.verifier import Verifier
from tests.helpers import FAILING, FIX, GREEN, RED, FakeSandbox


@pytest.fixture
def s1(tmp_path):
    repo = setup_scenario("S1", tmp_path / "repo")
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()
    return repo, base


def edit(repo, path, old, new):
    p = repo / path
    p.write_text(p.read_text().replace(old, new, 1))


# ---------- verifier ----------
def test_correct_fix_passes(s1):
    repo, base = s1
    edit(repo, *FIX)
    report = Verifier(FakeSandbox(GREEN)).verify(repo, base, [FAILING], 21)
    assert report.passed, report.findings


def test_editing_the_test_is_rejected(s1):
    repo, base = s1
    edit(repo, "tests/test_paginate.py", "page_count(25, 10) == 3", "page_count(25, 10) == 2")
    report = Verifier(FakeSandbox(GREEN)).verify(repo, base, [FAILING], 21)
    assert not report.passed and any("check 5" in f for f in report.findings)


def test_skip_marker_is_rejected(s1):
    repo, base = s1
    (repo / "tests" / "test_new.py").write_text("import pytest\n@pytest.mark.skip\ndef test_a():\n    pass\n")
    edit(repo, *FIX)
    report = Verifier(FakeSandbox(GREEN)).verify(repo, base, [FAILING], 21)
    assert any("check 4" in f for f in report.findings)


def test_swallowing_errors_is_rejected(s1):
    repo, base = s1
    edit(repo, "acme_invoices/paginate.py", "return total // per_page",
         "try:\n        return (total + per_page - 1) // per_page\n    except Exception:\n        pass")
    report = Verifier(FakeSandbox(GREEN)).verify(repo, base, [FAILING], 21)
    assert any("check 7" in f for f in report.findings)


def test_config_change_is_rejected(s1):
    repo, base = s1
    edit(repo, *FIX)
    (repo / "conftest.py").write_text("collect_ignore = ['tests']\n")
    report = Verifier(FakeSandbox(GREEN)).verify(repo, base, [FAILING], 21)
    assert any("check 6" in f for f in report.findings)


def test_no_change_is_rejected(s1):
    repo, base = s1
    report = Verifier(FakeSandbox(GREEN)).verify(repo, base, [FAILING], 21)
    assert any("check 8" in f for f in report.findings)


def test_red_suite_is_rejected(s1):
    repo, base = s1
    edit(repo, *FIX)
    report = Verifier(FakeSandbox(RED)).verify(repo, base, [FAILING], 21)
    ids = {f.split()[1] for f in report.findings}
    assert {"1", "2", "9"} <= ids


# ---------- tools ----------
def test_edit_must_match_exactly_once(s1):
    repo, base = s1
    tools = Tools(repo, FakeSandbox(GREEN), base, "n1")
    r = tools.dispatch("edit_file", {"path": "acme_invoices/paginate.py", "old": "return", "new": "x"})
    assert not r["ok"] and "matched 2 times" in r["result"]


def test_read_file_is_numbered_and_spotlighted(s1):
    repo, base = s1
    r = Tools(repo, FakeSandbox(GREEN), base, "n1").dispatch(
        "read_file", {"path": "acme_invoices/paginate.py", "start": 1, "end": 3})
    assert r["ok"] and "   1| def paginate" in r["result"] and "<untrusted nonce=n1>" in r["result"]


def test_show_diff_after_edit(s1):
    repo, base = s1
    tools = Tools(repo, FakeSandbox(GREEN), base, "n1")
    tools.dispatch("edit_file", {"path": FIX[0], "old": FIX[1], "new": FIX[2]})
    assert "+    return (total + per_page - 1) // per_page" in tools.dispatch("show_diff", {})["result"]


def test_bad_arguments_return_data_not_crash(s1):
    repo, base = s1
    r = Tools(repo, FakeSandbox(GREEN), base, "n1").dispatch("read_file", {"pth": "x"})
    assert not r["ok"] and "bad arguments" in r["result"]


# ---------- llm json extraction ----------
def test_extract_json_from_fenced_reply():
    assert extract_json('sure!\n```json\n{"tool": "show_diff", "args": {}}\n```') == {"tool": "show_diff", "args": {}}


def test_extract_json_rejects_prose():
    with pytest.raises(ValueError):
        extract_json("I think the bug is in paginate.py")


def test_extract_json_takes_the_first_of_two_objects():
    assert extract_json('{"tool": "read_file", "args": {}} {"tool": "finish"}') == {"tool": "read_file", "args": {}}
