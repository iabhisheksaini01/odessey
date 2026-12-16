import pytest
from pydantic import JsonValue
from repo_layout import SKILLS_DIR
from urmp_contracts.envelopes import Role, WouldAction
from urmp_contracts.org_dag import DagEdge, PlannedOp
from urmp_contracts.skill_pack import load_skill_pack
from urmp_control.gateway_client import GatewayToolFailedError
from urmp_control.llm.types import JsonObject
from urmp_control.plan_args import PlanFacts
from urmp_control.plan_dry_run import (
    PLAN_WORKER,
    dry_run_operations,
    operation_tools,
    plan_caller,
)

pytestmark = pytest.mark.unit

# Doc 10, 10.3 (ADR-059): the plan's operations go to the gateway in dry run, in plan order; a
# refusal, a missing tool or arguments that cannot be built leave an operation blocked.
RUN = "run_0007"
ORG = "contoso-mig"
FACTS = PlanFacts(org=ORG)
TOOLS = operation_tools(load_skill_pack(SKILLS_DIR).skills)
PREVIEW: JsonObject = {
    "method": "PUT",
    "path": f"/orgs/{ORG}/teams/x",
    "body_hash": "sha256:" + "0" * 64,
}


def op(n: int, kind: str, entity: str, target: str, item: dict[str, JsonValue],
       *after: int) -> PlannedOp:  # fmt: skip
    edges = tuple(DagEdge(before=f"op:{RUN}:{b:016x}", type="reference", why="w") for b in after)
    return PlannedOp(operation_id=f"op:{RUN}:{n:016x}", kind=kind, entity=entity, target=target,
                     level=2, order=n, item=item, after=edges)  # fmt: skip


def team(n: int, slug: str, *after: int, kind: str = "create") -> PlannedOp:
    return op(n, kind, "identity.team", slug, {"slug": slug, "parent": None}, *after)


class Gateway:
    def __init__(self, answers: dict[str, JsonObject]) -> None:
        self.answers = answers
        self.calls: list[tuple[str, JsonObject]] = []

    async def call(self, name: str, arguments: JsonObject) -> JsonObject:
        self.calls.append((name, arguments))
        slug = str(arguments.get("slug"))
        return self.answers.get(slug) or {"status": "ok", "data": {
            "tool": name, "would": "create", "request_preview": PREVIEW,
        }}  # fmt: skip


def refused(code: str, **more: JsonValue) -> JsonObject:
    return {"status": "error", "error": {"code": code, "message": "no", **more}}


def test_the_plan_caller_is_a_dry_run_worker() -> None:
    caller = plan_caller("contoso", RUN)
    assert (caller.principal, caller.role, caller.dry_run) == (PLAN_WORKER, Role.EXECUTE, True)


def test_the_pack_names_the_team_put_for_a_team_create() -> None:
    assert TOOLS[("identity.team", "create")] == "github.teams.put"


async def test_each_operation_is_sent_in_plan_order_with_its_digest() -> None:
    gateway = Gateway({})
    found = await dry_run_operations(gateway, [team(1, "b"), team(0, "a")], TOOLS, FACTS)
    assert [c[1]["slug"] for c in gateway.calls] == ["a", "b"]
    assert [r.would for r in found] == [WouldAction.CREATE, WouldAction.CREATE]
    assert all(r.args_sha256 and r.tool == "github.teams.put" for r in found)


async def test_a_refusal_blocks_the_operation_with_the_code() -> None:
    found = await dry_run_operations(Gateway({"a": refused("SCOPE_DENIED")}), [team(0, "a")],
                                     TOOLS, FACTS)  # fmt: skip
    assert found[0].would is WouldAction.BLOCKED_PRECONDITION
    assert found[0].detail == "github.teams.put refused it (SCOPE_DENIED)"


async def test_a_retryable_error_raises_for_the_activity_retry() -> None:
    gateway = Gateway({"a": refused("RATE_LIMITED", retry_after_seconds=5)})
    with pytest.raises(GatewayToolFailedError):
        await dry_run_operations(gateway, [team(0, "a")], TOOLS, FACTS)


async def test_an_operation_after_a_blocked_one_is_not_sent() -> None:
    gateway = Gateway({"a": refused("SCOPE_DENIED")})
    found = await dry_run_operations(gateway, [team(0, "a"), team(1, "b", 0)], TOOLS, FACTS)
    assert [c[1]["slug"] for c in gateway.calls] == ["a"]
    assert found[1].detail == "needs identity.team a, which is blocked"


async def test_an_operation_no_skill_runs_is_blocked() -> None:
    gateway = Gateway({})
    found = await dry_run_operations(gateway, [team(0, "a", kind="archive")], TOOLS, FACTS)
    assert gateway.calls == []
    assert found[0].detail == "no skill names a tool for archive of identity.team"


async def test_arguments_that_cannot_be_built_are_blocked_unsent() -> None:
    gateway = Gateway({})
    found = await dry_run_operations(gateway, [team(0, "Not A Slug")], TOOLS, FACTS)
    assert gateway.calls == []
    assert found[0].would is WouldAction.BLOCKED_PRECONDITION


async def test_a_failed_precondition_is_the_detail() -> None:
    blocked: JsonObject = {"status": "ok", "data": {
        "tool": "github.teams.put", "would": "blocked_precondition",
        "preconditions": [{"check": "parent exists", "status": "failed",
                           "detail": "team payments is missing"}],
    }}  # fmt: skip
    found = await dry_run_operations(Gateway({"a": blocked}), [team(0, "a")], TOOLS, FACTS)
    assert found[0].detail == "team payments is missing"
