from pathlib import Path

import pytest
from urmp_gateway.cli import main

pytestmark = pytest.mark.unit


def test_profile_problem_exits_1_with_one_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["serve", "--profile", str(tmp_path / "missing.yaml")]) == 1
    assert capsys.readouterr().err == f"urmp-gateway: profile not found: {tmp_path}/missing.yaml\n"


def test_serve_needs_a_profile() -> None:
    with pytest.raises(SystemExit):
        main(["serve"])


def test_jobs_reads_the_profile_too(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["jobs", "--profile", str(tmp_path / "missing.yaml")]) == 1
    assert capsys.readouterr().err == f"urmp-gateway: profile not found: {tmp_path}/missing.yaml\n"


def test_jobs_needs_a_profile() -> None:
    with pytest.raises(SystemExit):
        main(["jobs"])
