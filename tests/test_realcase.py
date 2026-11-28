"""Real-world case builder, on a local stand-in for an upstream repo."""
import subprocess

import pytest

from greenlight import realcase
from greenlight.scenarios import setup_scenario
from tests.helpers import LocalSandbox


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def upstream(tmp_path, monkeypatch):
    monkeypatch.setattr(realcase, "REAL", tmp_path / "real")
    repo = setup_scenario(None, tmp_path / "upstream-lib")
    # upstream fixes a bug (negative totals were accepted) and adds a test for it, in one commit
    src = repo / "acme_invoices" / "paginate.py"
    src.write_text(src.read_text().replace(
        '        raise ValueError("per_page must be >= 1")\n',
        '        raise ValueError("per_page must be >= 1")\n    if total < 0:\n'
        '        raise ValueError("total must be >= 0")\n'))
    (repo / "tests" / "test_negative_total.py").write_text(
        "import pytest\nfrom acme_invoices.paginate import page_count\n\n\n"
        "def test_negative_total_rejected():\n    with pytest.raises(ValueError):\n        page_count(-5)\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "Fix page_count accepting negative totals")
    (repo / "README.md").write_text("docs only\n")
    git(repo, "commit", "-qam", "Fix typo in README")          # a 'fix' with no source change: not a candidate
    return repo


def test_candidates_need_source_and_tests(upstream):
    up = realcase.fetch(str(upstream))
    found = realcase.candidates(up)
    assert [c.subject for c in found] == ["Fix page_count accepting negative totals"]
    assert found[0].source == ["acme_invoices/paginate.py"] and found[0].tests == ["tests/test_negative_total.py"]


def test_build_reintroduces_the_bug_and_keeps_the_maintainers_test(upstream):
    up = realcase.fetch(str(upstream))
    sha = realcase.candidates(up)[0].sha
    case, files = realcase.build(up, sha)
    assert files == ["acme_invoices/paginate.py"]
    assert (case / "tests" / "test_negative_total.py").exists()
    assert git(case, "log", "-1", "--format=%s") == "Simplify paginate"
    r = realcase.check(case, LocalSandbox())
    assert r["fix_commit_green"] and r["head_red"] and r["failing_in_fix_tests"]
    assert r["failing"] == ["tests/test_negative_total.py::test_negative_total_rejected"]
    assert git(case, "rev-parse", "--abbrev-ref", "HEAD") == "main"


def test_sandbox_scratch_never_shows_up_in_git(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    git(repo, "init", "-q")
    LocalSandbox().run_tests(repo)                     # creates .gl/ in a repo whose .gitignore knows nothing of it
    assert (repo / ".gl").is_dir()
    assert git(repo, "status", "--porcelain") == ""
    assert not (repo / ".gitignore").exists()


def test_lint_commits_are_not_bug_candidates(upstream):
    src = upstream / "acme_invoices" / "paginate.py"
    src.write_text(src.read_text() + "\n")
    (upstream / "tests" / "test_negative_total.py").write_text(
        (upstream / "tests" / "test_negative_total.py").read_text() + "\n")
    git(upstream, "commit", "-qam", "Fix flake8 issues")
    up = realcase.fetch(str(upstream))
    assert [c.subject for c in realcase.candidates(up)] == ["Fix page_count accepting negative totals"]
