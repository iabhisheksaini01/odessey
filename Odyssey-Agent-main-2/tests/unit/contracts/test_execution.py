from typing import Any

import pytest
from pydantic import ValidationError
from urmp_contracts.execution import TRANSITIONS, ExecOperation
from urmp_contracts.manifests import args_digest, arguments_digest
from urmp_contracts.tools.github import RulesetRef

pytestmark = pytest.mark.unit

# Doc 10, 12.1 (ADR-067): an approved plan's operation as execution runs it.
ARGS: dict[str, Any] = {"org": "contoso-target", "scope": "payments-api", "name": "[urmp] main"}
OP = "op:run_0007:7f3c2a19b0c4d5e6"


def operation(**changes: Any) -> ExecOperation:
    raw: dict[str, Any] = {
        "tenant": "contoso-poc", "run_id": "run_0007", "operation_id": OP,
        "manifest_hash": "sha256:" + "7" * 64, "level": 5, "tool": "github.rulesets.put",
        "args": ARGS, "args_sha256": arguments_digest(ARGS), "body_sha256": "sha256:" + "b" * 64,
        "depends_on": ["op:run_0007:1b2e000000000000"],
    }  # fmt: skip
    return ExecOperation.model_validate({**raw, **changes})


def test_stored_arguments_hash_as_the_gateway_hashes_a_validated_call() -> None:
    assert arguments_digest(ARGS) == args_digest(RulesetRef.model_validate(ARGS))


def test_an_operation_starts_pending_with_its_approved_arguments() -> None:
    found = operation()
    assert (found.status, found.args, found.compensation) == ("pending", ARGS, None)


def test_arguments_that_do_not_hash_to_the_approved_hash_are_refused() -> None:
    with pytest.raises(ValidationError, match="do not hash to the approved"):
        operation(args={**ARGS, "name": "[urmp] other"})


def test_an_operation_of_another_run_is_refused() -> None:
    with pytest.raises(ValidationError, match="another run"):
        operation(run_id="run_0008")


def test_an_operation_cannot_wait_for_itself() -> None:
    with pytest.raises(ValidationError, match="wait for itself"):
        operation(depends_on=[OP])


def test_a_finished_operation_carries_what_it_ended_with() -> None:
    with pytest.raises(ValidationError, match="output"):
        operation(status="succeeded")
    with pytest.raises(ValidationError, match="error"):
        operation(status="failed")
    assert operation(status="succeeded", output={"exists": True}).output == {"exists": True}


def test_status_only_moves_forward_and_a_failure_is_run_again_skipped_or_escalated() -> None:
    assert TRANSITIONS["pending"] == {"running", "skipped", "escalated"}
    assert TRANSITIONS["running"] == {"succeeded", "failed", "ambiguous"}
    assert TRANSITIONS["failed"] == {"running", "skipped", "escalated"}
    assert not TRANSITIONS["succeeded"] | TRANSITIONS["skipped"] | TRANSITIONS["escalated"]
