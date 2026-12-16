import json
from typing import Any

import httpx
import pytest
from ado_replay import SERVICE
from github_replay import NEW_ORG, ORG, fixture, github_client, replayed
from pydantic import ValidationError
from urmp_contracts.base import ContractModel
from urmp_contracts.envelopes import Role, WouldAction, WouldResult, request_body_hash
from urmp_contracts.tools.github import (
    CustomProperty,
    CustomPropertyRef,
    OrgBaseline,
    OrgNameArgs,
)
from urmp_gateway.errors import GatewayError
from urmp_gateway.registry import ToolContext, ToolRegistry
from urmp_gateway.toolboxes.github import GITHUB_TOOLS

pytestmark = pytest.mark.unit

# The target foundation tools (doc 10, 6.3; ADR-043): the org baseline and the org custom
# properties, each a read plus a write with a dry-run planner and a read-back.
REGISTRY = ToolRegistry.from_specs(GITHUB_TOOLS)
BASELINE = OrgBaseline(
    org=ORG, default_repository_permission="none", members_can_create_repositories=False
)
PROJECT = CustomProperty(
    org=ORG,
    property_name="ado_project",
    value_type="single_select",
    required=False,
    default_value=None,
    description="Azure DevOps project the repository came from",
    allowed_values=("Checkout", "Payments"),
    values_editable_by="org_actors",
)
PROPERTY_PATH = f"/orgs/{ORG}/properties/schema/ado_project"


def property_body(prop: CustomProperty, **changes: Any) -> dict[str, Any]:
    body = {
        "property_name": prop.property_name,
        "url": f"https://api.github.com{PROPERTY_PATH}",
        "source_type": "organization",
        "value_type": prop.value_type,
        "required": prop.required,
        "default_value": prop.default_value,
        "description": prop.description,
        "allowed_values": list(prop.allowed_values) if prop.allowed_values else None,
        "values_editable_by": prop.values_editable_by,
        "regex": None,
        "require_explicit_values": False,
    }
    return {**body, **changes}


# Answers by method and path; records every request.
class Org:
    def __init__(self, routes: dict[tuple[str, str], httpx.Response]) -> None:
        self.routes = routes
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = (request.method, request.url.raw_path.decode().split("?")[0])
        if key not in self.routes:
            raise AssertionError(f"unexpected request {key}")
        return self.routes[key]

    def sent(self, method: str) -> Any:
        (request,) = [r for r in self.requests if r.method == method]
        return json.loads(request.content)


def org_body(**changes: Any) -> dict[str, Any]:
    body: dict[str, Any] = fixture("get_org")["body"]
    return {**body, **NEW_ORG, **changes}


def ctx(org: Org, tool: str) -> ToolContext:
    spec = REGISTRY.get(tool)
    assert spec is not None
    return ToolContext(
        caller=SERVICE,
        tool=spec.name,
        endpoint_class=spec.endpoint_class,
        clients={"github": github_client(org)},
    )


async def run(org: Org, tool: str, args: ContractModel) -> ContractModel:
    spec = REGISTRY.get(tool)
    assert spec is not None
    return await spec.fn(ctx(org, tool), args)


async def plan(org: Org, tool: str, args: ContractModel) -> WouldResult:
    spec = REGISTRY.get(tool)
    assert spec is not None
    assert spec.dry_run is not None
    return await spec.dry_run(ctx(org, tool), args)


class TestRegistry:
    def test_each_write_has_a_read_back_of_its_own_shape(self) -> None:
        pairs = {
            "github.orgs.update_baseline": "github.orgs.get_baseline",
            "github.custom_properties.put": "github.custom_properties.get",
        }
        for write, read in pairs.items():
            spec = REGISTRY.get(write)
            assert spec is not None
            assert (spec.role, spec.read_back, spec.endpoint_class) == (
                Role.EXECUTE,
                read,
                "github.rest.write",
            )

    def test_the_natural_keys_fit_the_reads(self) -> None:
        baseline = REGISTRY.get("github.orgs.update_baseline")
        prop = REGISTRY.get("github.custom_properties.put")
        assert baseline is not None
        assert baseline.natural_key is not None
        assert prop is not None
        assert prop.natural_key is not None
        assert baseline.natural_key(BASELINE) == (ORG,)
        assert prop.natural_key(PROJECT) == (ORG, "ado_project")


class TestBaseline:
    async def test_the_read_gives_the_two_settings(self) -> None:
        org = Org({("GET", f"/orgs/{ORG}"): replayed("get_org", org_body())})
        found = await run(org, "github.orgs.get_baseline", OrgNameArgs(org=ORG))
        assert found == OrgBaseline(
            org=ORG, default_repository_permission="read", members_can_create_repositories=True
        )

    async def test_a_different_baseline_is_planned_as_an_update_of_what_differs(self) -> None:
        org = Org({("GET", f"/orgs/{ORG}"): replayed("get_org", org_body())})
        planned = await plan(org, "github.orgs.update_baseline", BASELINE)
        assert planned.would is WouldAction.UPDATE
        assert planned.diff is not None
        assert {(c.path, c.current, c.proposed) for c in planned.diff} == {
            ("default_repository_permission", "read", "none"),
            ("members_can_create_repositories", True, False),
        }
        assert planned.request_preview is not None
        assert (planned.request_preview.method, planned.request_preview.path) == (
            "PATCH",
            f"/orgs/{ORG}",
        )

    async def test_the_same_baseline_is_planned_as_nothing_to_do(self) -> None:
        current = org_body(
            default_repository_permission="none", members_can_create_repositories=False
        )
        org = Org({("GET", f"/orgs/{ORG}"): replayed("get_org", current)})
        planned = await plan(org, "github.orgs.update_baseline", BASELINE)
        assert (planned.would, planned.request_preview) == (WouldAction.NOOP, None)

    async def test_the_update_sends_what_the_plan_hashed(self) -> None:
        after = org_body(
            default_repository_permission="none", members_can_create_repositories=False
        )
        org = Org(
            {
                ("GET", f"/orgs/{ORG}"): replayed("get_org", org_body()),
                ("PATCH", f"/orgs/{ORG}"): replayed("get_org", after),
            }
        )
        planned = await plan(org, "github.orgs.update_baseline", BASELINE)
        written = await run(org, "github.orgs.update_baseline", BASELINE)
        assert written == BASELINE
        sent = org.sent("PATCH")
        assert sent == {
            "default_repository_permission": "none",
            "members_can_create_repositories": False,
        }
        assert planned.request_preview is not None
        assert planned.request_preview.body_hash == request_body_hash(sent)


class TestCustomProperty:
    async def test_a_missing_property_is_not_found(self) -> None:
        org = Org({("GET", PROPERTY_PATH): replayed("property_missing")})
        ref = CustomPropertyRef(org=ORG, property_name="ado_project")
        with pytest.raises(GatewayError) as caught:
            await run(org, "github.custom_properties.get", ref)
        assert caught.value.code == "NOT_FOUND"

    async def test_the_read_gives_the_definition(self) -> None:
        org = Org({("GET", PROPERTY_PATH): httpx.Response(200, json=property_body(PROJECT))})
        ref = CustomPropertyRef(org=ORG, property_name="ado_project")
        assert await run(org, "github.custom_properties.get", ref) == PROJECT

    # Recorded from the POC org after the foundation wrote it: GitHub leaves out a null default
    # and a string property's allowed values.
    async def test_the_recorded_definitions_read_as_the_foundation_wrote_them(self) -> None:
        for item in fixture("properties_schema")["body"]:
            path = f"/orgs/{ORG}/properties/schema/{item['property_name']}"
            org = Org({("GET", path): httpx.Response(200, json=item)})
            ref = CustomPropertyRef(org=ORG, property_name=item["property_name"])
            found = await run(org, "github.custom_properties.get", ref)
            assert isinstance(found, CustomProperty)
            assert (found.required, found.default_value, found.values_editable_by) == (
                False,
                None,
                "org_actors",
            )

    async def test_a_missing_property_is_planned_as_a_create(self) -> None:
        org = Org({("GET", PROPERTY_PATH): replayed("property_missing")})
        planned = await plan(org, "github.custom_properties.put", PROJECT)
        assert (planned.would, planned.current) == (WouldAction.CREATE, None)
        assert planned.request_preview is not None
        assert (planned.request_preview.method, planned.request_preview.path) == (
            "PUT",
            PROPERTY_PATH,
        )

    async def test_a_new_allowed_value_is_planned_as_an_update(self) -> None:
        older = property_body(PROJECT, allowed_values=["Payments"])
        org = Org({("GET", PROPERTY_PATH): httpx.Response(200, json=older)})
        planned = await plan(org, "github.custom_properties.put", PROJECT)
        assert planned.would is WouldAction.UPDATE
        assert planned.diff is not None
        assert [(c.path, c.current, c.proposed) for c in planned.diff] == [
            ("allowed_values", ["Payments"], ["Checkout", "Payments"])
        ]

    async def test_the_same_definition_is_planned_as_nothing_to_do(self) -> None:
        org = Org({("GET", PROPERTY_PATH): httpx.Response(200, json=property_body(PROJECT))})
        planned = await plan(org, "github.custom_properties.put", PROJECT)
        assert planned.would is WouldAction.NOOP

    async def test_the_put_sends_the_whole_definition_the_plan_hashed(self) -> None:
        org = Org(
            {
                ("GET", PROPERTY_PATH): replayed("property_missing"),
                ("PUT", PROPERTY_PATH): httpx.Response(200, json=property_body(PROJECT)),
            }
        )
        planned = await plan(org, "github.custom_properties.put", PROJECT)
        assert await run(org, "github.custom_properties.put", PROJECT) == PROJECT
        sent = org.sent("PUT")
        assert sent == {
            "value_type": "single_select",
            "required": False,
            "default_value": None,
            "description": "Azure DevOps project the repository came from",
            "allowed_values": ["Checkout", "Payments"],
            "values_editable_by": "org_actors",
        }
        assert planned.request_preview is not None
        assert planned.request_preview.body_hash == request_body_hash(sent)


class TestPropertyContract:
    @pytest.mark.parametrize("name", ["ado project", "", "x" * 76, "a/b"])
    def test_a_name_github_refuses_is_refused(self, name: str) -> None:
        with pytest.raises(ValidationError):
            CustomPropertyRef(org=ORG, property_name=name)

    @pytest.mark.parametrize("value", ['say "hi"', "", "x" * 76, "tab\there"])
    def test_an_allowed_value_github_refuses_is_refused(self, value: str) -> None:
        with pytest.raises(ValidationError):
            PROJECT.model_validate({**PROJECT.model_dump(), "allowed_values": (value,)})

    def test_more_than_200_allowed_values_are_refused(self) -> None:
        values = tuple(f"p{n}" for n in range(201))
        with pytest.raises(ValidationError):
            PROJECT.model_validate({**PROJECT.model_dump(), "allowed_values": values})

    def test_allowed_values_go_with_select_types_only(self) -> None:
        with pytest.raises(ValidationError):
            PROJECT.model_validate({**PROJECT.model_dump(), "value_type": "string"})
        with pytest.raises(ValidationError):
            PROJECT.model_validate({**PROJECT.model_dump(), "allowed_values": None})
