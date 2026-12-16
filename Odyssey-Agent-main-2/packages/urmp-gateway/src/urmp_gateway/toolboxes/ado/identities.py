from collections.abc import Sequence
from typing import Literal

from pydantic import JsonValue

from urmp_gateway.registry import ToolContext
from urmp_gateway.toolboxes.ado.base import API_7_1, list_values, segment
from urmp_gateway.toolboxes.ado.graph import GRAPH_API, SUBJECT_KINDS, VSSPS
from urmp_gateway.toolboxes.records import json_object

# Resolves ADO identities, which policies and ACLs name by identity id or identity descriptor, to
# the record their own skill extracts (ADR-047, ADR-048): a user by its identity provider and
# origin id (identity.user), a project group by its project id and origin id (identity.group).
# Nothing personal leaves this module: the identities API also returns mail, account and alias.
IDENTITY_BATCH = 50
PROJECT_DOMAIN = "vstfs:///Classification/TeamProject/"
# A group outside every project (Project Collection Administrators and the like).
ORG_SCOPE = "org"
# A build or service identity: no skill extracts it yet.
SERVICE_SCOPE = "service"
# An identity ADO no longer resolves, such as one removed from the directory.
UNRESOLVED_SCOPE = "unresolved"

Kind = Literal["identity", "group", "other"]
KINDS: dict[str, Kind] = {"user": "identity", "group": "group", "service": "identity"}


async def read_identities(
    ctx: ToolContext, by: Literal["identityIds", "descriptors"], keys: Sequence[str]
) -> list[dict[str, JsonValue]]:
    found: list[dict[str, JsonValue]] = []
    for start in range(0, len(keys), IDENTITY_BATCH):
        params = {**API_7_1, by: ",".join(keys[start : start + IDENTITY_BATCH])}
        found += await list_values(ctx, "/_apis/identities", params, host=VSSPS)
    return found


async def _subject(ctx: ToolContext, descriptor: str, kind: Kind) -> dict[str, JsonValue]:
    path = f"/_apis/graph/{'users' if kind == 'identity' else 'groups'}/{segment(descriptor)}"
    return json_object((await ctx.ado.get(path, host=VSSPS, params=GRAPH_API)).json(), path)


def _group_scope(subject: dict[str, JsonValue]) -> str:
    domain = subject.get("domain")
    if isinstance(domain, str) and domain.startswith(PROJECT_DOMAIN):
        return domain.removeprefix(PROJECT_DOMAIN)
    return ORG_SCOPE


# (kind, scope, source_id) of one identity, as the identity skills build their ids.
async def principal_of(ctx: ToolContext, identity: dict[str, JsonValue]) -> tuple[Kind, str, str]:
    descriptor = identity.get("subjectDescriptor")
    identity_id = str(identity.get("id") or "")
    if not isinstance(descriptor, str) or "." not in descriptor:
        return "identity", UNRESOLVED_SCOPE, identity_id
    subject_kind = SUBJECT_KINDS.get(descriptor.partition(".")[0], "other")
    kind = KINDS.get(subject_kind, "other")
    if subject_kind == "service":
        return kind, SERVICE_SCOPE, identity_id
    if kind == "other":
        return kind, UNRESOLVED_SCOPE, identity_id
    subject = await _subject(ctx, descriptor, kind)
    scope = str(subject.get("origin")) if kind == "identity" else _group_scope(subject)
    return kind, scope, str(subject.get("originId"))


# (kind, scope, source_id) of a Graph subject descriptor, as group memberships name members
# (ADR-054). A service identity has no record a skill extracts and comes back as other.
async def principal_of_subject(ctx: ToolContext, descriptor: str) -> tuple[Kind, str, str]:
    subject_kind = SUBJECT_KINDS.get(descriptor.partition(".")[0], "other")
    kind = KINDS.get(subject_kind, "other")
    if subject_kind == "service" or kind == "other":
        return "other", UNRESOLVED_SCOPE, descriptor.partition(".")[0]
    subject = await _subject(ctx, descriptor, kind)
    scope = str(subject.get("origin")) if kind == "identity" else _group_scope(subject)
    return kind, scope, str(subject.get("originId"))


def group_principal(group: dict[str, JsonValue]) -> tuple[str, str]:
    return _group_scope(group), str(group.get("originId"))
