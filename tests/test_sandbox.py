import pytest

from greenlight.sandbox.junit import parse_junit

SAMPLE = """<?xml version="1.0"?><testsuites><testsuite name="pytest">
<testcase classname="tests.test_paginate" name="test_first_page"/>
<testcase classname="tests.test_paginate" name="test_page_count_rounds_up">
  <failure message="assert 2 == 3">trace</failure></testcase>
<testcase classname="tests.test_x.TestThing" name="test_y"><skipped message="nope"/></testcase>
</testsuite></testsuites>"""


def test_parse_junit(tmp_path):
    p = tmp_path / "j.xml"
    p.write_text(SAMPLE)
    r = parse_junit(p)
    assert r.total == 3 and not r.green
    assert r.failing == ["tests/test_paginate.py::test_page_count_rounds_up"]
    assert r.cases[2].nodeid == "tests/test_x.py::TestThing::test_y"


def _docker_ok() -> bool:
    try:
        import docker

        docker.from_env(timeout=3).ping()
        return True
    except Exception:  # noqa: BLE001
        return False


needs_docker = pytest.mark.skipif(not _docker_ok(), reason="Docker engine not running")


@pytest.mark.docker
@needs_docker
def test_baseline_green_and_s1_red(tmp_path):
    from greenlight.sandbox.docker_runner import DockerSandbox
    from greenlight.scenarios import setup_scenario

    sb = DockerSandbox(timeout_s=180)
    sb.ensure_image()

    base = sb.run_tests(setup_scenario(None, tmp_path / "base"))
    assert base.report and base.report.green and base.report.total == 21

    s1 = sb.run_tests(setup_scenario("S1", tmp_path / "s1"))
    assert s1.report and s1.report.failing == ["tests/test_paginate.py::test_page_count_rounds_up"]


@pytest.mark.docker
@needs_docker
def test_sandbox_has_no_network(tmp_path):
    from greenlight.sandbox.docker_runner import DockerSandbox
    from greenlight.scenarios import setup_scenario

    repo = setup_scenario(None, tmp_path / "net")
    (repo / "tests" / "test_net.py").write_text(
        "import socket, pytest\n"
        "def test_no_network():\n"
        "    with pytest.raises(OSError):\n"
        "        socket.create_connection(('1.1.1.1', 53), timeout=3)\n")
    r = DockerSandbox().run_tests(repo, "tests/test_net.py")
    assert r.report and r.report.green
