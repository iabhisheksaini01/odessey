from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from pydantic import JsonValue, ValidationError
from urmp_contracts.base import ContractModel
from urmp_contracts.org_dag import PlannedOp
from urmp_contracts.tools.ado import SourceRepoState
from urmp_contracts.tools.github import (
    CodeownersFile,
    CollaboratorGrant,
    CustomProperty,
    InvitationRef,
    InviteRequest,
    IssueTypeState,
    LfsPush,
    MannequinClaim,
    PlaceholderRepo,
    RepoImport,
    RepoProperties,
    RepoRef,
    RepoSettings,
    RulesetRef,
    RulesetState,
    TeamRef,
    TeamRepoGrants,
    TeamState,
    WebhookRef,
    WebhookSpec,
)

# Each planned operation's tool arguments (doc 10, 10.3; ADR-059), built from the desired object
# the DAG carries and the run's records. An operation whose arguments cannot be built is blocked
# with the reason; it never reaches the gateway.
ORG_SCOPE = "org"


class ArgsUnavailableError(Exception):
    pass


# What the builders read besides the operation: the target organization and the run's
# repository and identity records, by id.
@dataclass(frozen=True, slots=True)
class PlanFacts:
    org: str
    # The source organization, which a GEI import names (ADR-070).
    source_org: str | None = None
    repositories: Mapping[str, Mapping[str, JsonValue]] = field(default_factory=dict)
    identities: Mapping[str, Mapping[str, JsonValue]] = field(default_factory=dict)


Builder = Callable[[PlannedOp, PlanFacts], ContractModel]


def _team(op: PlannedOp, facts: PlanFacts) -> ContractModel:
    item = op.item
    return TeamState.model_validate({
        "org": facts.org, "slug": item.get("slug"), "privacy": item.get("privacy", "closed"),
        "parent": item.get("parent"), "members": item.get("members", []),
    })  # fmt: skip


def _team_ref(op: PlannedOp, facts: PlanFacts) -> ContractModel:
    return TeamRef.model_validate({"org": facts.org, "slug": op.item.get("slug")})


def _team_repos(op: PlannedOp, facts: PlanFacts) -> ContractModel:
    return TeamRepoGrants.model_validate(
        {"org": facts.org, "slug": op.item.get("slug"), "repos": op.item.get("repos", [])}
    )


def _source(op: PlannedOp, facts: PlanFacts) -> Mapping[str, JsonValue]:
    found = [facts.repositories[s] for s in op.sources if s in facts.repositories]
    if len(found) != 1:
        raise ArgsUnavailableError(f"{op.target} has no single source repository record")
    return found[0]


# The import's source facts come from discovery's records, so its preflight needs no ADO read.
def _repo_import(op: PlannedOp, facts: PlanFacts) -> ContractModel:
    source = _source(op, facts)
    if facts.source_org is None:
        raise ArgsUnavailableError(f"{op.operation_id}: the run names no source organization")
    return RepoImport.model_validate({
        "org": facts.org, "repo": op.target, "source_org": facts.source_org,
        "source_project": source.get("project"),
        "source_repository": source.get("name"),
        # A disabled source the plan enables first can be imported (ADR-070).
        "source_disabled": bool(source.get("is_disabled")) and not op.item.get("enable_source"),
        "source_size_bytes": source.get("size_bytes", 0),
        "visibility": op.item.get("visibility", "private"),
    })  # fmt: skip


def _repo_ref(op: PlannedOp, facts: PlanFacts) -> ContractModel:
    return RepoRef(org=facts.org, repo=op.target)


# One tool, three kinds (ADR-070): archive sets archived alone, last; the others set the
# default branch.
def _repo_settings(op: PlannedOp, facts: PlanFacts) -> ContractModel:
    if op.kind == "archive":
        return RepoSettings(org=facts.org, repo=op.target, archived=True)
    branch = op.item.get("default_branch")
    if not isinstance(branch, str):
        raise ArgsUnavailableError(f"{op.operation_id}: the repository names no default branch")
    return RepoSettings(org=facts.org, repo=op.target, default_branch=branch)


def _lfs_push(op: PlannedOp, facts: PlanFacts) -> ContractModel:
    source = _source(op, facts)
    if facts.source_org is None:
        raise ArgsUnavailableError(f"{op.operation_id}: the run names no source organization")
    return LfsPush.model_validate({
        "org": facts.org, "repo": op.target, "source_org": facts.source_org,
        "source_project": source.get("project"), "source_repository": source.get("name"),
    })  # fmt: skip


def _placeholder(op: PlannedOp, facts: PlanFacts) -> ContractModel:
    source = _source(op, facts)
    if facts.source_org is None:
        raise ArgsUnavailableError(f"{op.operation_id}: the run names no source organization")
    return PlaceholderRepo.model_validate({
        "org": facts.org, "repo": op.target, "source_org": facts.source_org,
        "source_project": source.get("project"), "source_repository": source.get("name"),
        "visibility": op.item.get("visibility", "private"),
    })  # fmt: skip


# The source write (ADR-070): enable before the import, disable again after it.
def _source_state(op: PlannedOp, facts: PlanFacts) -> ContractModel:
    source = _source(op, facts)
    return SourceRepoState.model_validate({
        "project": source.get("project"), "repository": source.get("name"),
        "disabled": op.kind != "enable_source",
    })  # fmt: skip


# Doc 10, 12.3 L4 (ADR-071): the repository is read from the item, where a rename was written.
def _collaborator(op: PlannedOp, facts: PlanFacts) -> ContractModel:
    item = op.item
    return CollaboratorGrant.model_validate({
        "org": facts.org, "repo": item.get("repository"), "login": item.get("login"),
        "permission": item.get("permission"),
    })  # fmt: skip


def _codeowners(op: PlannedOp, facts: PlanFacts) -> ContractModel:
    item = op.item
    return CodeownersFile.model_validate(
        {"org": facts.org, "repo": item.get("repository"), "lines": item.get("lines")}
    )


def _webhook(op: PlannedOp, facts: PlanFacts) -> ContractModel:
    item = op.item
    return WebhookSpec.model_validate({
        "org": facts.org, "repo": item.get("repository"),
        "source_subscription": item.get("source_subscription"), "events": item.get("events"),
        "active": item.get("active"),
    })  # fmt: skip


def _webhook_ref(op: PlannedOp, facts: PlanFacts) -> ContractModel:
    item = op.item
    return WebhookRef.model_validate({
        "org": facts.org, "repo": item.get("repository"),
        "source_subscription": item.get("source_subscription"),
    })  # fmt: skip


def _mannequin(op: PlannedOp, facts: PlanFacts) -> ContractModel:
    item = op.item
    return MannequinClaim.model_validate(
        {"org": facts.org, "email_sha256": item.get("email_sha256"), "login": item.get("login")}
    )


def _repo_properties(op: PlannedOp, facts: PlanFacts) -> ContractModel:
    return RepoProperties.model_validate(
        {"org": facts.org, "repo": op.target, "properties": op.item.get("custom_properties", {})}
    )


def _scope(op: PlannedOp) -> str:
    repository = op.item.get("repository")
    return repository if isinstance(repository, str) else ORG_SCOPE


def _ruleset(op: PlannedOp, facts: PlanFacts) -> ContractModel:
    item = op.item
    actors = item.get("bypass_actors")
    listed = actors if isinstance(actors, list) else []
    teams = sorted({team for a in listed if isinstance(a, dict)
                    if isinstance(team := a.get("team"), str)})  # fmt: skip
    on_merge = sorted({team for a in listed if isinstance(a, dict)
                       if isinstance(team := a.get("team"), str)
                       and a.get("bypass_mode") == "pull_request"})  # fmt: skip
    return RulesetState.model_validate({
        "org": facts.org, "scope": _scope(op), "name": item.get("name"),
        "target": item.get("target"), "enforcement": item.get("enforcement"),
        "conditions": item.get("conditions", {}), "rules": item.get("rules", []),
        "bypass_teams": teams, "pull_request_bypass": on_merge,
    })  # fmt: skip


def _ruleset_ref(op: PlannedOp, facts: PlanFacts) -> ContractModel:
    return RulesetRef.model_validate(
        {"org": facts.org, "scope": _scope(op), "name": op.item.get("name")}
    )


def _property(op: PlannedOp, facts: PlanFacts) -> ContractModel:
    return CustomProperty.model_validate({**op.item, "org": facts.org})


# A login invites the login; an address is read from the identity record only here, to send.
def _invite(op: PlannedOp, facts: PlanFacts) -> InviteRequest:
    item = op.item
    teams = item.get("teams") or []
    if item.get("invite") == "login":
        return InviteRequest.model_validate(
            {"org": facts.org, "login": item.get("github_login"), "teams": teams}
        )
    identity = facts.identities.get(str(item.get("identity_id")), {})
    email = identity.get("email")
    if not isinstance(email, str) or not email:
        raise ArgsUnavailableError(f"identity {item.get('identity_id')} has no address to invite")
    return InviteRequest.model_validate({"org": facts.org, "email": email, "teams": teams})


# The invitation as the gateway names it: by login, or by the hash of the address it went to.
def _invitation_ref(op: PlannedOp, facts: PlanFacts) -> ContractModel:
    sent = _invite(op, facts)
    return InvitationRef.model_validate({"org": facts.org, "invitee": sent.invitee})


def _issue_type(op: PlannedOp, facts: PlanFacts) -> ContractModel:
    return IssueTypeState.model_validate({
        "org": facts.org, "name": op.item.get("name"), "color": op.item.get("color"),
        "is_enabled": op.item.get("is_enabled", True),
    })  # fmt: skip


BUILDERS: Mapping[str, Builder] = {
    "github.teams.put": _team,
    "github.teams.grant_repos": _team_repos,
    "github.teams.delete": _team_ref,
    "bulk.gei.migrate_repo": _repo_import,
    "github.repos.delete": _repo_ref,
    "github.repos.set_properties": _repo_properties,
    "github.repos.update": _repo_settings,
    "bulk.lfs.push": _lfs_push,
    "github.repos.create_placeholder": _placeholder,
    "github.repos.add_collaborator": _collaborator,
    "github.codeowners.propose": _codeowners,
    "bulk.gei.reclaim_mannequin": _mannequin,
    "github.hooks.create": _webhook,
    "github.hooks.delete": _webhook_ref,
    "ado.git.set_disabled": _source_state,
    "github.rulesets.put": _ruleset,
    "github.rulesets.delete": _ruleset_ref,
    "github.custom_properties.put": _property,
    "github.orgs.invite": _invite,
    "github.orgs.cancel_invitation": _invitation_ref,
    "github.issue_types.put": _issue_type,
}


def plan_args(tool: str, op: PlannedOp, facts: PlanFacts) -> ContractModel:
    builder = BUILDERS.get(tool)
    if builder is None:
        raise ArgsUnavailableError(f"no argument builder for {tool}")
    try:
        return builder(op, facts)
    except ValidationError as error:
        fields = sorted({".".join(str(p) for p in e["loc"]) or "arguments" for e in error.errors()})
        raise ArgsUnavailableError(
            f"{op.entity} {op.target}: the desired object does not fit {tool} ({', '.join(fields)})"
        ) from None
