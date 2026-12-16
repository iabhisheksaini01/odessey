from collections.abc import Awaitable, Callable

from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.digest import email_digest
from urmp_contracts.envelopes import ToolErrorCode, WouldResult
from urmp_contracts.tools.github import MannequinClaim, MannequinClaimed, MannequinClaims

from urmp_gateway.errors import GatewayError
from urmp_gateway.jobs import JobProgress
from urmp_gateway.pipeline.scope import Scope
from urmp_gateway.registry import ToolContext, ToolSpec
from urmp_gateway.toolboxes.bulk import action_tools
from urmp_gateway.toolboxes.github.gei import graphql
from urmp_gateway.toolboxes.github.writes import pending, plan_create
from urmp_gateway.toolboxes.http import ProviderSession
from urmp_gateway.toolboxes.records import json_object, unreadable

# Mannequins claimed for their people (doc 10, 12.3 L6; ADR-074), with the GraphQL gh-gei sends,
# under the GEI user's token. GEI makes a mannequin for each person of the source it cannot
# place; the platform finds a person's mannequin by the hash of the source email GitHub keeps
# on it, and invites the person's GitHub account to claim it. A person GEI made no mannequin for
# has nothing to claim. A mannequin someone else claimed is left for a human.
RECLAIM = "bulk.gei.reclaim_mannequin"
MAX_PAGES = 100
MANNEQUINS = (
    "query($org: String!, $after: String) { organization(login: $org) { id"
    " mannequins(first: 100, after: $after) { pageInfo { endCursor hasNextPage }"
    " nodes { id login email claimant { login } } } } }"
)
USER = "query($login: String!) { user(login: $login) { id } }"
INVITE = (
    "mutation($orgId: ID!, $sourceId: ID!, $targetId: ID!) { createAttributionInvitation("
    " input: { ownerId: $orgId, sourceId: $sourceId, targetId: $targetId })"
    " { source { ... on Mannequin { id login } } target { ... on User { id login } } } }"
)


# The person's mannequin, by the hash of its source email: (org id, mannequin id, login,
# claimant), or the org id alone when there is none.
async def _mannequin(
    gei: ProviderSession, org: str, digest: str
) -> tuple[str, tuple[str, str, str | None] | None]:
    what = f"mannequins of {org}"
    after: JsonValue = None
    for _ in range(MAX_PAGES):
        data = await graphql(gei, MANNEQUINS, {"org": org, "after": after}, what)
        found = json_object(data.get("organization"), what)
        org_id, page = found.get("id"), json_object(found.get("mannequins"), what)
        if not isinstance(org_id, str):
            raise unreadable(what, "the organization has no id")
        nodes = page.get("nodes")
        for raw in nodes if isinstance(nodes, list) else []:
            node = json_object(raw, what)
            email = node.get("email")
            if isinstance(email, str) and email_digest(email) == digest:
                claimant = node.get("claimant")
                by = json_object(claimant, what).get("login") if claimant else None
                ident, login = node.get("id"), node.get("login")
                if not isinstance(ident, str) or not isinstance(login, str):
                    raise unreadable(what, "a mannequin has no id or login")
                return org_id, (ident, login, by if isinstance(by, str) else None)
        info = json_object(page.get("pageInfo"), what)
        if not info.get("hasNextPage"):
            return org_id, None
        after = info.get("endCursor")
    raise unreadable(what, f"more than {MAX_PAGES} pages")


Job = Callable[[ToolContext, MannequinClaim, JobProgress], Awaitable[MannequinClaims]]


def reclaim_job() -> Job:
    async def job(ctx: ToolContext, args: MannequinClaim, progress: JobProgress) -> MannequinClaims:
        gei = ctx.gei
        org_id, found = await _mannequin(gei, args.org, args.email_sha256)
        done = MannequinClaimed(org=args.org, email_sha256=args.email_sha256, login=args.login)
        if found is None:
            return MannequinClaims(items=(done,))
        mannequin, login, claimant = found
        if claimant is not None and claimant.lower() != args.login.lower():
            why = f"{RECLAIM}: the mannequin {login} is claimed by another account"
            raise GatewayError(ToolErrorCode.PRECONDITION_FAILED, why)
        if claimant is None and not progress.saved.get("invited"):
            what = f"user {args.login}"
            user = json_object((await graphql(gei, USER, {"login": args.login}, what)).get("user"),
                               what)  # fmt: skip
            claim: dict[str, JsonValue] = {"orgId": org_id, "sourceId": mannequin,
                                           "targetId": user.get("id")}  # fmt: skip
            await graphql(gei, INVITE, claim, f"claim of {login}")
            await progress.save({"invited": True})
        claimed = done.model_copy(update={"mannequin": login, "invited": True})
        return MannequinClaims(items=(claimed,))

    return job


def claim_body(args: MannequinClaim) -> dict[str, JsonValue]:
    return {"emailSha256": args.email_sha256, "login": args.login}


# Mannequins come with the imports earlier in the plan, so before them there is none to read;
# the claim waits for them. The dry run sends nothing and reads nothing.
async def plan_reclaim(ctx: ToolContext, args: MannequinClaim) -> WouldResult:
    waits = [pending("mannequin exists", "GEI makes it when it imports the person's repositories")]
    return plan_create(RECLAIM, "POST", "/graphql", claim_body(args), waits)


def _scope(args: MannequinClaim) -> Scope:
    return Scope(provider="github", org=args.org)


def _key(args: MannequinClaim) -> tuple[str, ...]:
    return (args.org, args.email_sha256)


def mannequin_tools() -> tuple[ToolSpec, ...]:
    return action_tools(
        name=RECLAIM,
        description="Invites a person's GitHub account to claim the mannequin GEI made for them, "
        "found by the hash of its source email; nothing when there is no mannequin.",
        domain=Domain.IDENTITY,
        input_model=MannequinClaim,
        output_model=MannequinClaims,
        endpoint_class="github.graphql",
        scope=_scope,
        job=reclaim_job(),
        dry_run=plan_reclaim,
        natural_key=_key,
        request_body=claim_body,
    )


MANNEQUIN_TOOLS = mannequin_tools()
