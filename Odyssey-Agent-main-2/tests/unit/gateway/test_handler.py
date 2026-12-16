from dataclasses import replace
from typing import Any

import pytest
from gateway_fakes import (
    APPROVED,
    HASH,
    NOW,
    OPERATION,
    RENAME,
    SKILL,
    SPECS,
    RenameIn,
    RepoOut,
    caller,
    expired_token,
    gateway,
    plan_rename,
    rename_repo,
    token,
    worker,
)
from urmp_contracts.base import ContractModel
from urmp_contracts.digest import canonical_json, sha256_digest
from urmp_contracts.envelopes import (
    ItemList,
    ToolErrorCode,
    UntrustedText,
    WouldAction,
    WouldResult,
    request_body_hash,
)
from urmp_contracts.manifests import args_digest
from urmp_contracts.skills import ArgConstraint
from urmp_gateway.errors import GatewayError
from urmp_gateway.pipeline.authz import ApprovedOperation
from urmp_gateway.pipeline.handler import Gateway
from urmp_gateway.pipeline.ledger import InMemoryLedger, LedgerRow, verify_chain
from urmp_gateway.pipeline.shape import MAX_INLINE_BYTES, MAX_INLINE_ITEMS
from urmp_gateway.registry import ToolContext, ToolSpec

pytestmark = pytest.mark.unit

REPO_ARGS = {"project": "Payments", "repository": "payments-api"}
PLANNER = worker(dry_run=True, manifest_hash=None, operation_id=None)


async def must_not_write(ctx: ToolContext, args: ContractModel) -> ContractModel:
    raise AssertionError("a dry run called the write")


async def plan_for_another_tool(ctx: ToolContext, args: ContractModel) -> WouldResult:
    plan = await plan_rename(ctx, RenameIn.model_validate(args.model_dump()))
    return plan.model_copy(update={"tool": "github.repos.delete"})


RENAME_ARGS = {"repo": "payments-api", "new_name": "payments"}


def rows(gw: Gateway) -> list[LedgerRow]:
    assert isinstance(gw.ledger, InMemoryLedger)
    return gw.ledger.rows()


async def error_code(gw: Gateway, tok: str, tool: str, args: dict[str, Any]) -> ToolErrorCode:
    result = await gw.handle_tool_call(tok, tool, args)
    assert result.status == "error"
    assert result.error is not None
    return result.error.code


class TestReadCalls:
    async def test_allowed_read_returns_data_and_a_ledger_id(self) -> None:
        gw = gateway()
        result = await gw.handle_tool_call(token(caller()), "ado.git.get_repository", REPO_ARGS)
        assert result.status == "ok"
        assert result.data == RepoOut(name="payments-api")
        assert result.ledger_id == "1"

    async def test_ledger_row_records_who_called_what(self) -> None:
        gw = gateway()
        await gw.handle_tool_call(token(caller()), "ado.git.get_repository", REPO_ARGS)
        (row,) = rows(gw)
        assert row.entry.principal == "agent:repo_agent"
        assert row.entry.tool == "ado.git.get_repository"
        assert row.entry.outcome == "ok"
        assert row.entry.at == NOW
        assert row.entry.args_sha256 == sha256_digest(canonical_json(REPO_ARGS))


class TestExitCriteria:
    async def test_agent_cannot_list_tools_outside_its_skill(self) -> None:
        names = [spec.name for spec in await gateway().list_tools(token(caller()))]
        assert names == ["ado.git.broken", "ado.git.get_repository"]

    async def test_agent_cannot_call_a_tool_outside_its_skill(self) -> None:
        gw = gateway()
        code = await error_code(gw, token(caller()), "ado.git.list_refs", REPO_ARGS)
        assert code is ToolErrorCode.AUTHZ_DENIED

    async def test_execute_without_an_approved_manifest_is_rejected(self) -> None:
        gw = gateway(approved={})
        code = await error_code(gw, token(worker()), "github.repos.update", RENAME_ARGS)
        assert code is ToolErrorCode.AUTHZ_DENIED
        assert rows(gw)[0].entry.outcome == "error:AUTHZ_DENIED"

    async def test_argument_outside_the_skill_limit_is_refused_and_ledgered(self) -> None:
        limited = {
            SKILL: {
                "ado.git.get_repository": {"repository": ArgConstraint(enum=("payments-api",))},
                "ado.git.broken": {},
            }
        }
        gw = gateway(skill_tools=limited)
        agent = token(caller())
        ok = await gw.handle_tool_call(agent, "ado.git.get_repository", REPO_ARGS)
        refused = await gw.handle_tool_call(
            agent, "ado.git.get_repository", {**REPO_ARGS, "repository": "payments-worker"}
        )
        assert ok.status == "ok"
        assert refused.error is not None
        assert refused.error.code is ToolErrorCode.AUTHZ_DENIED
        assert [row.entry.outcome for row in rows(gw)] == ["ok", "error:AUTHZ_DENIED"]

    async def test_every_call_is_ledgered_on_one_valid_chain(self) -> None:
        gw = gateway()
        agent = token(caller())
        await gw.handle_tool_call(agent, "ado.git.get_repository", REPO_ARGS)
        await gw.handle_tool_call(agent, "ado.git.list_refs", REPO_ARGS)
        await gw.handle_tool_call(agent, "ado.git.get_repository", {"project": "Payments"})
        await gw.handle_tool_call("garbage", "ado.git.get_repository", REPO_ARGS)
        outcomes = [row.entry.outcome for row in rows(gw)]
        assert outcomes == [
            "ok",
            "error:AUTHZ_DENIED",
            "error:SCHEMA_INVALID",
            "error:AUTHZ_DENIED",
        ]
        assert verify_chain(rows(gw)) == []


class TestDenials:
    async def test_unknown_tool_looks_the_same_as_a_forbidden_one(self) -> None:
        gw = gateway()
        unknown = await gw.handle_tool_call(token(caller()), "ado.git.nope", REPO_ARGS)
        forbidden = await gw.handle_tool_call(token(caller()), "ado.git.list_refs", REPO_ARGS)
        assert unknown.error == forbidden.error

    async def test_expired_token_is_denied_and_ledgered_as_unauthenticated(self) -> None:
        gw = gateway()
        code = await error_code(gw, expired_token(caller()), "ado.git.get_repository", REPO_ARGS)
        assert code is ToolErrorCode.AUTHZ_DENIED
        entry = rows(gw)[0].entry
        assert (entry.principal, entry.role, entry.tenant) == (
            "unauthenticated",
            "none",
            "contoso-poc",
        )

    async def test_bad_arguments_name_the_field_not_the_value(self) -> None:
        gw = gateway()
        args = {**REPO_ARGS, "token": "pat-looking-secret"}
        result = await gw.handle_tool_call(token(caller()), "ado.git.get_repository", args)
        assert result.error is not None
        assert result.error.code is ToolErrorCode.SCHEMA_INVALID
        assert "token" in result.error.message
        assert "pat-looking-secret" not in result.error.message

    async def test_denied_project_is_out_of_scope(self) -> None:
        gw = gateway()
        args = {"project": "test1", "repository": "anything"}
        code = await error_code(gw, token(caller()), "ado.git.get_repository", args)
        assert code is ToolErrorCode.SCOPE_DENIED

    async def test_approved_write_is_sent_once_and_replayed(self) -> None:
        sent: list[str] = []

        async def rename(ctx: ToolContext, args: ContractModel) -> ContractModel:
            sent.append("rename")
            return RepoOut(name="payments")

        specs = (*SPECS[:-1], replace(rename_repo, fn=rename))
        gw = gateway(approved=APPROVED, specs=specs)
        first = await gw.handle_tool_call(token(worker()), "github.repos.update", RENAME_ARGS)
        again = await gw.handle_tool_call(token(worker()), "github.repos.update", RENAME_ARGS)
        assert first.data == again.data == RepoOut(name="payments")
        assert sent == ["rename"]
        assert [r.entry.outcome for r in rows(gw)] == ["started", "ok", "ok"]
        assert verify_chain(rows(gw)) == []

    async def test_a_write_with_other_arguments_than_approved_is_refused_unsent(self) -> None:
        sent: list[str] = []

        async def rename(ctx: ToolContext, args: ContractModel) -> ContractModel:
            sent.append("rename")
            return RepoOut(name="billing")

        specs = (*SPECS[:-1], replace(rename_repo, fn=rename))
        gw = gateway(approved=APPROVED, specs=specs)
        args = {**RENAME_ARGS, "new_name": "billing"}
        code = await error_code(gw, token(worker()), "github.repos.update", args)
        assert (code, sent) == (ToolErrorCode.AUTHZ_DENIED, [])
        assert [r.entry.outcome for r in rows(gw)] == ["error:AUTHZ_DENIED"]

    # Doc 10, 12.1 (ADR-067): a toolbox that would now send another body than the dry run
    # showed is stopped before anything is sent, and the ledger says why.
    @pytest.mark.parametrize(("body", "outcome"), [
        ({"name": "payments"}, "ok"), ({"name": "billing"}, "error:MANIFEST_MISMATCH"),
    ])  # fmt: skip
    async def test_a_write_sends_only_the_body_its_dry_run_showed(
        self, body: dict[str, Any], outcome: str
    ) -> None:
        sent: list[str] = []

        async def rename(ctx: ToolContext, args: ContractModel) -> ContractModel:
            sent.append("rename")
            return RepoOut(name="payments")

        approved = {HASH: {OPERATION: ApprovedOperation(args_digest(RENAME),
                                                        request_body_hash(body))}}  # fmt: skip
        gw = gateway(approved=approved, specs=(*SPECS[:-1], replace(rename_repo, fn=rename)))
        await gw.handle_tool_call(token(worker()), "github.repos.update", RENAME_ARGS)
        assert rows(gw)[-1].entry.outcome == outcome
        assert sent == (["rename"] if outcome == "ok" else [])

    async def test_admin_write_without_an_operation_is_refused(self) -> None:
        admin = worker(
            principal="human:ops-1",
            role="admin",
            reason="break-glass",
            operation_id=None,
            manifest_hash=None,
        )
        code = await error_code(gateway(), token(admin), "github.repos.update", RENAME_ARGS)
        assert code is ToolErrorCode.AUTHZ_DENIED

    async def test_write_scope_is_still_checked_first(self) -> None:
        gw = gateway(approved=APPROVED)
        args = {**RENAME_ARGS, "owner": "someone-else"}
        code = await error_code(gw, token(worker()), "github.repos.update", args)
        assert code is ToolErrorCode.SCOPE_DENIED

    async def test_dry_run_of_a_write_returns_the_plan_without_writing(self) -> None:
        gw = gateway(specs=(*SPECS[:-1], replace(rename_repo, fn=must_not_write)))
        result = await gw.handle_tool_call(token(PLANNER), "github.repos.update", RENAME_ARGS)
        assert result.status == "ok"
        assert isinstance(result.data, WouldResult)
        assert result.data.would is WouldAction.UPDATE
        assert result.data.diff is not None
        assert result.data.diff[0].proposed == "payments"
        assert rows(gw)[0].entry.dry_run is True
        assert rows(gw)[0].entry.outcome == "ok"

    async def test_dry_run_of_a_write_is_still_scope_checked(self) -> None:
        args = {**RENAME_ARGS, "owner": "someone-else"}
        code = await error_code(gateway(), token(PLANNER), "github.repos.update", args)
        assert code is ToolErrorCode.SCOPE_DENIED

    async def test_planner_answering_for_another_tool_is_a_bug(self) -> None:
        gw = gateway(specs=(*SPECS[:-1], replace(rename_repo, dry_run=plan_for_another_tool)))
        with pytest.raises(TypeError, match="plan"):
            await gw.handle_tool_call(token(PLANNER), "github.repos.update", RENAME_ARGS)
        assert rows(gw)[0].entry.outcome == "error:INTERNAL"

    async def test_dry_run_of_a_read_runs_the_read(self) -> None:
        result = await gateway().handle_tool_call(
            token(caller(dry_run=True)), "ado.git.get_repository", REPO_ARGS
        )
        assert result.data == RepoOut(name="payments-api")

    async def test_list_tools_with_a_bad_token_raises(self) -> None:
        with pytest.raises(GatewayError) as caught:
            await gateway().list_tools("garbage")
        assert caught.value.code is ToolErrorCode.AUTHZ_DENIED


class TestToolFailures:
    async def test_unexpected_exception_is_ledgered_then_raised(self) -> None:
        gw = gateway()
        with pytest.raises(RuntimeError, match="bug in tool"):
            await gw.handle_tool_call(token(caller()), "ado.git.broken", REPO_ARGS)
        assert rows(gw)[0].entry.outcome == "error:INTERNAL"


SECRET = "ghp_" + "A1b2" * 9


class Commit(ContractModel):
    sha: str
    message: UntrustedText


class Commits(ItemList[Commit]):
    pass


def listing(count: int, text: str = "fix build") -> ToolSpec:
    async def list_commits(ctx: ToolContext, args: ContractModel) -> ContractModel:
        message = UntrustedText(untrusted_text=text, origin="ado:Payments/payments-api#message")
        return Commits(items=tuple(Commit(sha=f"{n:040x}", message=message) for n in range(count)))

    return replace(SPECS[0], output_model=Commits, fn=list_commits)


def with_listing(count: int, text: str = "fix build") -> Gateway:
    return gateway(specs=(listing(count, text), *SPECS[1:]))


class TestResponseShaping:
    async def test_agent_read_has_untrusted_text_withheld(self) -> None:
        result = await with_listing(1).handle_tool_call(
            token(caller()), "ado.git.get_repository", REPO_ARGS
        )
        assert isinstance(result.data, Commits)
        assert result.data.items[0].message.untrusted_text is None

    async def test_secret_in_a_result_is_masked(self) -> None:
        result = await gateway().handle_tool_call(
            token(caller()), "ado.git.get_repository", {**REPO_ARGS, "repository": SECRET}
        )
        assert result.data == RepoOut(name="[redacted:github-token]")

    async def test_large_result_returns_an_artifact(self) -> None:
        gw = with_listing(MAX_INLINE_ITEMS + 1)
        result = await gw.handle_tool_call(token(caller()), "ado.git.get_repository", REPO_ARGS)
        assert result.status == "ok"
        assert result.data is None
        assert result.artifact is not None
        assert result.artifact.count == MAX_INLINE_ITEMS + 1

    async def test_artifact_is_recorded_in_the_ledger(self) -> None:
        gw = with_listing(MAX_INLINE_ITEMS + 1)
        result = await gw.handle_tool_call(token(caller()), "ado.git.get_repository", REPO_ARGS)
        assert result.artifact is not None
        ref = result.artifact.artifact
        assert rows(gw)[0].entry.artifact_ref == f"s3://{ref.bucket}/{ref.key}"

    async def test_inline_result_has_no_ledger_artifact(self) -> None:
        gw = gateway()
        await gw.handle_tool_call(token(caller()), "ado.git.get_repository", REPO_ARGS)
        assert rows(gw)[0].entry.artifact_ref is None

    async def test_secret_in_an_error_message_is_masked(self) -> None:
        async def leaky(ctx: ToolContext, args: ContractModel) -> ContractModel:
            raise GatewayError(ToolErrorCode.NOT_FOUND, f"no repository {SECRET}")

        gw = gateway(specs=(replace(SPECS[0], fn=leaky), *SPECS[1:]))
        result = await gw.handle_tool_call(token(caller()), "ado.git.get_repository", REPO_ARGS)
        assert result.error is not None
        assert result.error.message == "no repository [redacted:github-token]"

    async def test_dry_run_plan_is_redacted(self) -> None:
        async def leaky_plan(ctx: ToolContext, args: ContractModel) -> WouldResult:
            plan = await plan_rename(ctx, RenameIn.model_validate(args.model_dump()))
            return plan.model_copy(update={"current": {"remote": f"https://x:{SECRET}@h"}})

        gw = gateway(specs=(*SPECS[:-1], replace(rename_repo, dry_run=leaky_plan)))
        result = await gw.handle_tool_call(token(PLANNER), "github.repos.update", RENAME_ARGS)
        assert isinstance(result.data, WouldResult)
        assert result.data.current == {"remote": "https://x:[redacted:github-token]@h"}

    async def test_large_dry_run_plan_names_the_dry_run_schema(self) -> None:
        async def big_plan(ctx: ToolContext, args: ContractModel) -> WouldResult:
            plan = await plan_rename(ctx, RenameIn.model_validate(args.model_dump()))
            return plan.model_copy(update={"current": {"blob": "x" * MAX_INLINE_BYTES}})

        gw = gateway(specs=(*SPECS[:-1], replace(rename_repo, dry_run=big_plan)))
        result = await gw.handle_tool_call(token(PLANNER), "github.repos.update", RENAME_ARGS)
        assert result.artifact is not None
        assert result.artifact.item_schema == "github.repos.update#/dry_run"

    async def test_write_output_is_shaped_for_the_caller(self) -> None:
        async def rename(ctx: ToolContext, args: ContractModel) -> ContractModel:
            return RepoOut(name=SECRET)

        specs = (*SPECS[:-1], replace(rename_repo, fn=rename))
        gw = gateway(approved=APPROVED, specs=specs)
        result = await gw.handle_tool_call(token(worker()), "github.repos.update", RENAME_ARGS)
        assert result.data == RepoOut(name="[redacted:github-token]")
