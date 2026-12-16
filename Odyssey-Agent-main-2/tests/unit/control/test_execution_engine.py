from typing import Any

import pytest
from urmp_contracts.errors import ConfigError, ManifestMismatchError
from urmp_contracts.execution import Compensation
from urmp_contracts.manifests import (
    Manifest,
    ManifestOperation,
    PlanContext,
    arguments_digest,
)
from urmp_control.engines.execution import exec_operations

pytestmark = pytest.mark.unit

# Doc 10, 12.1 (ADR-067): a sealed plan's operations, each with the arguments it was approved
# with and what would undo it.
TEAM, RULESET = "op:run_0007:1b2e000000000000", "op:run_0007:7f3c2a19b0c4d5e6"
TEAM_ARGS: dict[str, Any] = {"org": "contoso-target", "slug": "payments-leads"}
RULESET_ARGS: dict[str, Any] = {"org": "contoso-target", "scope": "payments-api",
                                "name": "[urmp] main"}  # fmt: skip
CONTEXT = PlanContext(
    source="azure-devops:contoso-source", target="github:contoso-target",
    skill_pack="urmp-skills@0.26.0#sha256:" + "0" * 64, gateway_version="0.1.0",
    gateway_policy="sha256:" + "1" * 64, approvals_required=1,
)  # fmt: skip
MANIFEST = Manifest(
    tenant="contoso-poc", run_id="run_0007", kind="plan", plan=CONTEXT,
    operations=(
        ManifestOperation(operation_id=TEAM, tool="github.teams.put",
                          args_sha256=arguments_digest(TEAM_ARGS), level=2,
                          body_sha256="sha256:" + "a" * 64),
        ManifestOperation(operation_id=RULESET, tool="github.rulesets.put",
                          args_sha256=arguments_digest(RULESET_ARGS), level=5,
                          body_sha256="sha256:" + "b" * 64, depends_on=(TEAM,)),
    ),
)  # fmt: skip
UNDO = {RULESET: Compensation(tool="github.rulesets.delete", args=RULESET_ARGS)}


def test_each_operation_carries_its_approved_arguments_and_what_undoes_it() -> None:
    team, ruleset = exec_operations(MANIFEST, {TEAM: TEAM_ARGS, RULESET: RULESET_ARGS}, UNDO)
    assert (team.level, team.compensation, team.depends_on) == (2, None, ())
    assert (ruleset.manifest_hash, ruleset.depends_on) == (MANIFEST.manifest_hash(), (TEAM,))
    assert ruleset.compensation == UNDO[RULESET]
    assert (ruleset.status, ruleset.body_sha256) == ("pending", "sha256:" + "b" * 64)


def test_arguments_built_again_that_differ_are_a_manifest_mismatch() -> None:
    other = {**RULESET_ARGS, "name": "[urmp] other"}
    with pytest.raises(ManifestMismatchError, match=RULESET):
        exec_operations(MANIFEST, {TEAM: TEAM_ARGS, RULESET: other}, {})


def test_an_operation_without_arguments_is_a_manifest_mismatch() -> None:
    with pytest.raises(ManifestMismatchError, match="no arguments"):
        exec_operations(MANIFEST, {TEAM: TEAM_ARGS}, {})


def test_only_a_plan_manifest_is_executed_here() -> None:
    foundation = MANIFEST.model_copy(update={"kind": "foundation", "plan": None})
    with pytest.raises(ConfigError, match="plan manifest"):
        exec_operations(foundation, {TEAM: TEAM_ARGS, RULESET: RULESET_ARGS}, {})
