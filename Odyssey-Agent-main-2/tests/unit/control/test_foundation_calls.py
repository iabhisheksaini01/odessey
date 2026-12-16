from typing import Any

import pytest
from ado_replay import real_now
from gateway_fakes import InProcessSessions, gateway
from github_replay import ORG, GitHubTarget, github_client
from urmp_contracts.foundation import FoundationReport, FoundationSpec
from urmp_contracts.settings import TargetBaseline, TargetProperty
from urmp_control.extraction import ToolRefusedError
from urmp_control.foundation import apply_operation, check_foundation, foundation_caller
from urmp_gateway.pipeline.authz import ApprovedOperation
from urmp_gateway.pipeline.handler import Gateway
from urmp_gateway.pipeline.ledger import InMemoryLedger
from urmp_gateway.toolboxes import GATEWAY_TOOLS

pytestmark = pytest.mark.unit

# The foundation's gateway calls through the real gateway pipeline and tools (doc 10, 6.3;
# ADR-043), against a target org that keeps what is written to it.
TENANT = "contoso-poc"
RUN = "run_0007"
SPEC = FoundationSpec(
    org=ORG,
    baseline=TargetBaseline(),
    custom_properties=(
        TargetProperty(
            name="ado_project",
            value_type="single_select",
            description="Azure DevOps project the repository came from",
            values_from="projects",
        ),
        TargetProperty(name="urmp_managed", value_type="true_false", description="Managed"),
    ),
    sandbox_org="contoso-sandbox",
)
PROJECTS = ("Platform", "Checkout")


def target_gateway(
    target: GitHubTarget, approved: dict[str, dict[str, ApprovedOperation]] | None = None
) -> Gateway:
    return gateway(
        specs=GATEWAY_TOOLS,
        clients={"github": github_client(target, real_now)},
        approved=approved,
        ledger=InMemoryLedger(),
    )


async def check(target: GitHubTarget, spec: FoundationSpec = SPEC) -> FoundationReport:
    sessions = InProcessSessions(target_gateway(target))
    async with sessions.session(foundation_caller(TENANT, RUN)) as tools:
        return await check_foundation(tools, spec, tenant=TENANT, run_id=RUN, projects=PROJECTS)


async def apply(target: GitHubTarget, report: FoundationReport, **overrides: Any) -> None:
    manifest = report.manifest()
    assert manifest is not None
    approved = {
        report.manifest_hash or "": {
            o.operation_id: ApprovedOperation(o.args_sha256) for o in report.operations
        }
    }
    sessions = InProcessSessions(target_gateway(target, approved))
    for operation in report.operations:
        caller = foundation_caller(
            TENANT, RUN, manifest_hash=report.manifest_hash, operation_id=operation.operation_id
        )
        async with sessions.session(caller) as tools:
            await apply_operation(tools, overrides.get(operation.check, operation))


def statuses(report: FoundationReport) -> dict[str, str]:
    return {c.id: c.status for c in report.checks}


async def test_a_new_org_gets_the_baseline_and_every_property_planned() -> None:
    target = GitHubTarget()
    report = await check(target)
    assert statuses(report) == {
        "baseline": "change",
        "property:ado_project": "change",
        "property:urmp_managed": "change",
        "sandbox_org": "missing",
        "gei_user": "missing",
    }
    assert [(o.tool, o.would) for o in report.operations] == [
        ("github.orgs.update_baseline", "update"),
        ("github.custom_properties.put", "create"),
        ("github.custom_properties.put", "create"),
    ]
    assert report.operations[1].args["allowed_values"] == ["Checkout", "Platform"]


async def test_the_check_writes_nothing() -> None:
    target = GitHubTarget()
    await check(target)
    assert target.writes() == []


async def test_after_the_approved_writes_the_check_finds_nothing_to_do() -> None:
    target = GitHubTarget()
    report = await check(target)
    await apply(target, report)
    assert target.writes() == [
        ("PATCH", f"/orgs/{ORG}"),
        ("PUT", f"/orgs/{ORG}/properties/schema/ado_project"),
        ("PUT", f"/orgs/{ORG}/properties/schema/urmp_managed"),
    ]
    again = await check(target)
    assert (again.operations, again.manifest_hash) == ((), None)
    assert statuses(again)["baseline"] == "ok"


async def test_applying_twice_sends_each_write_once() -> None:
    target = GitHubTarget()
    report = await check(target)
    gw = target_gateway(
        target,
        {
            report.manifest_hash or "": {
                o.operation_id: ApprovedOperation(o.args_sha256) for o in report.operations
            }
        },
    )
    sessions = InProcessSessions(gw)
    for _ in range(2):
        for operation in report.operations:
            caller = foundation_caller(
                TENANT, RUN, manifest_hash=report.manifest_hash, operation_id=operation.operation_id
            )
            async with sessions.session(caller) as tools:
                await apply_operation(tools, operation)
    assert len(target.writes()) == 3


async def test_arguments_other_than_the_approved_ones_are_refused() -> None:
    target = GitHubTarget()
    report = await check(target)
    baseline = report.operations[0]
    changed = baseline.model_copy(
        update={"args": {**baseline.args, "default_repository_permission": "admin"}}
    )
    with pytest.raises(ToolRefusedError) as caught:
        await apply(target, report, baseline=changed)
    assert caught.value.tool_error.code == "AUTHZ_DENIED"
    assert target.writes() == []


async def test_a_write_without_an_approved_manifest_is_refused() -> None:
    target = GitHubTarget()
    report = await check(target)
    sessions = InProcessSessions(target_gateway(target))
    operation = report.operations[0]
    caller = foundation_caller(
        TENANT, RUN, manifest_hash=report.manifest_hash, operation_id=operation.operation_id
    )
    async with sessions.session(caller) as tools:
        with pytest.raises(ToolRefusedError) as caught:
            await apply_operation(tools, operation)
    assert caught.value.tool_error.code == "AUTHZ_DENIED"
    assert target.writes() == []


async def test_an_existing_sandbox_org_is_found_but_not_verified() -> None:
    report = await check(GitHubTarget(others=("contoso-sandbox",)))
    assert statuses(report)["sandbox_org"] == "unverified"


async def test_a_property_offering_more_values_is_left_as_it_is() -> None:
    existing = {
        "property_name": "ado_project",
        "value_type": "single_select",
        "required": False,
        "default_value": None,
        "description": "Azure DevOps project the repository came from",
        "allowed_values": ["Platform", "Data", "Checkout"],
        "values_editable_by": "org_actors",
    }
    report = await check(GitHubTarget(properties={"ado_project": existing}))
    assert statuses(report)["property:ado_project"] == "ok"


async def test_a_property_of_another_type_is_a_conflict_and_not_written() -> None:
    existing = {
        "property_name": "ado_project",
        "value_type": "string",
        "required": False,
        "default_value": None,
        "description": "set by hand",
        "allowed_values": None,
        "values_editable_by": None,
    }
    report = await check(GitHubTarget(properties={"ado_project": existing}))
    assert statuses(report)["property:ado_project"] == "conflict"
    assert "property:ado_project" not in {o.check for o in report.operations}


async def test_an_org_outside_the_allow_list_ends_the_check_with_the_gateway_error() -> None:
    spec = SPEC.model_copy(update={"org": "fabrikam-target"})
    with pytest.raises(ToolRefusedError) as caught:
        await check(GitHubTarget("fabrikam-target"), spec)
    assert caught.value.tool_error.code == "SCOPE_DENIED"
