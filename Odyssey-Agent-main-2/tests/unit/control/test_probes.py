from dataclasses import replace

import pytest
from extraction_rig import PACK, REPO_SKILL
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.discovery import ActivityTimeouts, DomainTask, RunInput
from urmp_contracts.envelopes import Role
from urmp_contracts.human import RoleGrants
from urmp_control.discovery import Candidate, domain_candidates
from urmp_control.gateway_client import GatewayToolFailedError
from urmp_control.llm.types import JsonObject
from urmp_control.probes import MODE_PROBE, probe_caller, probe_counts

pytestmark = pytest.mark.unit

# The volume probes (doc 10, 7.1; ADR-044): one read per candidate whose skill declares a probe.
RUN = RunInput(
    tenant="contoso-poc",
    run_id="run_0007",
    scopes=({"project": "alpha"}, {"project": "beta"}),
    timeouts=ActivityTimeouts(attempt_seconds=600, total_seconds=3600),
    started_by="user:starter-1",
    roles=RoleGrants(),
    reminder_seconds=60,
)
CANDIDATES, _ = domain_candidates(
    PACK, DomainTask(domain=Domain.CODE, order=1, skills=(REPO_SKILL.ref,)), RUN
)
ALPHA, BETA = CANDIDATES


def ok(data: JsonObject) -> JsonObject:
    return {"status": "ok", "data": data, "ledger_id": "1"}


def refused(code: str, retryable: bool) -> JsonObject:
    error: JsonObject = {"code": code, "message": "no", "retryable": retryable}
    return {"status": "error", "error": error, "ledger_id": "1"}


class Answers:
    def __init__(self, by_project: dict[str, JsonObject]) -> None:
        self.by_project = by_project
        self.calls: list[tuple[str, JsonObject]] = []

    async def call(self, name: str, arguments: JsonObject) -> JsonObject:
        self.calls.append((name, arguments))
        project = arguments["project"]
        assert isinstance(project, str)
        return self.by_project[project]


def test_probes_run_as_a_read_only_service() -> None:
    caller = probe_caller("contoso-poc", "run_0007")
    assert (caller.principal, caller.role) == (MODE_PROBE, Role.READ)


async def test_each_candidate_is_probed_with_its_scope() -> None:
    tools = Answers({"alpha": ok({"items": [{}, {}]}), "beta": ok({"items": []})})
    counts = await probe_counts(tools, CANDIDATES)
    assert counts == {ALPHA.invocation_id: 2, BETA.invocation_id: 0}
    assert tools.calls == [
        ("ado.git.list_repos", {"project": "alpha"}),
        ("ado.git.list_repos", {"project": "beta"}),
    ]


async def test_an_answer_moved_to_an_artifact_is_counted_from_its_handle() -> None:
    handle: JsonObject = {
        "artifact": {},
        "count": 412,
        "item_schema": "ado.git.list_repos#/output/items",
        "sample": [],
    }
    tools = Answers({"alpha": {"status": "ok", "artifact": handle, "ledger_id": "1"}})
    assert await probe_counts(tools, [ALPHA]) == {ALPHA.invocation_id: 412}


async def test_a_handle_for_another_list_gives_no_count() -> None:
    handle: JsonObject = {"artifact": {}, "count": 412, "item_schema": "other#/output/items"}
    tools = Answers({"alpha": {"status": "ok", "artifact": handle, "ledger_id": "1"}})
    assert await probe_counts(tools, [ALPHA]) == {ALPHA.invocation_id: None}


async def test_a_refused_probe_leaves_the_count_unknown() -> None:
    tools = Answers({"alpha": refused("SCOPE_DENIED", retryable=False)})
    assert await probe_counts(tools, [ALPHA]) == {ALPHA.invocation_id: None}


async def test_a_retryable_error_is_raised_for_the_activity_to_retry() -> None:
    tools = Answers({"alpha": refused("PROVIDER_5XX", retryable=True)})
    with pytest.raises(GatewayToolFailedError):
        await probe_counts(tools, [ALPHA])


async def test_a_skill_without_a_probe_is_not_probed() -> None:
    unprobed = replace(
        REPO_SKILL, front_matter=REPO_SKILL.front_matter.model_copy(update={"volume": None})
    )
    tools = Answers({})
    candidate = Candidate(unprobed, ALPHA.scope, ALPHA.invocation_id)
    assert await probe_counts(tools, [candidate]) == {ALPHA.invocation_id: None}
    assert tools.calls == []
