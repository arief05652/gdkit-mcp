from pathlib import Path

import pytest

from gdmcp.config import Settings
from gdmcp.errors import ErrorCode, GdmcpError
from gdmcp.testing import SuiteRunner


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "project.godot").write_text('config_version=5\n[application]\nconfig/name="Test"\n')
    (root / "tests").mkdir()
    return root.resolve()


async def test_run_tests_validates_path_filter_and_timeout(project: Path) -> None:
    service = SuiteRunner(Settings(project_path=project))
    for kwargs in (
        {"path": "missing"},
        {"path": ""},
        {"path": "project.godot"},
        {"path": "../outside"},
        {"filter": "bad\x00filter"},
        {"timeout": 0},
        {"timeout": 1500},
    ):
        with pytest.raises(GdmcpError) as exc:
            await service.run_tests(**kwargs)  # type: ignore[arg-type]
        assert exc.value.code in (
            ErrorCode.INVALID_ARGUMENT,
            ErrorCode.NOT_FOUND,
            ErrorCode.OUTSIDE_PROJECT,
        )


def test_parse_result_uses_last_marker() -> None:
    stdout = (
        "noise\n"
        'GDMCP_TEST_RESULT:{"suites":[]}\n'
        'GDMCP_TEST_RESULT:{"suites":[{"path":"res://tests/a.gd","tests":[]}]}\n'
    )
    parsed = SuiteRunner._parse_result(stdout)
    assert parsed is not None
    assert parsed["suites"] == [{"path": "res://tests/a.gd", "tests": []}]
    assert SuiteRunner._parse_result("GDMCP_TEST_RESULT:not-json") is None
    assert SuiteRunner._parse_result("no marker") is None
