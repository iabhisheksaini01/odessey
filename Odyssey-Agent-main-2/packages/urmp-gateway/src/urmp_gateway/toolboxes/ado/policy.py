from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import Role
from urmp_contracts.tools.ado import (
    PolicyConfiguration,
    PolicyConfigurations,
    PolicyReviewer,
    PolicyReviewers,
    PolicyType,
    PolicyTypeArgs,
    ProjectArgs,
)

from urmp_gateway.pipeline.scope import Scope
from urmp_gateway.registry import ToolContext, tool
from urmp_gateway.toolboxes.ado.base import (
    API_7_1,
    get_object,
    identity_id,
    list_values,
    segment,
    untrusted,
)
from urmp_gateway.toolboxes.ado.identities import principal_of, read_identities
from urmp_gateway.toolboxes.records import json_object, provider_record


def project_scope(args: ProjectArgs | PolicyTypeArgs) -> Scope:
    return Scope(provider="ado", project=args.project)


# A reviewer policy's "message" is text a person typed; everything else in settings is
# configuration.
def _settings(raw: JsonValue, policy_id: JsonValue, what: str) -> dict[str, JsonValue]:
    settings = dict(json_object(raw, what))
    if "message" in settings:
        settings["message"] = untrusted(settings["message"], f"ado:policy/{policy_id}#message")
    return settings


def _configuration_record(raw: dict[str, JsonValue], what: str) -> PolicyConfiguration:
    policy_type = json_object(raw.get("type"), what)
    return provider_record(
        PolicyConfiguration,
        {
            "id": raw.get("id"),
            "revision": raw.get("revision"),
            "type_id": policy_type.get("id"),
            "type_name": policy_type.get("displayName"),
            "is_enabled": raw.get("isEnabled"),
            "is_blocking": raw.get("isBlocking"),
            "is_deleted": raw.get("isDeleted"),
            "is_enterprise_managed": raw.get("isEnterpriseManaged"),
            "created_by_id": identity_id(raw.get("createdBy")),
            "created_date": raw.get("createdDate"),
            "settings": _settings(raw.get("settings"), raw.get("id"), what),
        },
        what,
    )


# Project-wide policies have repositoryId null in their scope; they are listed here too
# (Appendix B).
async def list_configurations_fn(ctx: ToolContext, args: ProjectArgs) -> PolicyConfigurations:
    path = f"/{segment(args.project)}/_apis/policy/configurations"
    raw = await list_values(ctx, path, API_7_1)
    return PolicyConfigurations(items=tuple(_configuration_record(item, path) for item in raw))


async def get_type_fn(ctx: ToolContext, args: PolicyTypeArgs) -> PolicyType:
    path = f"/{segment(args.project)}/_apis/policy/types/{args.type_id}"
    raw = await get_object(ctx, path, API_7_1)
    return provider_record(
        PolicyType,
        {
            "id": raw.get("id"),
            "display_name": raw.get("displayName"),
            "description": raw.get("description"),
        },
        path,
    )


def _reviewer_ids(policies: list[dict[str, JsonValue]], what: str) -> list[str]:
    found: dict[str, None] = {}
    for policy in policies:
        settings = json_object(policy.get("settings"), what)
        ids = settings.get("requiredReviewerIds")
        for reviewer in ids if isinstance(ids, list) else []:
            if isinstance(reviewer, str):
                found.setdefault(reviewer.lower(), None)
    return list(found)


# The reviewers every required-reviewer policy of the project names (code.repo-policy).
async def list_reviewers_fn(ctx: ToolContext, args: ProjectArgs) -> PolicyReviewers:
    path = f"/{segment(args.project)}/_apis/policy/configurations"
    ids = _reviewer_ids(await list_values(ctx, path, API_7_1), path)
    reviewers: list[PolicyReviewer] = []
    for raw in await read_identities(ctx, "identityIds", ids):
        kind, scope, source_id = await principal_of(ctx, raw)
        values = {"id": raw.get("id"), "kind": kind, "scope": scope, "source_id": source_id}
        reviewers.append(provider_record(PolicyReviewer, values, "/_apis/identities"))
    return PolicyReviewers(items=tuple(reviewers))


list_configurations = tool(
    name="ado.policy.list_configurations",
    description=(
        "Lists the policy configurations of a project with their type, the enabled, blocking"
        " and deleted flags, and the settings, which hold the scopes."
    ),
    domain=Domain.CODE,
    role=Role.READ,
    input_model=ProjectArgs,
    output_model=PolicyConfigurations,
    endpoint_class="ado.rest.read",
    scope=project_scope,
)(list_configurations_fn)

get_type = tool(
    name="ado.policy.get_type",
    description="Gets one policy type by id: its display name and description.",
    domain=Domain.CODE,
    role=Role.READ,
    input_model=PolicyTypeArgs,
    output_model=PolicyType,
    endpoint_class="ado.rest.read",
    scope=project_scope,
)(get_type_fn)

list_reviewers = tool(
    name="ado.policy.list_reviewers",
    description=(
        "Lists the reviewers the project's required-reviewer policies name, each as a user or"
        " group with the scope and origin id its own record uses. No names or mail addresses."
    ),
    domain=Domain.CODE,
    role=Role.READ,
    input_model=ProjectArgs,
    output_model=PolicyReviewers,
    endpoint_class="ado.rest.read",
    scope=project_scope,
)(list_reviewers_fn)
