from pathlib import Path

import pytest
from repo_layout import REPO_ROOT
from urmp_control.cli import main

pytestmark = pytest.mark.unit

EXAMPLE = REPO_ROOT / "config" / "profiles" / "example.yaml"
STARTER = "user:starter-1"


def test_profile_problem_exits_1_with_one_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["worker", "--profile", str(tmp_path / "missing.yaml")]) == 1
    assert capsys.readouterr().err == f"urmp-control: profile not found: {tmp_path}/missing.yaml\n"


def test_invalid_run_is_refused_before_temporal_is_reached(
    capsys: pytest.CaptureFixture[str],
) -> None:
    argv = ["discover", "--profile", str(EXAMPLE), "--run-id", "bad"]
    assert main([*argv, "--as", STARTER]) == 1
    err = capsys.readouterr().err
    assert err.startswith("urmp-control: invalid run: run_id")


# The topology decision gives the run its projects (doc 10, 6.2; ADR-041).
def test_discover_takes_no_scopes(capsys: pytest.CaptureFixture[str]) -> None:
    argv = ["discover", "--profile", str(EXAMPLE), "--run-id", "run_1", "--scope", "project=a"]
    with pytest.raises(SystemExit):
        main([*argv, "--as", STARTER])
    assert "--scope" in capsys.readouterr().err


# Doc 10, 5.3 (ADR-037): who starts the run is part of it, for the four-eyes check.
def test_discover_needs_who_starts_it() -> None:
    with pytest.raises(SystemExit):
        main(["discover", "--profile", str(EXAMPLE), "--run-id", "run_1"])


def test_starter_must_be_a_principal(capsys: pytest.CaptureFixture[str]) -> None:
    argv = ["discover", "--profile", str(EXAMPLE), "--run-id", "run_1"]
    assert main([*argv, "--as", "bob"]) == 1
    assert capsys.readouterr().err.startswith("urmp-control: invalid run: started_by")


def test_answer_is_checked_before_temporal_is_reached(capsys: pytest.CaptureFixture[str]) -> None:
    argv = ["decide", "--profile", str(EXAMPLE), "--run-id", "run_1", "--decision", "x"]
    assert main([*argv, "--choice", "retry", "--as", STARTER]) == 1
    assert capsys.readouterr().err.startswith("urmp-control: invalid answer: decision_id")


# An option that destroys what exists needs a reason (ADR-056); an empty one is refused here.
def test_a_decision_reason_is_checked_before_temporal_is_reached(
    capsys: pytest.CaptureFixture[str],
) -> None:
    decision = "dec:reconcile:" + "a" * 24
    argv = ["decide", "--profile", str(EXAMPLE), "--run-id", "run_1", "--decision", decision]
    assert main([*argv, "--choice", "delete_target", "--reason", "", "--as", STARTER]) == 1
    assert capsys.readouterr().err.startswith("urmp-control: invalid answer: reason")


def test_signal_is_checked_before_temporal_is_reached(capsys: pytest.CaptureFixture[str]) -> None:
    argv = ["abort", "--profile", str(EXAMPLE), "--run-id", "run_1", "--reason", ""]
    assert main([*argv, "--as", STARTER]) == 1
    assert capsys.readouterr().err.startswith("urmp-control: invalid signal: reason")


def test_a_checklist_answer_is_checked_before_temporal_is_reached(
    capsys: pytest.CaptureFixture[str],
) -> None:
    argv = ["answer", "--profile", str(EXAMPLE), "--run-id", "run_1", "--item", "check:x"]
    assert main([*argv, "--answer", "", "--as", STARTER]) == 1
    assert capsys.readouterr().err.startswith("urmp-control: invalid answer: answer")


@pytest.mark.parametrize("command", ["pause", "resume", "abort", "decide", "answer"])
def test_human_commands_need_who_sends_them(command: str) -> None:
    with pytest.raises(SystemExit):
        main([command, "--profile", str(EXAMPLE), "--run-id", "run_1"])


# Sandbox validation commands (doc 10, 11.3; ADR-065): checked before Temporal is reached.
def test_a_rule_version_must_name_its_version(capsys: pytest.CaptureFixture[str]) -> None:
    argv = ["validate-rule", "--profile", str(EXAMPLE), "--run-id", "run_1", "--rule", "rule:x"]
    assert main([*argv, "--as", STARTER]) == 1
    assert "names no version" in capsys.readouterr().err


def test_a_scenario_rejection_reason_is_checked_before_temporal_is_reached(
    capsys: pytest.CaptureFixture[str],
) -> None:
    argv = ["approve-scenario", "--profile", str(EXAMPLE), "--run-id", "run_1",
            "--rule", "rule:x@1", "--reject", "--reason", ""]  # fmt: skip
    assert main([*argv, "--as", STARTER]) == 1
    assert capsys.readouterr().err.startswith("urmp-control: invalid approval: reason")


@pytest.mark.parametrize("command", ["validate-rule", "approve-scenario"])
def test_validation_commands_need_who_sends_them(command: str) -> None:
    with pytest.raises(SystemExit):
        main([command, "--profile", str(EXAMPLE), "--run-id", "run_1", "--rule", "rule:x@1"])


# Doc 10, 11.4: rejecting a rule says why; the opt-ins name who opts in.
def test_rejecting_a_rule_needs_a_reason_before_temporal_is_reached(
    capsys: pytest.CaptureFixture[str],
) -> None:
    argv = ["approve-rule", "--profile", str(EXAMPLE), "--run-id", "run_1",
            "--rule", "rule:x@1", "--reject"]  # fmt: skip
    assert main([*argv, "--as", STARTER]) == 1
    assert "needs a reason" in capsys.readouterr().err


@pytest.mark.parametrize("command", ["promote-rule", "seed-rules", "approve-rule"])
def test_rule_commands_need_who_sends_them(command: str) -> None:
    with pytest.raises(SystemExit):
        main([command, "--profile", str(EXAMPLE), "--run-id", "run_1", "--rule", "rule:x@1"])


# Doc 10, 12.2 (ADR-068): an operator starts an execution and is named.
def test_execute_needs_who_starts_it() -> None:
    with pytest.raises(SystemExit):
        main(["execute", "--profile", str(EXAMPLE), "--run-id", "run_1",
              "--entity", "identity.team"])  # fmt: skip


# A first import of one repository names it; --target repeats like --entity.
def test_execute_passes_the_named_targets(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[tuple[str, ...], tuple[str, ...]]] = []

    async def execute(
        settings: object,
        run_id: str,
        by: str,
        entities: tuple[str, ...],
        targets: tuple[str, ...] = (),
    ) -> str:
        seen.append((entities, targets))
        return "started"

    monkeypatch.setattr("urmp_control.cli.execute", execute)
    argv = ["execute", "--profile", str(EXAMPLE), "--run-id", "run_1", "--entity", "code.repo",
            "--target", "repo-a", "--target", "repo-b", "--as", STARTER]  # fmt: skip
    main(argv)
    assert seen == [(("code.repo",), ("repo-a", "repo-b"))]


# Doc 10, 12.4 (ADR-078): a rollback names the approver and why.
def test_a_rollback_needs_a_reason() -> None:
    with pytest.raises(SystemExit):
        main(["rollback", "--profile", str(EXAMPLE), "--run-id", "run_1", "--as", STARTER])


def test_a_rollback_passes_its_level_approver_and_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, int, str]] = []

    async def roll_back(settings: object, run_id: str, by: str, level: int, reason: str) -> str:
        seen.append((by, level, reason))
        return "rolled back"

    monkeypatch.setattr("urmp_control.cli.roll_back", roll_back)
    main(["rollback", "--profile", str(EXAMPLE), "--run-id", "run_1", "--from-level", "5",
          "--reason", "wrong org", "--as", STARTER])  # fmt: skip
    assert seen == [(STARTER, 5, "wrong org")]
