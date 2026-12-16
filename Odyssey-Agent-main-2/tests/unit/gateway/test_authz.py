from dataclasses import replace

import pytest
from gateway_fakes import APPROVED as FAKE_APPROVED
from gateway_fakes import (
    RENAME,
    SKILL,
    SKILL_TOOLS,
    broken,
    caller,
    find_repo,
    get_repo,
    list_refs,
    rename_repo,
    worker,
)
from pydantic import JsonValue
from urmp_contracts.envelopes import (
    CallerContext,
    ToolErrorCode,
    request_body_hash,
    tool_allowlist_hash,
)
from urmp_contracts.manifests import args_digest
from urmp_contracts.skills import ArgConstraint
from urmp_gateway.errors import GatewayError
from urmp_gateway.pipeline.authz import (
    ApprovedManifests,
    ApprovedOperation,
    InMemoryManifests,
    authorize,
    can_list,
    check_approved_args,
    check_approved_body,
    check_arguments,
)
from urmp_gateway.registry import ToolSpec

pytestmark = pytest.mark.unit

APPROVED = InMemoryManifests(FAKE_APPROVED)
HUMAN = {
    "principal": "human:ops-lead",
    "role": "admin",
    "skill": None,
    "tool_allowlist_hash": None,
    "reason": "break-glass: stuck cutover",
}


async def denial(
    ctx: CallerContext, spec: ToolSpec, manifests: ApprovedManifests = APPROVED
) -> str:
    with pytest.raises(GatewayError) as caught:
        await authorize(ctx, spec, SKILL_TOOLS, manifests)
    assert caught.value.code is ToolErrorCode.AUTHZ_DENIED
    return caught.value.message


class TestAgents:
    async def test_agent_may_call_a_tool_in_its_skill(self) -> None:
        await authorize(caller(), get_repo, SKILL_TOOLS, APPROVED)

    async def test_agent_may_not_call_a_read_tool_outside_its_skill(self) -> None:
        assert "skill" in await denial(caller(), list_refs)

    async def test_agent_may_not_call_a_write_tool(self) -> None:
        assert "role" in await denial(caller(), rename_repo)

    async def test_stale_allowlist_hash_is_denied(self) -> None:
        stale = caller(tool_allowlist_hash=tool_allowlist_hash(["ado.git.get_repository"]))
        assert "allow-list" in await denial(stale, get_repo)

    async def test_unknown_skill_is_denied(self) -> None:
        assert "skill" in await denial(caller(skill="ado/other.skill@1.0.0"), get_repo)

    def test_listing_shows_only_skill_tools(self) -> None:
        visible = [
            s.name
            for s in (get_repo, list_refs, find_repo, broken, rename_repo)
            if can_list(caller(), s, SKILL_TOOLS)
        ]
        assert visible == ["ado.git.get_repository", "ado.git.broken"]

    def test_listing_with_a_stale_hash_shows_nothing(self) -> None:
        stale = caller(tool_allowlist_hash="sha256:" + "0" * 64)
        assert not can_list(stale, get_repo, SKILL_TOOLS)


class TestWorkers:
    async def test_worker_with_approved_operation_may_execute(self) -> None:
        await authorize(worker(), rename_repo, SKILL_TOOLS, APPROVED)

    async def test_an_approved_operation_brings_its_arguments_hash(self) -> None:
        approved = await authorize(worker(), rename_repo, SKILL_TOOLS, APPROVED)
        assert approved == ApprovedOperation(args_digest(RENAME))

    def test_arguments_other_than_approved_are_denied(self) -> None:
        other = RENAME.model_copy(update={"new_name": "billing"})
        with pytest.raises(GatewayError) as caught:
            check_approved_args(ApprovedOperation(args_digest(RENAME)), other)
        assert caught.value.code is ToolErrorCode.AUTHZ_DENIED
        assert caught.value.message == "arguments differ from the approved manifest"

    def test_the_approved_arguments_pass(self) -> None:
        check_approved_args(ApprovedOperation(args_digest(RENAME)), RENAME.model_copy())


# Doc 10, 12.1 (ADR-067): the request a write sends is the one its dry run showed.
class TestApprovedBody:
    def approved(self, body: dict[str, JsonValue] | None) -> ApprovedOperation:
        digest = request_body_hash(body) if body is not None else None
        return ApprovedOperation(args_digest(RENAME), digest)

    def test_the_body_the_dry_run_showed_passes(self) -> None:
        check_approved_body(self.approved({"name": "payments"}), rename_repo, RENAME)

    def test_another_body_for_the_same_arguments_is_a_manifest_mismatch(self) -> None:
        with pytest.raises(GatewayError) as caught:
            check_approved_body(self.approved({"name": "billing"}), rename_repo, RENAME)
        assert caught.value.code is ToolErrorCode.MANIFEST_MISMATCH
        assert "another request than the approved one" in caught.value.message

    def test_a_tool_that_cannot_show_its_body_is_refused_when_one_was_approved(self) -> None:
        blind = replace(rename_repo, request_body=None)
        with pytest.raises(GatewayError) as caught:
            check_approved_body(self.approved({"name": "payments"}), blind, RENAME)
        assert caught.value.code is ToolErrorCode.MANIFEST_MISMATCH

    def test_an_operation_approved_without_a_body_is_not_checked(self) -> None:
        check_approved_body(self.approved(None), replace(rename_repo, request_body=None), RENAME)
        check_approved_body(None, rename_repo, RENAME)

    async def test_unapproved_manifest_is_denied(self) -> None:
        message = await denial(worker(), rename_repo, InMemoryManifests({}))
        assert "manifest" in message

    async def test_operation_outside_the_manifest_is_denied(self) -> None:
        other = worker(operation_id="op:run_0007:" + "f" * 16)
        assert "operation" in await denial(other, rename_repo)

    async def test_dry_run_needs_no_approved_manifest(self) -> None:
        planner = worker(manifest_hash=None, operation_id=None, dry_run=True)
        await authorize(planner, rename_repo, SKILL_TOOLS, InMemoryManifests({}))

    async def test_execute_worker_may_call_read_tools(self) -> None:
        await authorize(worker(), find_repo, SKILL_TOOLS, APPROVED)

    async def test_bulk_role_does_not_cover_execute_tools(self) -> None:
        assert "role" in await denial(worker(role="bulk"), rename_repo)

    def test_listing_hides_tools_the_role_cannot_call(self) -> None:
        assert can_list(worker(), rename_repo, SKILL_TOOLS)
        assert not can_list(worker(role="bulk"), rename_repo, SKILL_TOOLS)


class TestHumans:
    async def test_admin_may_execute_without_a_manifest(self) -> None:
        await authorize(caller(**HUMAN), rename_repo, SKILL_TOOLS, InMemoryManifests({}))

    def test_admin_sees_every_tool(self) -> None:
        assert can_list(caller(**HUMAN), rename_repo, SKILL_TOOLS)


async def test_service_reader_may_call_any_read_tool() -> None:
    verifier = caller(principal="service:verifier", skill=None, tool_allowlist_hash=None)
    await authorize(verifier, list_refs, SKILL_TOOLS, APPROVED)
    assert SKILL in SKILL_TOOLS


LIMITED = {
    SKILL: {
        "ado.git.get_repository": {"repository": ArgConstraint(pattern=r"^payments-[a-z]+$")},
        "ado.git.broken": {},
    }
}


def argument_denial(ctx: CallerContext, args: dict[str, JsonValue]) -> str:
    with pytest.raises(GatewayError) as caught:
        check_arguments(ctx, get_repo, args, LIMITED)
    assert caught.value.code is ToolErrorCode.AUTHZ_DENIED
    return caught.value.message


class TestArgumentConstraints:
    def test_argument_inside_the_skill_limit_passes(self) -> None:
        check_arguments(caller(), get_repo, {"project": "P", "repository": "payments-api"}, LIMITED)

    def test_argument_outside_the_limit_is_denied_without_echoing_it(self) -> None:
        message = argument_denial(caller(), {"project": "P", "repository": "secret-repo"})
        assert "repository" in message
        assert "secret-repo" not in message

    def test_missing_constrained_argument_is_denied(self) -> None:
        assert "repository" in argument_denial(caller(), {"project": "P"})

    def test_null_constrained_argument_is_denied(self) -> None:
        assert "repository" in argument_denial(caller(), {"project": "P", "repository": None})

    def test_unconstrained_tool_takes_any_arguments(self) -> None:
        check_arguments(caller(), broken, {"project": "P", "repository": "anything"}, LIMITED)

    @pytest.mark.parametrize(
        "ctx",
        [
            worker(),
            caller(principal="service:discovery", skill=None, tool_allowlist_hash=None),
            caller(principal="service:discovery"),
        ],
        ids=["worker", "service", "service-holding-the-skill"],
    )
    def test_skill_limits_bind_agents_only(self, ctx: CallerContext) -> None:
        check_arguments(ctx, get_repo, {"project": "P", "repository": "other"}, LIMITED)


# The rule sandbox's tools (doc 10, 11.3; ADR-065): a worker with an approved plan may not call
# them; only a sandbox principal may, with its own approved sandbox manifest.
class TestSandboxTools:
    SPEC = replace(rename_repo, name="github.sandbox.create_repo", sandbox_only=True)

    async def test_a_worker_may_not_call_a_sandbox_tool(self) -> None:
        assert "rule sandbox only" in await denial(worker(), self.SPEC)

    async def test_a_sandbox_principal_may_with_an_approved_manifest(self) -> None:
        sandbox = worker(principal="sandbox:rule-validator")
        approved = ApprovedOperation("sha256:" + "a" * 64)
        await authorize(sandbox, self.SPEC, SKILL_TOOLS, InMemoryManifests({
            str(sandbox.manifest_hash): {str(sandbox.operation_id): approved}
        }))  # fmt: skip

    async def test_a_sandbox_principal_still_needs_an_approved_manifest(self) -> None:
        sandbox = worker(principal="sandbox:rule-validator")
        assert "not approved" in await denial(sandbox, self.SPEC, InMemoryManifests({}))
