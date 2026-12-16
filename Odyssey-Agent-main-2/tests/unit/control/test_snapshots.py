from dataclasses import replace
from types import MappingProxyType
from typing import Any

import pytest
from extraction_rig import PACK, REPO_SKILL
from urmp_contracts.bulk import SnapshotPlan
from urmp_contracts.discovery import (
    ActivityTimeouts,
    EntityInvocation,
    RunInput,
    SnapshotRequest,
    invocation_id,
)
from urmp_contracts.envelopes import Role
from urmp_contracts.errors import ConfigError, GatewayRefusedError
from urmp_contracts.human import MAX_QUESTION, RoleGrants
from urmp_contracts.ids import make_operation_id
from urmp_control.extraction import ToolRefusedError
from urmp_control.gateway_client import GatewayToolFailedError
from urmp_control.llm.types import JsonObject
from urmp_control.snapshots import (
    BULK_EXTRACTOR,
    JOB_READER,
    bulk_caller,
    job_call,
    job_reader,
    snapshot_plan,
    wait_for_job,
)
from urmp_control.temporal.human import APPROVE
from urmp_control.temporal.workflows import SKIP, SNAPSHOT_DECISION, snapshot_decision

pytestmark = pytest.mark.unit

# The control side of bulk snapshots (doc 10, 7.1; ADR-044): the run's manifest, starting and
# waiting for a job, and the decision a human answers.
TENANT, RUN = "contoso-poc", "run_0007"
SNAPSHOT = "bulk.code.repos.snapshot"
JOB_ID = "job_" + "0" * 24


def invocation(project: str) -> EntityInvocation:
    scope = {"project": project}
    return EntityInvocation(
        tenant=TENANT,
        run_id=RUN,
        pack=PACK.ref,
        skill=REPO_SKILL.ref,
        mode="bulk",
        scope=scope,
        invocation_id=invocation_id(REPO_SKILL.ref, scope),
    )


ALPHA, BETA = invocation("alpha"), invocation("beta")
REQUEST_RUN = RunInput(
    tenant=TENANT,
    run_id=RUN,
    scopes=(),
    timeouts=ActivityTimeouts(attempt_seconds=600, total_seconds=3600),
    started_by="user:starter-1",
    roles=RoleGrants(),
    reminder_seconds=60,
)
REQUEST = SnapshotRequest(tenant=TENANT, run_id=RUN, pack=PACK.ref, invocations=(ALPHA, BETA))


def job(state: str, **changes: Any) -> JsonObject:
    return {"job_id": JOB_ID, "tool": SNAPSHOT, "state": state, **changes}


def ok(data: JsonObject) -> JsonObject:
    return {"status": "ok", "data": data, "ledger_id": "1"}


def refused(code: str, retryable: bool) -> JsonObject:
    error: JsonObject = {"code": code, "message": "no", "retryable": retryable}
    return {"status": "error", "error": error, "ledger_id": "1"}


class Answers:
    def __init__(self, *bodies: JsonObject) -> None:
        self.bodies = list(bodies)
        self.calls: list[tuple[str, JsonObject]] = []

    async def call(self, name: str, arguments: JsonObject) -> JsonObject:
        self.calls.append((name, arguments))
        return self.bodies.pop(0)


class TestSnapshotPlan:
    def test_each_bulk_call_of_each_invocation_is_one_operation(self) -> None:
        plan = snapshot_plan(PACK, REQUEST)
        assert [(op.invocation_id, op.call, op.tool, op.args) for op in plan.operations] == [
            (ALPHA.invocation_id, "repos", SNAPSHOT, {"project": "alpha"}),
            (BETA.invocation_id, "repos", SNAPSHOT, {"project": "beta"}),
        ]

    def test_operation_ids_name_the_run_invocation_and_call(self) -> None:
        (first, _) = snapshot_plan(PACK, REQUEST).operations
        assert first.operation_id == make_operation_id(
            run_id=RUN, target_entity=f"{ALPHA.invocation_id}:repos", action="snapshot"
        )

    def test_the_same_request_gives_the_same_manifest(self) -> None:
        assert snapshot_plan(PACK, REQUEST) == snapshot_plan(PACK, REQUEST)
        assert isinstance(snapshot_plan(PACK, REQUEST), SnapshotPlan)

    def test_a_skill_without_an_extractor_is_refused(self) -> None:
        bare = replace(REPO_SKILL, extractor=None)
        pack = replace(PACK, skills=MappingProxyType({REPO_SKILL.ref: bare}))
        with pytest.raises(ConfigError, match="no extractor"):
            snapshot_plan(pack, REQUEST)


def test_a_job_is_started_as_a_bulk_worker_and_read_as_a_service() -> None:
    (first, _) = snapshot_plan(PACK, REQUEST).operations
    starter = bulk_caller(TENANT, RUN, "sha256:" + "a" * 64, first.operation_id)
    reader = job_reader(TENANT, RUN)
    assert (starter.principal, starter.role, starter.operation_id) == (
        BULK_EXTRACTOR,
        Role.BULK,
        first.operation_id,
    )
    assert (reader.principal, reader.role, reader.manifest_hash) == (JOB_READER, Role.READ, None)


class TestJobCall:
    async def test_a_started_job_is_returned(self) -> None:
        started = await job_call(Answers(ok(job("queued"))), SNAPSHOT, {"project": "alpha"})
        assert (started.job_id, started.state) == (JOB_ID, "queued")

    async def test_a_refusal_is_raised_with_its_error(self) -> None:
        with pytest.raises(ToolRefusedError):
            await job_call(Answers(refused("SCOPE_DENIED", False)), SNAPSHOT, {})

    async def test_a_retryable_error_is_raised_for_the_activity_to_retry(self) -> None:
        with pytest.raises(GatewayToolFailedError):
            await job_call(Answers(refused("PROVIDER_5XX", True)), SNAPSHOT, {})

    async def test_data_that_is_not_a_job_is_refused(self) -> None:
        with pytest.raises(GatewayRefusedError, match="breaks its contract"):
            await job_call(Answers(ok({"job_id": "job-1"})), SNAPSHOT, {})


async def test_a_job_is_read_with_its_find_tool_until_it_ends() -> None:
    failed = job("failed", error={"code": "PROVIDER_5XX", "message": "503"})
    tools = Answers(ok(job("queued")), ok(job("running")), ok(failed))
    beats: list[None] = []
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    ended = await wait_for_job(
        tools, SNAPSHOT, {"project": "alpha"}, lambda: beats.append(None), sleep
    )
    assert ended.state == "failed"
    assert [name for name, _ in tools.calls] == ["bulk.code.repos.find"] * 3
    assert len(beats) == len(slept) == 2


class TestDecision:
    def test_approving_is_the_default(self) -> None:
        plan = snapshot_plan(PACK, REQUEST)
        asked = snapshot_decision(REQUEST_RUN, plan)
        assert (asked.id, asked.options, asked.default) == (
            SNAPSHOT_DECISION,
            (APPROVE, SKIP),
            APPROVE,
        )

    def test_the_question_names_every_job_and_its_arguments(self) -> None:
        plan = snapshot_plan(PACK, REQUEST)
        asked = snapshot_decision(REQUEST_RUN, plan)
        assert plan.manifest_hash in asked.question
        assert asked.question.count(SNAPSHOT) == 2
        assert "'project': 'beta'" in asked.question
        assert asked.affects_operations == tuple(op.operation_id for op in plan.operations)
        assert asked.evidence == (ALPHA.invocation_id, BETA.invocation_id)

    def test_a_long_manifest_is_cut_to_the_question_limit(self) -> None:
        many = tuple(invocation(f"project-{n:03d}") for n in range(60))
        request = REQUEST.model_copy(update={"invocations": many})
        asked = snapshot_decision(REQUEST_RUN, snapshot_plan(PACK, request))
        assert len(asked.question) == MAX_QUESTION
        assert asked.question.endswith("...")
        assert len(asked.affects_operations) == len(many)
