from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.digest import sha256_hex
from urmp_contracts.envelopes import Role
from urmp_contracts.tools.ado import (
    AclSubject,
    AclSubjects,
    GitAce,
    GitAces,
    OrgArgs,
    OrgGitAce,
    OrgGitAces,
    ProjectArgs,
)

from urmp_gateway.registry import ToolContext, tool
from urmp_gateway.toolboxes.ado.base import API_7_1, get_object, list_values, segment
from urmp_gateway.toolboxes.ado.core import org_scope
from urmp_gateway.toolboxes.ado.git import project_scope
from urmp_gateway.toolboxes.ado.identities import principal_of, read_identities
from urmp_gateway.toolboxes.records import json_object, provider_record, unreadable

# The Git repositories security namespace (ADR-048). Its id is the same in every organization; its
# action names and bits are read from the namespace itself.
GIT_NAMESPACE = "2e9eb7ed-3c0a-47d4-87c1-0ffdd275fd87"
GIT_ACL_ROOT = "repoV2"
KEY_LENGTH = 24


def subject_key(descriptor: str) -> str:
    return sha256_hex(descriptor.lower().encode("utf-8"))[:KEY_LENGTH]


# ADO writes each segment of a ref below refs/<kind>/ as the hex of its UTF-16LE text.
def decode_ref(parts: list[str], what: str) -> str:
    if len(parts) < 3 or parts[0] != "refs":
        raise unreadable(what, "branch token has no refs/<kind>/ prefix")
    try:
        names = [bytes.fromhex(part).decode("utf-16-le") for part in parts[2:]]
    except ValueError:
        raise unreadable(what, "branch token is not hex-encoded UTF-16") from None
    return "/".join(["refs", parts[1], *names])


async def _actions(ctx: ToolContext) -> dict[int, str]:
    path = f"/_apis/securitynamespaces/{GIT_NAMESPACE}"
    namespaces = await list_values(ctx, path, API_7_1)
    if len(namespaces) != 1:
        raise unreadable(path, "expected one namespace")
    actions = namespaces[0].get("actions")
    found: dict[int, str] = {}
    for action in actions if isinstance(actions, list) else []:
        raw = json_object(action, path)
        bit, name = raw.get("bit"), raw.get("name")
        if isinstance(bit, int) and isinstance(name, str):
            found[bit] = name
    return found


def named_bits(bits: JsonValue, actions: dict[int, str], what: str) -> dict[str, JsonValue]:
    if not isinstance(bits, int):
        raise unreadable(what, "permission bits are not an integer")
    unknown = bits & ~sum(actions)
    if unknown:
        raise unreadable(what, f"bits {unknown} are not actions of the namespace")
    return {name: True for bit, name in sorted(actions.items()) if bits & bit}


async def _project(ctx: ToolContext, project: str) -> tuple[str, str]:
    path = f"/_apis/projects/{segment(project)}"
    raw = await get_object(ctx, path, API_7_1)
    return str(raw.get("id")), str(raw.get("name"))


# Hidden repositories included, as ado.git.list_repos lists them.
async def _repository_ids(ctx: ToolContext, project: str) -> frozenset[str]:
    path = f"/{segment(project)}/_apis/git/repositories"
    repos = await list_values(ctx, path, {**API_7_1, "includeHidden": "true"})
    return frozenset(str(repo.get("id")).lower() for repo in repos)


async def _acls(ctx: ToolContext, project_id: str) -> list[dict[str, JsonValue]]:
    params = {**API_7_1, "token": f"{GIT_ACL_ROOT}/{project_id}", "recurse": "true"}
    return await list_values(ctx, f"/_apis/accesscontrollists/{GIT_NAMESPACE}", params)


# parts follow repoV2/<project>: none for the project, the repository id, then its ref.
def token_level(parts: list[str]) -> str:
    return "project" if not parts else "repository" if len(parts) == 1 else "branch"


# Every explicit entry of the project's Git ACLs: on the project, its repositories and their
# branches. An entry that allows and denies nothing grants nothing and is left out.
async def list_git_acls_fn(ctx: ToolContext, args: ProjectArgs) -> GitAces:
    project_id, project_name = await _project(ctx, args.project)
    actions = await _actions(ctx)
    listed = await _repository_ids(ctx, args.project)
    what = f"/_apis/accesscontrollists/{GIT_NAMESPACE}"
    aces: list[GitAce] = []
    for acl in await _acls(ctx, project_id):
        token = acl.get("token")
        if not isinstance(token, str) or not token.startswith(f"{GIT_ACL_ROOT}/{project_id}"):
            raise unreadable(what, "ACL token is outside the project")
        parts = token.split("/")[2:]
        for raw in json_object(acl.get("acesDictionary") or {}, what).values():
            ace = json_object(raw, what)
            allow = named_bits(ace.get("allow"), actions, what)
            deny = named_bits(ace.get("deny"), actions, what)
            descriptor = ace.get("descriptor")
            if not isinstance(descriptor, str):
                raise unreadable(what, "entry has no descriptor")
            if not allow and not deny:
                continue
            aces.append(
                provider_record(
                    GitAce,
                    {
                        "ace_id": sha256_hex(f"{token}|{descriptor.lower()}".encode())[:KEY_LENGTH],
                        "token": token,
                        "level": token_level(parts),
                        "project_id": project_id,
                        "project_name": project_name,
                        "repository_id": parts[0] if parts else None,
                        "ref": decode_ref(parts[1:], what) if len(parts) > 1 else None,
                        "subject_key": subject_key(descriptor),
                        "deleted_repository": bool(parts) and parts[0].lower() not in listed,
                        "inherit_permissions": acl.get("inheritPermissions"),
                        "allow": allow,
                        "deny": deny,
                    },
                    what,
                )
            )
    return GitAces(items=tuple(aces))


# The user or group record each subject of the project's Git ACLs is (access.acl).
async def list_git_acl_subjects_fn(ctx: ToolContext, args: ProjectArgs) -> AclSubjects:
    project_id, _ = await _project(ctx, args.project)
    found: dict[str, None] = {}
    for acl in await _acls(ctx, project_id):
        for raw in json_object(acl.get("acesDictionary") or {}, "acl").values():
            descriptor = json_object(raw, "acl").get("descriptor")
            if isinstance(descriptor, str):
                found.setdefault(descriptor, None)
    subjects: list[AclSubject] = []
    for identity in await read_identities(ctx, "descriptors", list(found)):
        descriptor = identity.get("descriptor")
        if not isinstance(descriptor, str):
            continue
        kind, scope, source_id = await principal_of(ctx, identity)
        values = {"subject_key": subject_key(descriptor), "kind": kind, "scope": scope,
                  "source_id": source_id}  # fmt: skip
        subjects.append(provider_record(AclSubject, values, "/_apis/identities"))
    return AclSubjects(items=tuple(subjects))


list_git_acls = tool(
    name="ado.security.list_git_acls",
    description=(
        "Lists the explicit Git permission entries of a project, its repositories and their"
        " branches: level, repository, branch, the subject's key, and the allowed and denied"
        " actions by name. Subjects are resolved by ado.security.list_git_acl_subjects."
    ),
    domain=Domain.ACCESS,
    role=Role.READ,
    input_model=ProjectArgs,
    output_model=GitAces,
    endpoint_class="ado.rest.read",
    scope=project_scope,
)(list_git_acls_fn)

list_git_acl_subjects = tool(
    name="ado.security.list_git_acl_subjects",
    description=(
        "Lists the subjects of a project's Git permission entries, each as a user or group"
        " with the scope and origin id its own record uses. No names or mail addresses."
    ),
    domain=Domain.ACCESS,
    role=Role.READ,
    input_model=ProjectArgs,
    output_model=AclSubjects,
    endpoint_class="ado.rest.read",
    scope=project_scope,
)(list_git_acl_subjects_fn)


# The root token's entries, each with its subject resolved; a subject no record names (other)
# is left out (ADR-054).
async def list_git_root_acl_fn(ctx: ToolContext, args: OrgArgs) -> OrgGitAces:
    actions = await _actions(ctx)
    what = f"/_apis/accesscontrollists/{GIT_NAMESPACE}"
    params = {**API_7_1, "token": GIT_ACL_ROOT, "recurse": "false"}
    found: dict[str, tuple[dict[str, JsonValue], dict[str, JsonValue]]] = {}
    for acl in await list_values(ctx, what, params):
        if acl.get("token") != GIT_ACL_ROOT:
            raise unreadable(what, "ACL token is not the namespace root")
        for raw in json_object(acl.get("acesDictionary") or {}, what).values():
            ace = json_object(raw, what)
            descriptor = ace.get("descriptor")
            if not isinstance(descriptor, str):
                raise unreadable(what, "entry has no descriptor")
            allow = named_bits(ace.get("allow"), actions, what)
            deny = named_bits(ace.get("deny"), actions, what)
            if allow or deny:
                found[descriptor] = (allow, deny)
    # The root names groups by well-known SIDs, and ADO answers each with the group's own
    # descriptor, so each is asked alone and paired with what was asked. The root holds few.
    aces: list[OrgGitAce] = []
    for descriptor in found:
        identities = await read_identities(ctx, "descriptors", [descriptor])
        if not identities:
            continue
        kind, scope, source_id = await principal_of(ctx, identities[0])
        if kind == "other":
            continue
        allow, deny = found[descriptor]
        values: dict[str, JsonValue] = {
            "ace_id": sha256_hex(f"{GIT_ACL_ROOT}|{descriptor.lower()}".encode())[:KEY_LENGTH],
            "subject_kind": kind, "subject_scope": scope, "subject_source_id": source_id,
            "allow": allow, "deny": deny,
        }  # fmt: skip
        aces.append(provider_record(OrgGitAce, values, what))
    return OrgGitAces(items=tuple(sorted(aces, key=lambda a: a.ace_id)))


list_git_root_acl = tool(
    name="ado.security.list_git_root_acl",
    description=(
        "Lists the explicit Git permission entries on the namespace root, which apply to every"
        " repository of the organization, with each subject as its user or group record names"
        " it and the allowed and denied actions by name."
    ),
    domain=Domain.ACCESS,
    role=Role.READ,
    input_model=OrgArgs,
    output_model=OrgGitAces,
    endpoint_class="ado.rest.read",
    scope=org_scope,
)(list_git_root_acl_fn)
