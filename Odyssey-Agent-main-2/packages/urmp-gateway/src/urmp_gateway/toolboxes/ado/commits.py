from dataclasses import dataclass, field

from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.digest import sha256_hex
from urmp_contracts.envelopes import Role
from urmp_contracts.tools.ado import CommitAuthor, CommitAuthors, OrgArgs, ProjectArgs

from urmp_gateway.registry import ToolContext, tool
from urmp_gateway.toolboxes.ado.base import API_7_1, segment
from urmp_gateway.toolboxes.ado.git import list_repos_fn, project_scope
from urmp_gateway.toolboxes.ado.graph import list_users_fn
from urmp_gateway.toolboxes.records import json_object, provider_record, unreadable

# The commits API pages with $top and $skip on the default branch (observed on the live org).
# A disabled repository answers 404, so it is not read.
COMMITS_PAGE = 100
MAX_PAGES = 1000


@dataclass
class _Author:
    name: str
    commits: int = 0
    repositories: set[str] = field(default_factory=set)


def _text(value: JsonValue, what: str, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise unreadable(what, f"{name} is not a string")
    return value


async def _commits(ctx: ToolContext, project: str, repo_id: str) -> list[dict[str, JsonValue]]:
    path = f"/{segment(project)}/_apis/git/repositories/{segment(repo_id)}/commits"
    found: list[dict[str, JsonValue]] = []
    for page in range(MAX_PAGES):
        params = {
            **API_7_1,
            "searchCriteria.$top": str(COMMITS_PAGE),
            "searchCriteria.$skip": str(page * COMMITS_PAGE),
        }
        body = json_object((await ctx.ado.get(path, params=params)).json(), path)
        value = body.get("value")
        if not isinstance(value, list):
            raise unreadable(path, "list response has no value array")
        found += [json_object(item, path) for item in value]
        if len(value) < COMMITS_PAGE:
            return found
    raise unreadable(path, f"more than {MAX_PAGES} pages")


# Every commit author of the project's enabled repositories, by lowercased address, with the
# newest name. Commits arrive newest first.
async def list_commit_authors_fn(ctx: ToolContext, args: ProjectArgs) -> CommitAuthors:
    users = (await list_users_fn(ctx, OrgArgs())).items
    accounts = {a.lower() for u in users for a in (u.mail_address, u.principal_name) if a}
    authors: dict[str, _Author] = {}
    for repo in (await list_repos_fn(ctx, args)).items:
        if repo.is_disabled:
            continue
        for commit in await _commits(ctx, args.project, str(repo.id)):
            what = f"commit {commit.get('commitId')}"
            author = json_object(commit.get("author") or {}, what)
            email = _text(author.get("email"), what, "author email").lower()
            found = authors.setdefault(email, _Author(_text(author.get("name"), what, "name")))
            found.commits += 1
            found.repositories.add(repo.name)
    return CommitAuthors(
        items=tuple(
            provider_record(
                CommitAuthor,
                {
                    "key": sha256_hex(email.encode())[:24],
                    "email": email,
                    "name": found.name,
                    "commits": found.commits,
                    "repositories": [*sorted(found.repositories)],
                    "account": email in accounts,
                },
                "commit authors",
            )
            for email, found in sorted(authors.items())
        )
    )


list_commit_authors = tool(
    name="ado.git.list_commit_authors",
    description=(
        "Lists the commit authors of a project's enabled repositories (default branches): name,"
        " address, commit count, repositories, and whether a user of the organization has that"
        " address."
    ),
    domain=Domain.IDENTITY,
    role=Role.READ,
    input_model=ProjectArgs,
    output_model=CommitAuthors,
    endpoint_class="ado.rest.read",
    scope=project_scope,
)(list_commit_authors_fn)
