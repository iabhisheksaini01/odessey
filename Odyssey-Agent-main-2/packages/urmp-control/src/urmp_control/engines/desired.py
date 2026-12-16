from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from pydantic import JsonValue
from urmp_contracts.canonical.access import AccessGrant, BypassGrant
from urmp_contracts.canonical.identity import Membership
from urmp_contracts.digest import canonical_json, email_digest
from urmp_contracts.identity_map import IdentityLink
from urmp_contracts.reconcile import (
    CODEOWNERS,
    COLLABORATOR,
    ISSUE_TYPE,
    MANNEQUIN,
    PROPERTY,
    REPO,
    RULESET,
    TEAM,
    WEBHOOK,
    DesiredObject,
)
from urmp_contracts.targets.github import (
    IssueTypeFragment,
    RepoFragment,
    RulesetFragment,
    RulesetLevel,
    TeamFragment,
)
from urmp_contracts.tools.github import CustomProperty

from urmp_control.engines.mapping.dsl import MapFile, MappingError
from urmp_control.engines.mapping.engine import (
    MapContext,
    MapResult,
    Outcome,
    apply_mapping_rules,
    github_object,
)

# The desired GitHub state (doc 10, 9.2; ADR-056): the run's canonical records through the
# canonical__github maps, each object shaped as its target skill's read tool returns it, so the
# classifier compares like with like. Pure: the activity reads the records and the maps.
MANAGED_PREFIX = "[urmp] "
# The first line of a CODEOWNERS the platform writes; the target skill reads it as its mark.
CODEOWNERS_HEADER = "# Generated from Azure DevOps required reviewers by the migration (urmp)"
CHECKS = "required_status_checks"
# GitHub's permission names for the access roles (doc 10, 12.3 L4; ADR-071).
PERMISSION = {"read": "pull", "triage": "triage", "write": "push", "maintain": "maintain",
              "admin": "admin"}  # fmt: skip


@dataclass(frozen=True, slots=True)
class GitHubMaps:
    repository: MapFile
    group: MapFile
    policy: MapFile
    issue_type: MapFile
    # The ruleset skill's rule_parameters: what GitHub requires of a rule type, valued to
    # require nothing.
    rule_parameters: Mapping[str, Mapping[str, JsonValue]] = field(default_factory=dict)
    # The webhook skill's event_map: each ADO event and the GitHub events that carry it.
    webhook_events: Mapping[str, Sequence[str]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Records:
    repositories: Sequence[dict[str, JsonValue]] = ()
    groups: Sequence[dict[str, JsonValue]] = ()
    memberships: Sequence[Membership] = ()
    grants: Sequence[AccessGrant] = ()
    # Who may bypass the policies of a repository or branch, and when (ADR-054, ADR-072).
    bypasses: Sequence[BypassGrant] = ()
    # The source's people, for their addresses (ADR-074).
    identities: Sequence[dict[str, JsonValue]] = ()
    policies: Sequence[dict[str, JsonValue]] = ()
    links: Sequence[IdentityLink] = ()
    # ADO teams, each backed by a group of its name in its project; their admins (ADR-069).
    teams: Sequence[dict[str, JsonValue]] = ()
    # Each project's work item types (ADR-069).
    work_item_types: Sequence[dict[str, JsonValue]] = ()
    # Web hook subscriptions (ADR-076).
    service_hooks: Sequence[dict[str, JsonValue]] = ()


@dataclass(slots=True)
class Desired:
    objects: list[DesiredObject] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    # Who is still to be invited, and the teams their groups become: the invitation names them,
    # so GitHub adds the person on acceptance (doc 10, 12.3; ADR-069).
    invite_teams: dict[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Mapped:
    result: MapResult
    source: str


def _mapped(
    map_file: MapFile, record: Mapping[str, JsonValue], ctx: MapContext, desired: Desired
) -> list[Mapped]:
    found = []
    source = str(record.get("id"))
    for result in apply_mapping_rules(map_file, record, ctx):
        if result.outcome is not Outcome.MAPPED or result.lowering == "gap":
            why = result.reason or "; ".join(result.notes) or result.outcome.value
            desired.notes.append(f"{source}: not in the desired state ({why})")
            continue
        found.append(Mapped(result, source))
    return found


def _all(
    map_file: MapFile, records: Iterable[Mapping[str, JsonValue]], ctx: MapContext,
    desired: Desired,
) -> list[Mapped]:  # fmt: skip
    return [m for record in records for m in _mapped(map_file, record, ctx, desired)]


def _repos(records: Records, maps: GitHubMaps, ctx: MapContext, prop: str | None,
           desired: Desired) -> dict[str, list[str]]:  # fmt: skip
    by_project: dict[str, list[str]] = defaultdict(list)
    for found in _all(maps.repository, records.repositories, ctx, desired):
        repo = github_object(found.result, RepoFragment)
        by_project[repo.project].append(repo.name)
        item: dict[str, JsonValue] = {
            "name": repo.name, "id": None, "visibility": repo.visibility,
            "archived": repo.archived, "default_branch": repo.default_branch, "empty": True,
            "uses_lfs": repo.uses_lfs, "custom_properties": {prop: repo.project} if prop else {},
        }  # fmt: skip
        desired.objects.append(DesiredObject(entity=REPO, item=item, sources=(found.source,)))
    return by_project


# One organization issue type per type name (doc 10, 12.3; ADR-069): the first project's color,
# by project name, holds; a type kept in ADO is noted and not desired.
def _issue_types(records: Records, maps: GitHubMaps, ctx: MapContext, desired: Desired) -> None:
    by_name: dict[str, tuple[dict[str, JsonValue], list[str]]] = {}
    ordered = sorted(
        records.work_item_types, key=lambda r: (str(r.get("project")), str(r.get("name")))
    )
    for found in _all(maps.issue_type, ordered, ctx, desired):
        if found.result.lowering == "kept":
            desired.notes.append(f"{found.source}: kept in ADO ({'; '.join(found.result.notes)})")
            continue
        fragment = github_object(found.result, IssueTypeFragment)
        item, sources = by_name.setdefault(fragment.name, (
            {"id": None, **fragment.model_dump(mode="json")}, []
        ))  # fmt: skip
        sources.append(found.source)
    for name in sorted(by_name):
        item, sources = by_name[name]
        desired.objects.append(DesiredObject(entity=ISSUE_TYPE, item=item,
                                             sources=tuple(sorted(sources))))  # fmt: skip


# A person with a GitHub login now: a settled link to an existing member.
def _logins(links: Iterable[IdentityLink]) -> dict[str, str]:
    return {
        link.identity_id: link.target.github_login
        for link in links
        if link.decision == "auto" and link.target.github_login is not None
    }


def _teams(records: Records, maps: GitHubMaps, ctx: MapContext, desired: Desired) -> dict[str, str]:
    slugs: dict[str, str] = {}
    parents: dict[str, str | None] = {}
    logins = _logins(records.links)
    for found in _all(maps.group, records.groups, ctx, desired):
        team = github_object(found.result, TeamFragment)
        slugs[found.source] = team.slug
        parents[found.source] = team.parent
    members: dict[str, set[str]] = defaultdict(set)
    for membership in records.memberships:
        if membership.member_kind == "identity" and membership.member in logins:
            members[membership.group].add(logins[membership.member])
    maintainers = _maintainers(records, logins)
    invited = {link.identity_id for link in records.links if link.decision == "pending_invite"}
    teams_of: dict[str, set[str]] = defaultdict(set)
    for membership in records.memberships:
        if membership.member in invited and membership.group in slugs:
            teams_of[membership.member].add(slugs[membership.group])
    desired.invite_teams = {who: tuple(sorted(teams)) for who, teams in sorted(teams_of.items())}
    repos: dict[str, dict[str, str]] = defaultdict(dict)
    for grant in records.grants:
        repository = grant.resource.repository
        if grant.principal.kind == "group" and repository is not None:
            repos[grant.principal.id][repository] = str(grant.role)
    for group, slug in sorted(slugs.items(), key=lambda pair: pair[1]):
        item: dict[str, JsonValue] = {
            "slug": slug, "name": slug, "id": None, "parent": parents[group], "privacy": "closed",
            "members": [
                {"login": login, "role": "maintainer" if login in maintainers[group] else "member"}
                for login in sorted(members[group] | maintainers[group])
            ],
            "repos": [{"name": n, "role": r} for n, r in sorted(repos[group].items())],
        }  # fmt: skip
        desired.objects.append(DesiredObject(entity=TEAM, item=item, sources=(group,)))
    desired.notes += _inherited(slugs, parents, repos)
    unknown = {g.principal.id for g in records.grants if g.principal.kind == "group"} - set(slugs)
    if unknown:
        desired.notes.append(
            f"{len(unknown)} groups hold grants but have no team (no group record)"
        )
    return slugs


# An ADO team's admins maintain the GitHub team of the group that backs it (same project and
# name), when they already have a GitHub login: adding anyone else to a team would invite them.
def _maintainers(records: Records, logins: Mapping[str, str]) -> dict[str, set[str]]:
    admins = {(str(t.get("project")), str(t.get("name"))): t.get("admins")
              for t in records.teams}  # fmt: skip
    found: dict[str, set[str]] = defaultdict(set)
    for group in records.groups:
        listed = admins.get((str(group.get("project")), str(group.get("name"))))
        for identity in listed if isinstance(listed, list) else []:
            if isinstance(identity, str) and identity in logins:
                found[str(group.get("id"))].add(logins[identity])
    return found


# GitHub gives a child team its parent's repository roles: each one the child does not hold
# itself is noted, so no access widens silently.
def _inherited(
    slugs: Mapping[str, str],
    parents: Mapping[str, str | None],
    repos: Mapping[str, Mapping[str, str]],
) -> list[str]:
    by_slug = {slug: group for group, slug in slugs.items()}
    notes = []
    for group, slug in sorted(slugs.items(), key=lambda pair: pair[1]):
        parent = parents.get(group)
        if parent is None or parent not in by_slug:
            continue
        own = repos.get(group, {})
        gained = sorted(
            (repo, role) for repo, role in repos.get(by_slug[parent], {}).items() if repo not in own
        )
        if gained:
            listed = ", ".join(f"{repo} ({role})" for repo, role in gained)
            notes.append(f"team {slug} would inherit from {parent}: {listed}")
    return notes


def _label(include: Sequence[str]) -> str:
    names = {"~DEFAULT_BRANCH": "default branch", "refs/heads/**/*": "all branches"}
    return ", ".join(names.get(ref, ref.removeprefix("refs/heads/")) for ref in include)


# Fragments that land on the same ruleset: same place, branches, enforcement and bypass teams.
def _place(fragment: RulesetFragment, repository: str | None) -> str:
    conditions = fragment.conditions.model_dump(mode="json") if fragment.conditions else {}
    bypass = sorted(t for t in fragment.bypass_teams if t is not None)
    key = [repository, fragment.target, fragment.enforcement, conditions, bypass]
    return canonical_json(key).decode("utf-8")


def _stricter(old: JsonValue, new: JsonValue) -> JsonValue:
    if isinstance(old, bool) and isinstance(new, bool):
        return old or new
    if isinstance(old, int) and isinstance(new, int):
        return max(old, new)
    if isinstance(old, list) and isinstance(new, list):
        return [v for v in old if v in new] or old
    return new if old is None else old


def _merged(
    fragments: Sequence[RulesetFragment], required: Mapping[str, Mapping[str, JsonValue]]
) -> list[dict[str, JsonValue]]:
    rules: dict[str, dict[str, JsonValue] | None] = {}
    for fragment in fragments:
        for rule in fragment.rules:
            dumped = rule.model_dump(mode="json", exclude_none=True)
            params = dumped.get("parameters")
            old = rules.get(rule.type)
            if not isinstance(params, dict):
                rules.setdefault(rule.type, None)
                continue
            merged = dict(old or {})
            for name, value in params.items():
                merged[name] = _stricter(merged.get(name), value)
            rules[rule.type] = merged
    for kind, params in rules.items():
        if kind in required:
            rules[kind] = {**required[kind], **(params or {})}
    return [{"type": kind, "parameters": params} for kind, params in sorted(rules.items())]


def _ruleset(
    fragments: Sequence[RulesetFragment],
    repository: str | None,
    required: Mapping[str, Mapping[str, JsonValue]],
    defer_checks: bool = False,
) -> dict[str, Any]:
    first = fragments[0]
    conditions = (
        first.conditions.model_dump(mode="json", exclude_none=True) if first.conditions else {}
    )
    ref = conditions.get("ref_name")
    if isinstance(ref, dict):
        ref.setdefault("exclude", [])
    prop = conditions.get("repository_property")
    if isinstance(prop, dict):
        prop.setdefault("exclude", [])
    include = ref.get("include", []) if isinstance(ref, dict) else []
    teams = sorted({t for f in fragments for t in f.bypass_teams if t is not None})
    rules = _merged(fragments, required)
    if defer_checks:
        rules = [r for r in rules if r["type"] != CHECKS]
    name = MANAGED_PREFIX + (_label(include) if include else str(first.target))
    if teams:
        name += f" ({', '.join(str(r['type']) for r in rules)})"
    if first.enforcement is not None and first.enforcement.value != "active":
        name += f" [{first.enforcement.value}]"
    return {
        "id": None, "name": name, "repository": repository,
        "source_type": "Repository" if repository else "Organization",
        "target": str(first.target), "enforcement": str(first.enforcement),
        "conditions": conditions, "rules": rules,
        "bypass_actors": [{"actor_id": None, "actor_type": "Team", "bypass_mode": "always",
                           "team": team} for team in teams],
    }  # fmt: skip


def _rulesets(records: Records, maps: GitHubMaps, ctx: MapContext,
              by_project: Mapping[str, list[str]], desired: Desired,
              slugs: Mapping[str, str], defer_checks: bool) -> None:  # fmt: skip
    grouped: dict[str, tuple[str | None, list[RulesetFragment], list[str]]] = {}
    owners: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    owner_sources: dict[str, set[str]] = defaultdict(set)
    for found in _all(maps.policy, records.policies, ctx, desired):
        source = found.source
        try:
            fragment = github_object(found.result, RulesetFragment)
        except MappingError as error:
            desired.notes.append(f"{source}: {error}")
            continue
        for owned in _repositories_of(fragment, by_project):
            for line in fragment.codeowners_lines:
                pattern, *names = line.split()
                owners[owned][pattern].update(names)
                owner_sources[owned].add(source)
        if not fragment.rules:
            continue
        if None in fragment.bypass_teams:
            desired.notes.append(f"{source}: a person may bypass it in ADO; GitHub lets only teams")
        places: list[str | None]
        if fragment.level is RulesetLevel.PROJECT_REPOSITORIES:
            places = list(by_project.get(str(fragment.project), []))
        elif fragment.level is RulesetLevel.REPOSITORY:
            places = [fragment.repository]
        else:
            places = [None]
        for repository in places:
            place = _place(fragment, repository)
            _, fragments, sources = grouped.setdefault(place, (repository, [], []))
            fragments.append(fragment)
            sources.append(source)
    for repository, fragments, sources in grouped.values():
        item = _ruleset(fragments, repository, maps.rule_parameters, defer_checks)
        if defer_checks:
            _note_deferred(fragments, item, desired)
        if not item["rules"]:
            continue
        _bypassing(item, records.bypasses, slugs, desired)
        desired.objects.append(DesiredObject(entity=RULESET, item=item,
                                             sources=tuple(sorted(set(sources)))))  # fmt: skip
    _codeowners(owners, owner_sources, desired)


# Doc 10, 12.3 L5 (ADR-072): the checks a ruleset leaves for the pipeline rewire, by name.
def _note_deferred(
    fragments: Sequence[RulesetFragment], item: Mapping[str, Any], desired: Desired
) -> None:
    names: set[str] = set()
    for fragment in fragments:
        for rule in fragment.rules:
            dumped = rule.model_dump(mode="json")
            params = dumped.get("parameters")
            checks = params.get(CHECKS) if isinstance(params, dict) else None
            if dumped.get("type") == CHECKS and isinstance(checks, list):
                names |= {str(c.get("context")) for c in checks if isinstance(c, dict)}
    if names:
        where = f"{item.get('repository') or 'org'}/{item.get('name')}"
        desired.notes.append(
            f"{where}: required checks {', '.join(sorted(names))} wait for the pipeline rewire, "
            "since nothing reports them to GitHub before"
        )


# Doc 10, 12.3 L5 (ADR-072): a team ADO lets bypass the repository's or the branch's policies
# bypasses the ruleset, when merging a pull request or always; always is the wider and wins. A
# person cannot bypass a GitHub ruleset, so a person is noted.
def _bypassing(
    item: dict[str, Any], bypasses: Sequence[BypassGrant], slugs: Mapping[str, str],
    desired: Desired,
) -> None:  # fmt: skip
    repository = item.get("repository")
    if repository is None:
        return
    ref = item.get("conditions", {}).get("ref_name", {})
    include = set(ref.get("include", [])) if isinstance(ref, dict) else set()
    modes = {str(a["team"]): str(a["bypass_mode"]) for a in item["bypass_actors"]}
    for grant in bypasses:
        where = grant.resource
        if where.repository != repository or (where.ref is not None and where.ref not in include):
            continue
        slug = slugs.get(grant.principal.id) if grant.principal.kind == "group" else None
        if slug is None:
            desired.notes.append(f"{repository}: {grant.principal.kind} {grant.principal.id} may "
                                 "bypass in ADO; on GitHub only a team bypasses")  # fmt: skip
            continue
        modes[slug] = "always" if "always" in (modes.get(slug), grant.mode) else grant.mode
    item["bypass_actors"] = [{"actor_id": None, "actor_type": "Team", "bypass_mode": mode,
                              "team": team} for team, mode in sorted(modes.items())]  # fmt: skip


def _repositories_of(fragment: RulesetFragment, by_project: Mapping[str, list[str]]) -> list[str]:
    if fragment.level is RulesetLevel.PROJECT_REPOSITORIES:
        return list(by_project.get(str(fragment.project), []))
    if fragment.level is RulesetLevel.REPOSITORY and fragment.repository is not None:
        return [fragment.repository]
    return []


# Doc 10, 12.3 L4 (ADR-071): one CODEOWNERS per repository. Lines for one pattern join their
# owners; deeper patterns come later, since GitHub takes the last line that matches.
def _codeowners(
    owners: Mapping[str, Mapping[str, set[str]]], sources: Mapping[str, set[str]],
    desired: Desired,
) -> None:  # fmt: skip
    for repository in sorted(owners):
        patterns = owners[repository]
        ordered = sorted(patterns, key=lambda p: (p.rstrip("/").count("/"), p))
        lines = [CODEOWNERS_HEADER, *(f"{p} {' '.join(sorted(patterns[p]))}" for p in ordered)]
        for pattern in ordered:
            if len(patterns[pattern]) > 1:
                desired.notes.append(f"{repository}: {pattern} had several required reviewers in "
                                     "ADO; on GitHub one of its owners approves")  # fmt: skip
        item: dict[str, JsonValue] = {"repository": repository, "header": CODEOWNERS_HEADER,
                                      "lines": list(lines)}  # fmt: skip
        found = tuple(sorted(sources[repository]))
        desired.objects.append(DesiredObject(entity=CODEOWNERS, item=item, sources=found))


# Doc 10, 12.3 L6 (ADR-074): each person with a GitHub account now claims the mannequin GEI makes
# for them, named by the hash of their address; a person GEI makes none for has nothing to claim.
def _mannequins(records: Records, desired: Desired) -> None:
    logins = _logins(records.links)
    for identity in sorted(records.identities, key=lambda r: str(r.get("id"))):
        login, email = logins.get(str(identity.get("id"))), identity.get("email")
        if login is None or not isinstance(email, str):
            continue
        item: dict[str, JsonValue] = {"email_sha256": email_digest(email), "login": login}
        desired.objects.append(DesiredObject(entity=MANNEQUIN, item=item,
                                             sources=(str(identity.get("id")),)))  # fmt: skip


# Doc 10, 12.3 L4 (ADR-071): a person's direct access, for a person with a GitHub login now; the
# grant's role, with the human's downgrade already in it. A project grant reaches each of its
# repositories.
def _collaborators(records: Records, by_project: Mapping[str, list[str]], desired: Desired) -> None:
    logins = _logins(records.links)
    found: dict[tuple[str, str], tuple[str, list[str]]] = {}
    unknown: set[str] = set()
    for grant in records.grants:
        if grant.principal.kind != "identity":
            continue
        login = logins.get(grant.principal.id)
        if login is None:
            unknown.add(grant.principal.id)
            continue
        repos = ([grant.resource.repository] if grant.resource.repository
                 else by_project.get(str(grant.resource.project), []))  # fmt: skip
        for repository in repos:
            role = PERMISSION[str(grant.role)]
            _, sources = found.setdefault((repository, login), (role, []))
            sources.append(str(grant.id))
    for (repository, login), (role, sources) in sorted(found.items()):
        item: dict[str, JsonValue] = {"repository": repository, "login": login,
                                      "permission": role}  # fmt: skip
        desired.objects.append(DesiredObject(entity=COLLABORATOR, item=item,
                                             sources=tuple(sorted(set(sources)))))  # fmt: skip
    if unknown:
        desired.notes.append(f"{len(unknown)} people hold direct access but have no GitHub login "
                             "yet; their access follows once they do")  # fmt: skip


# Doc 10, 12.3 L9 (ADR-076): each web hook subscription becomes an inactive GitHub webhook to its
# receiver: a project's on each of the project's repositories, a repository's on that one, one
# with no project on the organization. What GitHub cannot carry is noted, never dropped silently.
def _webhooks(
    records: Records, events: Mapping[str, Sequence[str]], by_project: Mapping[str, list[str]],
    desired: Desired,
) -> None:  # fmt: skip
    planned = {name for names in by_project.values() for name in names}
    for record in sorted(records.service_hooks, key=lambda r: str(r.get("id"))):
        event, project = str(record.get("event_type")), record.get("project")
        source, repository = record.get("source"), record.get("repository")
        subscription = source.get("ref") if isinstance(source, dict) else None
        carried = sorted(set(events.get(event, ())))
        if not carried:
            desired.notes.append(f"service hook {event} has no GitHub webhook event; it stays in "
                                 "ADO")  # fmt: skip
            continue
        places: list[str | None]
        if isinstance(repository, str):
            places = [repository] if repository in planned else []
            if not places:
                desired.notes.append(f"service hook {event} filters on {repository}, which the "
                                     "plan does not hold")  # fmt: skip
        elif isinstance(project, str):
            places = list(by_project.get(project, []))
        else:
            places = [None]
        if isinstance(record.get("branch"), str):
            desired.notes.append(f"service hook {event} filters on branch {record['branch']}; a "
                                 "GitHub webhook gets every branch's events")  # fmt: skip
        others = record.get("other_filters")
        if isinstance(others, list) and others:
            names = ", ".join(str(o) for o in others)
            desired.notes.append(f"service hook {event} filters on {names}; GitHub webhooks "
                                 "cannot filter on them")  # fmt: skip
        for place in places:
            item: dict[str, JsonValue] = {
                "repository": place, "events": list(carried), "active": False,
                "target_host": record.get("target_host"), "source_subscription": subscription,
            }  # fmt: skip
            desired.objects.append(DesiredObject(entity=WEBHOOK, item=item,
                                                 sources=(str(record.get("id")),)))  # fmt: skip


# Each policy's lowering on GitHub and the repositories it reaches, for the lanes (doc 10, 10.2;
# ADR-058): native, emulated or gap as the map lowers it, or pending when it cannot map yet (a
# handle or a setting it needs, or no rule). A project policy reaches each repository of it.
def policy_lowerings(records: Records, maps: GitHubMaps, ctx: MapContext) -> list[tuple[str, str]]:
    by_project: dict[str, list[str]] = defaultdict(list)
    for repo in records.repositories:
        by_project[str(repo.get("project"))].append(str(repo.get("name")))
    tables = {**ctx.tables, **_tables(records, maps, ctx)}
    policy_ctx = MapContext(ctx.pack_version, ctx.values, tables)
    found = []
    for record in records.policies:
        results = apply_mapping_rules(maps.policy, record, policy_ctx)
        mapped = results[0] if results else None
        lowered = mapped is not None and mapped.outcome is Outcome.MAPPED
        lowering = str(mapped.lowering) if lowered and mapped and mapped.lowering else "pending"
        scope = record.get("scope")
        scope = scope if isinstance(scope, dict) else {}
        project = str(scope.get("project"))
        names = [str(scope["repository"])] if scope.get("repository") else by_project[project]
        found += [(f"{project}/{name}", lowering) for name in names]
    return found


def _tables(records: Records, maps: GitHubMaps, ctx: MapContext) -> dict[str, dict[str, str]]:
    probe = Desired()
    slugs = _teams(records, maps, ctx, probe)
    handles = {group: f"@{slug}" for group, slug in slugs.items()}
    handles |= {i: f"@{login}" for i, login in _logins(records.links).items()}
    return {"team_slugs": dict(slugs), "github_handles": handles}


def desired_state(
    records: Records,
    maps: GitHubMaps,
    ctx: MapContext,
    properties: Sequence[CustomProperty] = (),
    project_property: str | None = None,
    status_checks: str = "defer",
) -> Desired:
    desired = Desired()
    by_project = _repos(records, maps, ctx, project_property, desired)
    slugs = _teams(records, maps, ctx, desired)
    handles = {group: f"@{slug}" for group, slug in slugs.items()}
    handles |= {i: f"@{login}" for i, login in _logins(records.links).items()}
    tables = {**ctx.tables, "team_slugs": dict(slugs), "github_handles": handles}
    ruleset_ctx = MapContext(ctx.pack_version, ctx.values, tables)
    _rulesets(records, maps, ruleset_ctx, by_project, desired, slugs, status_checks == "defer")
    _collaborators(records, by_project, desired)
    _mannequins(records, desired)
    _webhooks(records, maps.webhook_events, by_project, desired)
    _issue_types(records, maps, ctx, desired)
    for prop in properties:
        item = prop.model_dump(mode="json")
        desired.objects.append(DesiredObject(entity=PROPERTY, item=item))
    return desired
