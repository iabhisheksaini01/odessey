from typing import Any, get_args

import pytest
from pydantic import BaseModel, ConfigDict, ValidationError
from urmp_contracts.envelopes import (
    AgentOutput,
    ArtifactRef,
    CallerContext,
    LedgerEvidence,
    ModelAlias,
    Role,
    SkillEvidence,
    ToolCall,
    ToolError,
    ToolErrorCode,
    ToolResult,
)
from urmp_contracts.settings import ModelAliases

pytestmark = pytest.mark.unit

HASH_A = "sha256:" + "a" * 64
HASH_B = "sha256:" + "b" * 64


class Repo(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    name: str
    is_disabled: bool


def agent_context(**overrides: Any) -> dict[str, Any]:
    return {
        "run_id": "run_0007",
        "tenant": "contoso-poc",
        "principal": "agent:access_subagent",
        "role": "read",
        "skill": "ado/access.acl@0.3.0",
        "tool_allowlist_hash": HASH_A,
        **overrides,
    }


def worker_context(**overrides: Any) -> dict[str, Any]:
    return {
        "run_id": "run_0007",
        "tenant": "contoso-poc",
        "principal": "worker:wkr-2",
        "role": "execute",
        "manifest_hash": HASH_B,
        "operation_id": "op:run_0007:7f3c2a19d04e8b61",
        **overrides,
    }


def agent_output(**overrides: Any) -> dict[str, Any]:
    return {
        "agent": "mapping_agent",
        "prompt_version": "mapping_agent@1.2",
        "model_alias": "reasoning",
        "result": {"name": "payments-api", "is_disabled": False},
        "evidence": [{"kind": "ledger", "ledger_id": "1042"}],
        "confidence": 0.82,
        "status": "proposed",
        **overrides,
    }


class TestCallerContext:
    def test_agent_read_context_is_valid(self) -> None:
        ctx = CallerContext.model_validate(agent_context())
        assert ctx.role is Role.READ
        assert ctx.dry_run is False

    def test_round_trips_through_json(self) -> None:
        ctx = CallerContext.model_validate(worker_context())
        assert CallerContext.model_validate_json(ctx.model_dump_json()) == ctx

    @pytest.mark.parametrize("missing", ["skill", "tool_allowlist_hash"])
    def test_agent_needs_skill_and_allowlist_hash(self, missing: str) -> None:
        with pytest.raises(ValidationError, match="agent callers need skill"):
            CallerContext.model_validate(agent_context(**{missing: None}))

    @pytest.mark.parametrize("role", ["execute", "bulk", "admin"])
    def test_agent_can_only_read(self, role: str) -> None:
        with pytest.raises(ValidationError, match="agent callers may only use role read"):
            CallerContext.model_validate(
                agent_context(
                    role=role, manifest_hash=HASH_B, operation_id="op:run_0007:0000000000000000"
                )
            )

    @pytest.mark.parametrize("role", ["execute", "bulk"])
    @pytest.mark.parametrize("missing", ["manifest_hash", "operation_id"])
    def test_write_roles_need_manifest_hash_and_operation(self, role: str, missing: str) -> None:
        with pytest.raises(ValidationError, match="need manifest_hash and operation_id"):
            CallerContext.model_validate(worker_context(role=role, **{missing: None}))

    def test_dry_run_of_a_write_needs_no_approved_manifest(self) -> None:
        ctx = CallerContext.model_validate(
            worker_context(manifest_hash=None, operation_id=None, dry_run=True)
        )
        assert ctx.dry_run is True

    def test_read_role_cannot_carry_write_authority(self) -> None:
        with pytest.raises(ValidationError, match="read callers cannot carry"):
            CallerContext.model_validate(agent_context(manifest_hash=HASH_B))

    @pytest.mark.parametrize(
        "principal", ["worker:wkr-2", "sandbox:rule-check", "service:verifier"]
    )
    def test_admin_needs_a_human_principal(self, principal: str) -> None:
        with pytest.raises(ValidationError, match="callers may only use role"):
            CallerContext.model_validate(
                worker_context(
                    principal=principal,
                    role="admin",
                    manifest_hash=None,
                    operation_id=None,
                    reason="fix",
                )
            )

    @pytest.mark.parametrize("role", ["execute", "bulk"])
    def test_service_principal_can_only_read(self, role: str) -> None:
        with pytest.raises(ValidationError, match="service callers may only use role read"):
            CallerContext.model_validate(worker_context(principal="service:verifier", role=role))

    def test_service_principal_can_read_without_a_skill(self) -> None:
        ctx = CallerContext.model_validate(
            agent_context(principal="service:verifier", skill=None, tool_allowlist_hash=None)
        )
        assert ctx.principal_kind == "service"

    def test_sandbox_principal_cannot_bulk(self) -> None:
        with pytest.raises(ValidationError, match="sandbox callers may only use role execute"):
            CallerContext.model_validate(
                worker_context(principal="sandbox:rule-check", role="bulk")
            )

    @pytest.mark.parametrize("principal", ["worker:wkr-2", "sandbox:rule-check"])
    def test_write_principals_cannot_use_role_read(self, principal: str) -> None:
        with pytest.raises(ValidationError, match="callers may only use role"):
            CallerContext.model_validate(
                worker_context(
                    principal=principal, role="read", manifest_hash=None, operation_id=None
                )
            )

    @pytest.mark.parametrize("role", ["execute", "bulk"])
    def test_worker_may_execute_or_bulk(self, role: str) -> None:
        assert CallerContext.model_validate(worker_context(role=role)).role == role

    def test_admin_needs_a_reason(self) -> None:
        with pytest.raises(ValidationError, match="role admin needs a reason"):
            CallerContext.model_validate(
                worker_context(
                    principal="human:ops-1", role="admin", manifest_hash=None, operation_id=None
                )
            )

    def test_human_principal_is_admin_only(self) -> None:
        with pytest.raises(ValidationError, match="human callers may only use role admin"):
            CallerContext.model_validate(worker_context(principal="human:ops-1"))

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("principal", "verifier"),
            ("principal", "robot:x"),
            ("run_id", "7"),
            ("tenant", "Contoso POC"),
            ("skill", "access.acl"),
            ("tool_allowlist_hash", "sha256:4be1"),
            ("tool_allowlist_hash", "a" * 64),
        ],
    )
    def test_malformed_identifiers_are_rejected(self, field: str, value: str) -> None:
        with pytest.raises(ValidationError, match=field):
            CallerContext.model_validate(agent_context(**{field: value}))

    def test_unknown_field_is_rejected(self) -> None:
        with pytest.raises(ValidationError, match="extra"):
            CallerContext.model_validate(agent_context(is_trusted=True))

    def test_is_immutable(self) -> None:
        ctx = CallerContext.model_validate(agent_context())
        with pytest.raises(ValidationError):
            ctx.role = Role.EXECUTE  # type: ignore[misc]


class TestToolCall:
    def test_round_trips_through_json(self) -> None:
        call = ToolCall.model_validate(
            {
                "tool": "github.rulesets.create",
                "args": {"owner": "contoso-target", "repo": "payments-api", "rules": [1, None]},
                "caller": worker_context(),
            }
        )
        assert ToolCall.model_validate_json(call.model_dump_json()) == call

    @pytest.mark.parametrize("tool", ["create", "GitHub.Rulesets", "github..create", "github.x "])
    def test_tool_name_must_be_dotted_lowercase(self, tool: str) -> None:
        with pytest.raises(ValidationError, match="tool"):
            ToolCall.model_validate({"tool": tool, "args": {}, "caller": agent_context()})


class TestToolResult:
    def test_ok_result_carries_typed_data(self) -> None:
        result = ToolResult[Repo].model_validate(
            {
                "status": "ok",
                "data": {"name": "payments-api", "is_disabled": False},
                "ledger_id": "9",
            }
        )
        assert result.data == Repo(name="payments-api", is_disabled=False)

    def test_round_trips_through_json(self) -> None:
        result = ToolResult[Repo].model_validate(
            {"status": "ok", "data": {"name": "cart", "is_disabled": True}, "ledger_id": "9"}
        )
        assert ToolResult[Repo].model_validate_json(result.model_dump_json()) == result

    def test_data_is_validated_against_the_output_model(self) -> None:
        with pytest.raises(ValidationError, match="is_disabled"):
            ToolResult[Repo].model_validate(
                {"status": "ok", "data": {"name": "cart"}, "ledger_id": "9"}
            )

    def test_ok_result_cannot_carry_an_error(self) -> None:
        with pytest.raises(ValidationError, match="ok results cannot carry an error"):
            ToolResult[Repo].model_validate(
                {"status": "ok", "error": {"code": "NOT_FOUND", "message": "x"}, "ledger_id": "9"}
            )

    def test_error_result_needs_an_error(self) -> None:
        with pytest.raises(ValidationError, match="error results need an error"):
            ToolResult[Repo].model_validate({"status": "error", "ledger_id": "9"})

    def test_error_result_cannot_carry_data(self) -> None:
        with pytest.raises(ValidationError, match="error results cannot carry data"):
            ToolResult[Repo].model_validate(
                {
                    "status": "error",
                    "data": {"name": "cart", "is_disabled": False},
                    "error": {"code": "CONFLICT", "message": "exists and differs"},
                    "ledger_id": "9",
                }
            )

    def test_large_data_travels_as_an_artifact_reference(self) -> None:
        result = ToolResult[Repo].model_validate(
            {
                "status": "ok",
                "artifact": {
                    "artifact": {
                        "bucket": "contoso-poc-artifacts",
                        "key": "run_0007/inventory/repos.jsonl",
                        "sha256": HASH_A,
                        "size_bytes": 52_311,
                        "media_type": "application/x-ndjson",
                        "records": 9,
                    },
                    "count": 9,
                    "item_schema": "ado.git.list_repositories#/output/items",
                },
                "ledger_id": "9",
            }
        )
        assert result.artifact is not None
        assert result.artifact.artifact.records == 9


class TestToolError:
    @pytest.mark.parametrize(
        ("code", "retryable"),
        [
            ("AUTHZ_DENIED", False),
            ("SCHEMA_INVALID", False),
            ("SCOPE_DENIED", False),
            ("RATE_LIMITED", True),
            ("NOT_FOUND", False),
            ("CONFLICT", False),
            ("AMBIGUOUS_WRITE", True),
            ("CRITICAL_PARTIAL_WRITE", False),
            ("PROVIDER_5XX", True),
            ("PROVIDER_REJECTED", False),
            ("PRECONDITION_FAILED", True),
            ("UNREADABLE", False),
        ],
    )
    def test_retryable_follows_the_error_taxonomy(self, code: str, retryable: bool) -> None:
        extra = {"retry_after_seconds": 30} if code == "RATE_LIMITED" else {}
        error = ToolError.model_validate({"code": code, "message": "x", **extra})
        assert error.retryable is retryable

    def test_taxonomy_covers_every_code(self) -> None:
        assert len(ToolErrorCode) == 13

    def test_retryable_is_serialized_for_consumers(self) -> None:
        error = ToolError(code=ToolErrorCode.PROVIDER_5XX, message="bad gateway")
        assert error.model_dump()["retryable"] is True

    def test_error_result_round_trips_through_json(self) -> None:
        result = ToolResult[Repo].model_validate(
            {
                "status": "error",
                "error": {"code": "RATE_LIMITED", "message": "x", "retry_after_seconds": 30},
                "ledger_id": "9",
            }
        )
        assert ToolResult[Repo].model_validate_json(result.model_dump_json()) == result

    def test_retryable_flag_that_contradicts_the_taxonomy_is_rejected(self) -> None:
        with pytest.raises(ValidationError, match="retryable must be False for AUTHZ_DENIED"):
            ToolError.model_validate({"code": "AUTHZ_DENIED", "message": "x", "retryable": True})

    def test_rate_limited_needs_retry_after(self) -> None:
        with pytest.raises(ValidationError, match="RATE_LIMITED needs retry_after_seconds"):
            ToolError.model_validate({"code": "RATE_LIMITED", "message": "budget exhausted"})

    def test_retry_after_is_only_for_retryable_errors(self) -> None:
        with pytest.raises(ValidationError, match="only on retryable errors"):
            ToolError.model_validate(
                {"code": "AUTHZ_DENIED", "message": "x", "retry_after_seconds": 5}
            )


class TestArtifactRef:
    @pytest.mark.parametrize("key", ["/abs/key", "run/../secrets", "run//x", ""])
    def test_key_must_be_a_clean_relative_path(self, key: str) -> None:
        with pytest.raises(ValidationError, match="key"):
            ArtifactRef.model_validate(
                {
                    "bucket": "contoso-poc-artifacts",
                    "key": key,
                    "sha256": HASH_A,
                    "size_bytes": 1,
                    "media_type": "application/json",
                }
            )

    def test_size_cannot_be_negative(self) -> None:
        with pytest.raises(ValidationError, match="size_bytes"):
            ArtifactRef.model_validate(
                {
                    "bucket": "contoso-poc-artifacts",
                    "key": "a.json",
                    "sha256": HASH_A,
                    "size_bytes": -1,
                    "media_type": "application/json",
                }
            )


class TestAgentOutput:
    def test_valid_output_round_trips_through_json(self) -> None:
        output = AgentOutput[Repo].model_validate(agent_output())
        assert AgentOutput[Repo].model_validate_json(output.model_dump_json()) == output

    def test_evidence_kinds_are_parsed_by_discriminator(self) -> None:
        output = AgentOutput[Repo].model_validate(
            agent_output(
                evidence=[
                    {"kind": "ledger", "ledger_id": "1042"},
                    {"kind": "skill", "skill": "ado/access.acl@0.3.0", "section": "gotchas"},
                ]
            )
        )
        assert isinstance(output.evidence[0], LedgerEvidence)
        assert isinstance(output.evidence[1], SkillEvidence)

    def test_proposal_needs_evidence(self) -> None:
        with pytest.raises(ValidationError, match="proposed outputs need evidence"):
            AgentOutput[Repo].model_validate(agent_output(evidence=[]))

    def test_human_decision_may_have_no_evidence(self) -> None:
        output = AgentOutput[Repo].model_validate(
            agent_output(evidence=[], status="needs_human_decision", confidence=0.3)
        )
        assert output.status == "needs_human_decision"

    @pytest.mark.parametrize("confidence", [-0.01, 1.01])
    def test_confidence_is_between_zero_and_one(self, confidence: float) -> None:
        with pytest.raises(ValidationError, match="confidence"):
            AgentOutput[Repo].model_validate(agent_output(confidence=confidence))

    def test_result_is_validated_against_the_result_model(self) -> None:
        with pytest.raises(ValidationError, match="result"):
            AgentOutput[Repo].model_validate(agent_output(result={"name": "x", "extra": 1}))

    @pytest.mark.parametrize("version", ["mapping_agent", "mapping_agent@v1", "Mapping@1"])
    def test_prompt_version_is_name_at_version(self, version: str) -> None:
        with pytest.raises(ValidationError, match="prompt_version"):
            AgentOutput[Repo].model_validate(agent_output(prompt_version=version))

    def test_unknown_model_alias_is_rejected(self) -> None:
        with pytest.raises(ValidationError, match="model_alias"):
            AgentOutput[Repo].model_validate(agent_output(model_alias="anthropic.claude-x"))

    def test_model_aliases_match_the_settings_aliases(self) -> None:
        assert set(get_args(ModelAlias)) == set(ModelAliases.model_fields)

    def test_json_schema_is_closed_and_embeds_the_result_schema(self) -> None:
        schema = AgentOutput[Repo].model_json_schema()
        assert schema["additionalProperties"] is False
        repo_schema = schema["$defs"]["Repo"]
        assert repo_schema["additionalProperties"] is False
        assert set(repo_schema["required"]) == {"name", "is_disabled"}
