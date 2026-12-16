from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from discovery_fakes import DOMAINS, FOUNDATION, REGIONS, NoArtifacts
from extraction_rig import PACK, REPO_SKILL
from gateway_fakes import SIGNING_KEY
from langgraph.checkpoint.memory import InMemorySaver
from llm_fakes import Scripted
from llm_fakes import gateway as llm_gateway
from mcp_helpers import BASE
from psycopg_pool import AsyncConnectionPool
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment
from urmp_contracts.discovery import (
    ActivityTimeouts,
    DiscoverDomainInput,
    DomainTask,
    EntityInvocation,
    RunInput,
    invocation_id,
)
from urmp_contracts.errors import StoreUnavailableError
from urmp_contracts.human import RoleGrants
from urmp_contracts.runs import RunStatusChange
from urmp_contracts.settings import AgentLimits
from urmp_control.gateway_client import GatewaySessions
from urmp_control.storage.entities import PostgresEntityStore
from urmp_control.storage.execution import PostgresExecutionStore
from urmp_control.storage.rules import PostgresRuleStore
from urmp_control.storage.runs import PostgresRunStore
from urmp_control.temporal.activities import DiscoveryActivities, DiscoveryDeps, RuleLibrary

pytestmark = pytest.mark.unit

# The checks every discovery activity makes before it touches a store or the gateway: the run
# is for this worker's tenant and was planned on this worker's skill pack (ADR-035). The pool is
# never opened, so a check that let a call through would fail on it.
TENANT = "contoso-poc"
SOURCE = REPO_SKILL.front_matter.provider
TIMEOUTS = ActivityTimeouts(attempt_seconds=60, total_seconds=120)
RUN = RunInput(
    tenant=TENANT,
    run_id="run_0007",
    scopes=({"project": "a"},),
    timeouts=TIMEOUTS,
    started_by="user:starter-1",
    roles=RoleGrants(),
    reminder_seconds=60,
)
TASK = DomainTask(domain=REPO_SKILL.front_matter.domain, order=1, skills=(REPO_SKILL.ref,))


class BrokenStore(PostgresEntityStore):
    def __init__(self, error: Exception) -> None:
        self.error = error

    async def find_set(self, tenant: str, run_id: str, invocation: str) -> Any:
        raise self.error


def activities(entities: PostgresEntityStore | None = None) -> DiscoveryActivities:
    sessions = GatewaySessions(
        f"{BASE}/mcp",
        SIGNING_KEY,
        ttl_seconds=60,
        clock=lambda: datetime.now(UTC),
        timeout=httpx2.Timeout(1.0),
    )
    unopened: Any = AsyncConnectionPool("", open=False)
    return DiscoveryActivities(
        DiscoveryDeps(
            tenant=TENANT,
            source_provider=SOURCE,
            pack=PACK,
            sessions=sessions,
            llm=llm_gateway(Scripted()),
            checkpointer=InMemorySaver(),
            entities=entities or PostgresEntityStore(unopened),
            limits=AgentLimits(),
            runs=PostgresRunStore(unopened),
            source="azure-devops:contoso-source",
            target="github:contoso-target",
            regions=REGIONS,
            target_emu=False,
            foundation=FOUNDATION,
            artifacts=NoArtifacts(),
            domains=DOMAINS,
            rules=RuleLibrary(PostgresRuleStore(unopened), "azure-devops->github"),
            execution=PostgresExecutionStore(unopened),
        )
    )


def invocation(**changes: Any) -> EntityInvocation:
    scope = {"project": "a"}
    base: dict[str, Any] = {
        "tenant": TENANT,
        "run_id": "run_0007",
        "pack": PACK.ref,
        "skill": REPO_SKILL.ref,
        "mode": "deterministic",
        "scope": scope,
        "invocation_id": invocation_id(REPO_SKILL.ref, scope),
    }
    return EntityInvocation.model_validate({**base, **changes})


async def refused(call: Any, *args: Any) -> ApplicationError:
    with pytest.raises(ApplicationError) as caught:
        await ActivityEnvironment().run(call, *args)
    assert (caught.value.type, caught.value.non_retryable) == ("CONFIG_INVALID", True)
    return caught.value


async def test_run_for_another_tenant_is_not_recorded() -> None:
    await refused(activities().record_run, RUN.model_copy(update={"tenant": "fabrikam"}))


async def test_status_of_a_run_for_another_tenant_is_refused() -> None:
    change = RunStatusChange(tenant="fabrikam", run_id="run_0007", status="completed")
    await refused(activities().set_run_status, change)


async def test_run_for_another_tenant_is_refused() -> None:
    error = await refused(activities().plan_domains, RUN.model_copy(update={"tenant": "fabrikam"}))
    assert "fabrikam" in error.message


async def test_domain_planned_on_another_pack_is_refused() -> None:
    task = DiscoverDomainInput(run=RUN, pack="urmp-skills@9.9.9", task=TASK)
    error = await refused(activities().plan_domain, task)
    assert "urmp-skills@9.9.9" in error.message


async def test_invocation_planned_on_another_pack_is_refused() -> None:
    await refused(activities().extract_entity, invocation(pack="urmp-skills@9.9.9"))


async def test_invocation_for_another_tenant_is_refused() -> None:
    await refused(activities().extract_entity, invocation(tenant="fabrikam"))


def at_attempt(attempt: int) -> ActivityEnvironment:
    env = ActivityEnvironment()
    env.info = replace(env.info, attempt=attempt)
    return env


# Doc 10, 5.2 "network": an outage of the control plane's own database retries like a network
# error, 2s doubling, and ends on the sixth attempt (ADR-036).
async def test_store_outage_is_retried_then_ends_on_the_sixth_attempt() -> None:
    acts = activities(BrokenStore(StoreUnavailableError("entity_sets: PoolTimeout")))
    with pytest.raises(ApplicationError) as first:
        await at_attempt(1).run(acts.extract_entity, invocation())
    assert (first.value.type, first.value.non_retryable) == ("STORE_UNAVAILABLE", False)
    assert first.value.next_retry_delay == timedelta(seconds=2)
    with pytest.raises(ApplicationError) as last:
        await at_attempt(6).run(acts.extract_entity, invocation())
    assert last.value.non_retryable


async def test_unexpected_exception_is_named_by_type_only() -> None:
    acts = activities(BrokenStore(RuntimeError("host=db.internal password=hunter2")))
    with pytest.raises(ApplicationError) as caught:
        await at_attempt(1).run(acts.extract_entity, invocation())
    assert (caught.value.type, caught.value.message) == ("INTERNAL", "RuntimeError")
    assert "hunter2" not in str(caught.value.details)
