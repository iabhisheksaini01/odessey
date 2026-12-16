import json
import os
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from gateway_fakes import StaticSource, caller
from mapping_harness import Org
from pydantic import JsonValue
from record_ado_fixtures import read_env
from urmp_contracts.base import ContractModel
from urmp_contracts.envelopes import ToolErrorCode
from urmp_contracts.tools.ado import PolicyConfigurations, Projects, Refs, Repositories, Wikis
from urmp_control.engines.mapping.engine import Outcome
from urmp_gateway.errors import GatewayError
from urmp_gateway.pipeline.creds import CredentialBroker, CredentialPurpose
from urmp_gateway.pipeline.rates import RATE_LIMITS, InMemoryBudgetStore, RateLimiter
from urmp_gateway.registry import ToolContext, ToolRegistry
from urmp_gateway.toolboxes.ado import ADO_TOOLS
from urmp_gateway.toolboxes.http import AdoDialect, ProviderHttp

# Checks the read tools against the inventory poc-seed/99-inventory.sh took of the seeded org.
# Both files stay where the user keeps them (git-ignored, real names); nothing is copied here.
ENV_FILE = os.environ.get("URMP_LIVE_ADO_ENV", "")
GOLDEN_FILE = os.environ.get("URMP_LIVE_GOLDEN", "")
pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        not (ENV_FILE and GOLDEN_FILE), reason="set URMP_LIVE_ADO_ENV and URMP_LIVE_GOLDEN"
    ),
]
REGISTRY = ToolRegistry.from_specs(ADO_TOOLS)
SERVICE = caller(principal="service:discovery", skill=None, tool_allowlist_hash=None)


def now() -> datetime:
    return datetime.now(UTC)


async def call(tool: str, **args: str) -> ContractModel:
    env = read_env(Path(ENV_FILE))
    source = StaticSource(CredentialPurpose.ADO_API, env["AZURE_DEVOPS_EXT_PAT"])
    broker = CredentialBroker({CredentialPurpose.ADO_API: source}, now)
    limiter = RateLimiter(RATE_LIMITS, InMemoryBudgetStore(), now)
    spec = REGISTRY.get(tool)
    assert spec is not None
    async with httpx.AsyncClient(timeout=30) as http:
        client = ProviderHttp(AdoDialect(env["ORG_NAME"]), http, broker, limiter, now)
        ctx = ToolContext(
            caller=SERVICE,
            tool=spec.name,
            endpoint_class=spec.endpoint_class,
            clients={"ado": client},
        )
        return await spec.fn(ctx, spec.input_model.model_validate(args))


@pytest.fixture
def inventory() -> dict[str, Any]:
    projects: dict[str, Any] = json.loads(Path(GOLDEN_FILE).read_text("utf-8"))["projects"]
    return projects


async def test_projects_match_the_inventory(inventory: dict[str, Any]) -> None:
    projects = await call("ado.core.list_projects")
    assert isinstance(projects, Projects)
    assert sorted(p.name for p in projects.items) == sorted(inventory)


async def test_repositories_match_the_inventory(inventory: dict[str, Any]) -> None:
    for project, recorded in inventory.items():
        repos = await call("ado.git.list_repos", project=project)
        assert isinstance(repos, Repositories)
        names = {r.name for r in repos.items}
        expected = {r["name"] for r in recorded["repos"]}
        # The inventory used az repos list, which leaves out the hidden wiki repos.
        assert expected <= names, project
        assert all(name.endswith(".wiki") for name in names - expected), project


async def test_branch_and_tag_counts_match_the_inventory(inventory: dict[str, Any]) -> None:
    for project, recorded in inventory.items():
        await _check_ref_counts(project, recorded["repos"])


async def _check_ref_counts(project: str, inventory_repos: list[dict[str, Any]]) -> None:
    repos = await call("ado.git.list_repos", project=project)
    assert isinstance(repos, Repositories)
    disabled = {r.name for r in repos.items if r.is_disabled}
    for golden in inventory_repos:
        if golden["name"] in disabled:
            with pytest.raises(GatewayError) as caught:
                await call("ado.git.list_refs", project=project, repository=golden["name"])
            assert caught.value.code is ToolErrorCode.UNREADABLE
            continue
        refs = await call("ado.git.list_refs", project=project, repository=golden["name"])
        assert isinstance(refs, Refs)
        names = [r.name for r in refs.items]
        counts = (
            sum(n.startswith("refs/heads/") for n in names),
            sum(n.startswith("refs/tags/") for n in names),
        )
        assert counts == (golden["branches"], golden["tags"]), golden["name"]


def _scope(settings: dict[str, JsonValue]) -> tuple[JsonValue, JsonValue]:
    scopes = settings.get("scope")
    first = scopes[0] if isinstance(scopes, list) and scopes else None
    if not isinstance(first, dict):
        return "project-wide", "*"
    return first.get("repositoryId") or "project-wide", first.get("refName") or "*"


async def test_policies_match_the_inventory(inventory: dict[str, Any]) -> None:
    for project, recorded in inventory.items():
        policies = await call("ado.policy.list_configurations", project=project)
        assert isinstance(policies, PolicyConfigurations)
        found = Counter((p.type_name, p.is_blocking, *_scope(p.settings)) for p in policies.items)
        expected = Counter(
            (g["type"], g["blocking"], g["repo"], g["ref"]) for g in recorded["policies"]
        )
        assert found == expected, project


async def test_wikis_match_the_inventory(inventory: dict[str, Any]) -> None:
    for project, recorded in inventory.items():
        wikis = await call("ado.wiki.list_wikis", project=project)
        assert isinstance(wikis, Wikis)
        found = Counter((w.name, w.type) for w in wikis.items)
        assert found == Counter((g["name"], g["type"]) for g in recorded["wikis"]), project


# The mapping pack over the live org: every policy and scope gets an outcome and none fail.
async def test_every_live_policy_maps_or_goes_to_the_agent(inventory: dict[str, Any]) -> None:
    repos, wikis, policies = [], [], []
    for project in inventory:
        listed = await call("ado.git.list_repos", project=project)
        found = await call("ado.wiki.list_wikis", project=project)
        configured = await call("ado.policy.list_configurations", project=project)
        assert isinstance(listed, Repositories)
        assert isinstance(found, Wikis)
        assert isinstance(configured, PolicyConfigurations)
        repos += [(project, r.model_dump(mode="json")) for r in listed.items]
        wikis += [(project, w.model_dump(mode="json")) for w in found.items]
        policies += [(project, p.model_dump(mode="json")) for p in configured.items]
    results = list(Org(repos, wikis, policies).policy_results())
    assert len(results) == sum(len(p["settings"]["scope"]) for _, p in policies)
    failed = [(p["type_name"], r.reason) for p, _, r in results if r.outcome is Outcome.FAILED]
    assert failed == []
