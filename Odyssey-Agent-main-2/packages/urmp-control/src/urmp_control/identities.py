from collections.abc import Sequence

from urmp_contracts.envelopes import CallerContext, Role
from urmp_contracts.identity_map import TargetPeople
from urmp_contracts.tools.github import AttestedLogins, OrgMembers, SamlIdentities

from urmp_control.gateway_client import ToolCaller
from urmp_control.llm.types import JsonObject
from urmp_control.reads import read_data

# The target-side reads of identity resolution (doc 10, 8.3; ADR-053), made by a service
# principal: no model sees them. The attested lookup asks only for the run's own addresses.
IDENTITY_READER = "service:identity"
MEMBERS = "github.orgs.list_members"
SAML = "github.orgs.list_saml_identities"
ATTESTED = "identity.attested.lookup"
LOOKUP_BATCH = 1000


def identity_reader(tenant: str, run_id: str) -> CallerContext:
    return CallerContext(
        run_id=run_id,
        tenant=tenant,
        principal=IDENTITY_READER,
        role=Role.READ,
        skill=None,
        tool_allowlist_hash=None,
    )


async def _attested(tools: ToolCaller, org: str, emails: Sequence[str]) -> AttestedLogins:
    if not emails:
        return AttestedLogins(available=False)
    found: list[AttestedLogins] = []
    for start in range(0, len(emails), LOOKUP_BATCH):
        args: JsonObject = {"org": org, "emails": list(emails[start : start + LOOKUP_BATCH])}
        found.append(await read_data(tools, ATTESTED, args, AttestedLogins))
    items = tuple(item for page in found for item in page.items)
    return AttestedLogins(available=found[0].available, items=items)


async def read_target_people(tools: ToolCaller, org: str, emails: Sequence[str]) -> TargetPeople:
    return TargetPeople(
        members=await read_data(tools, MEMBERS, {"org": org}, OrgMembers),
        saml=await read_data(tools, SAML, {"org": org}, SamlIdentities),
        attested=await _attested(tools, org, sorted(set(emails))),
    )
