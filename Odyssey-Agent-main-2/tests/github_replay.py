import base64
import json
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

import httpx
from ado_replay import SERVICE, fixed_now, real_now
from gateway_fakes import StaticSource
from gei_fake import GEI_PAT, GeiGitHub
from git_fake import FakeGit
from repo_layout import REPO_ROOT
from urmp_contracts.base import ContractModel
from urmp_gateway.pipeline.creds import CredentialBroker, CredentialPurpose
from urmp_gateway.pipeline.rates import RATE_LIMITS, InMemoryBudgetStore, RateLimiter
from urmp_gateway.registry import ToolContext, ToolRegistry
from urmp_gateway.toolboxes.github import GITHUB_TOOLS
from urmp_gateway.toolboxes.http import GitHubDialect, ProviderHttp

FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures" / "github"
ORG = "contoso-target"


# Responses recorded from the POC target org by scripts/record_github_fixtures.py, scrubbed.
def fixture(name: str) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads((FIXTURES_DIR / f"{name}.json").read_text("utf-8"))
    return loaded


def replayed(name: str, body: Any = None) -> httpx.Response:
    record = fixture(name)
    return httpx.Response(
        record["status"],
        json=record["body"] if body is None else body,
        headers=record["headers"],
    )


# Serves each request path from a fixture; an unexpected path fails the test.
class GitHubReplay:
    def __init__(self, routes: Mapping[str, str | httpx.Response]) -> None:
        self.routes = dict(routes)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.raw_path.decode().split("?")[0]
        target = self.routes.get(path)
        if target is None:
            raise AssertionError(f"unexpected request {request.method} {path}")
        return replayed(target) if isinstance(target, str) else target


def recorded(*names: str) -> GitHubReplay:
    return GitHubReplay({fixture(name)["request"]["path"]: name for name in names})


def github_client(
    handler: Callable[[httpx.Request], httpx.Response],
    clock: Callable[[], datetime] = fixed_now,
) -> ProviderHttp:
    limiter = RateLimiter(RATE_LIMITS, InMemoryBudgetStore(), clock)
    source = StaticSource(CredentialPurpose.GITHUB_API, "fixture-installation-token")
    broker = CredentialBroker({CredentialPurpose.GITHUB_API: source}, clock)
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return ProviderHttp(GitHubDialect(), http, broker, limiter, clock)


# GEI's client: the same GitHub, under the GEI user's token (ADR-070).
def gei_client(
    handler: Callable[[httpx.Request], httpx.Response],
    clock: Callable[[], datetime] = fixed_now,
) -> ProviderHttp:
    limiter = RateLimiter(RATE_LIMITS, InMemoryBudgetStore(), clock)
    source = StaticSource(CredentialPurpose.GITHUB_GEI, GEI_PAT)
    broker = CredentialBroker({CredentialPurpose.GITHUB_GEI: source}, clock)
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return ProviderHttp(GitHubDialect(credential=CredentialPurpose.GITHUB_GEI), http, broker,
                        limiter, clock)  # fmt: skip


# Runs a real github.* tool against recorded responses.
async def call(replay: GitHubReplay, tool: str, **args: Any) -> ContractModel:
    target = ToolRegistry.from_specs(GITHUB_TOOLS).get(tool)
    if target is None:
        raise AssertionError(f"no tool {tool}")
    ctx = ToolContext(
        caller=SERVICE,
        tool=target.name,
        endpoint_class=target.endpoint_class,
        clients={"github": github_client(replay)},
    )
    return await target.fn(ctx, target.input_model.model_validate(args))


# GitHub's settings for a new org, before the foundation sets its baseline.
NEW_ORG = {"default_repository_permission": "read", "members_can_create_repositories": True}


# A target org that keeps what is written to it: the org settings of a new org, the
# custom property definitions, and the other orgs that exist (others answer 404). Writes change
# the state the next read sees, as GitHub does.
GITHUB_SKILLS = REPO_ROOT / "skills" / "providers" / "github"


# Every recorded response of the GitHub target skills, by path and role parameter; the
# recordings name the fixture org, so another org's name replaces it.
def planted_reads(org: str) -> dict[tuple[str, str | None], Any]:
    found: dict[tuple[str, str | None], Any] = {}
    for file in sorted(GITHUB_SKILLS.glob("*/*/fixtures/*.json")):
        record = json.loads(file.read_text("utf-8"))
        if not isinstance(record, dict) or "request" not in record:
            continue
        path = record["request"]["path"].replace(f"/{ORG}/", f"/{org}/")
        path = path.removesuffix(f"/{ORG}") + (f"/{org}" if path.endswith(f"/{ORG}") else "")
        found[(path, record["request"]["params"].get("role"))] = record["body"]
    return found


class GitHubTarget:
    def __init__(
        self,
        org: str = ORG,
        *,
        others: tuple[str, ...] = (),
        properties: Mapping[str, dict[str, Any]] | None = None,
        members: Mapping[str, str] | None = None,
        planted: bool = False,
        refused: tuple[str, ...] = (),
        **settings: Any,
    ) -> None:
        self.org = org
        # Paths GitHub refuses with 401, as a token without the scope would (ADR-062).
        self.refused = {path.replace("{org}", org) for path in refused}
        self.others = others
        # login -> role (admin or member); the org has no SAML SSO, like the POC's trial org.
        self.members = dict(members or {"owner-gh": "admin"})
        self.settings: dict[str, Any] = {
            **fixture("get_org")["body"],
            **NEW_ORG,
            "login": org,
            **settings,
        }
        self.properties: dict[str, dict[str, Any]] = dict(properties or {})
        self.requests: list[httpx.Request] = []
        # The org with doc 10, 9.1's planted cases, as the target skills recorded it (ADR-055).
        self.planted = planted_reads(org) if planted else {}
        # Teams the plan's execution creates (doc 10, 12.2; ADR-068), beside the planted ones, as
        # GitHub's REST API answers for them; a slug in refuse_teams is refused with 422.
        self.created_teams: dict[str, dict[str, Any]] = {}
        self.team_members: dict[str, dict[str, str]] = {}
        self.refuse_teams: set[str] = set()
        # GitHub Enterprise Importer (ADR-070): its GraphQL and log links; the repositories it
        # imports are this org's, with their property values.
        self.gei = GeiGitHub(real_now)
        self.git = FakeGit()
        self.repo_properties: dict[str, dict[str, Any]] = {}
        self.repo_settings: dict[str, dict[str, Any]] = {}
        self.empty_repos: set[str] = set()
        self.readmes: dict[str, str] = {}
        # L4 (ADR-071): each repository's direct collaborators and invitations (login -> role),
        # its .github/CODEOWNERS by branch, and the pull requests that carried it.
        self.collaborators: dict[str, dict[str, str]] = {}
        self.repo_invitations: dict[str, dict[str, str]] = {}
        self.codeowners: dict[str, dict[str, str]] = {}
        self.pulls: dict[str, dict[int, str]] = {}
        self.merged: list[tuple[str, int]] = []
        # L5 (ADR-072): rulesets the plan writes, by place ("org" or the repository).
        self.rulesets: dict[str, dict[int, dict[str, Any]]] = {}
        # L9 (ADR-076): webhooks by place ("" for the organization, else the repository), as
        # GitHub's REST API holds them; one per receiver URL in a place.
        self.webhooks: dict[str, dict[int, dict[str, Any]]] = {}

    # A GraphQL query is a POST that reads (the SAML identities, ADR-053).
    def writes(self) -> list[tuple[str, str]]:
        return [
            (r.method, r.url.path)
            for r in self.requests
            if r.method != "GET" and r.url.path != "/graphql"
        ]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path in self.refused:
            return httpx.Response(401, json={"message": "Bad credentials"})
        prefix = f"/orgs/{self.org}/properties/schema/"
        if path == "/meta":
            return replayed("meta")
        if path == f"/orgs/{self.org}":
            if request.method == "PATCH":
                self.settings.update(json.loads(request.content))
            return httpx.Response(200, json=self.settings)
        if path.startswith(prefix):
            return self._property(request, path.removeprefix(prefix))
        if request.url.host in (self.gei.log_host, self.gei.storage_host) or (
            path == "/graphql" and b"samlIdentityProvider" not in request.content
        ):
            return self.gei(request)
        if path == f"/orgs/{self.org}/repos" and request.method == "POST":
            # A placeholder repository (ADR-070): created empty, its README written next.
            name = json.loads(request.content)["name"]
            self.gei.repos.add(name)
            self.empty_repos.add(name)
            return httpx.Response(201, json={"name": name, "full_name": f"{self.org}/{name}"})
        if (hook := self._webhook(request)) is not None:
            return hook
        if (ruleset := self._ruleset(request)) is not None:
            return ruleset
        if (access := self._access(request)) is not None:
            return access
        if (repo := self._imported(request)) is not None:
            return repo
        if (team := self._team_write(request)) is not None:
            return team
        if request.method == "GET" and (read := self._snapshot(request)) is not None:
            return read
        if path == f"/orgs/{self.org}/members":
            role = request.url.params.get("role")
            found = [{"login": login, "id": n + 1} for n, (login, r) in
                     enumerate(sorted(self.members.items())) if r == role]  # fmt: skip
            return httpx.Response(200, json=found)
        if path == "/graphql":
            return httpx.Response(200, json={"data": {"organization": {
                "samlIdentityProvider": None}}})  # fmt: skip
        other = path.removeprefix("/orgs/")
        if request.method == "GET" and other in self.others:
            return httpx.Response(200, json={**self.settings, "login": other})
        return replayed("property_missing")

    # Rulesets the plan writes, beside the planted ones the recordings list (ADR-072).
    def _ruleset(self, request: httpx.Request) -> httpx.Response | None:
        path, method = request.url.path, request.method
        org_base = f"/orgs/{self.org}/rulesets"
        repo_prefix = f"/repos/{self.org}/"
        if path == org_base or path.startswith(org_base + "/"):
            place, rest = "org", path.removeprefix(org_base)
            listing = (org_base, None)
        elif path.startswith(repo_prefix) and "/rulesets" in path:
            name, _, tail = path.removeprefix(repo_prefix).partition("/")
            if not tail.startswith("rulesets"):
                return None
            place, rest = name, tail.removeprefix("rulesets")
            listing = (path.split("/rulesets")[0] + "/rulesets", None)
        else:
            return None
        made = self.rulesets.setdefault(place, {})
        body = json.loads(request.content) if request.content else {}
        if rest == "" and method == "POST":
            number = 700_000 + sum(len(v) for v in self.rulesets.values())
            made[number] = {**body, "id": number}
            return httpx.Response(201, json=made[number])
        if rest == "" and method == "GET":
            planted = self.planted.get(listing, []) if self.planted else []
            listed = [*planted, *({"id": n, "name": b["name"]} for n, b in made.items())]
            return httpx.Response(200, json=listed)
        found = int(rest.strip("/")) if rest.strip("/").isdigit() else None
        if found is None or found not in made:
            return None
        if method == "PUT":
            made[found] = {**body, "id": found}
        return httpx.Response(200, json=made[found])

    # Direct collaborators and CODEOWNERS through a pull request, on any repository (ADR-071).
    def _webhook(self, request: httpx.Request) -> httpx.Response | None:
        path, method = request.url.path, request.method
        org_hooks, repo_prefix = f"/orgs/{self.org}/hooks", f"/repos/{self.org}/"
        if path.startswith(org_hooks):
            place, rest = "", path.removeprefix(org_hooks)
        elif path.startswith(repo_prefix) and "/hooks" in path:
            place, _, rest = path.removeprefix(repo_prefix).partition("/hooks")
        else:
            return None
        hooks = self.webhooks.setdefault(place, {})
        body = json.loads(request.content) if request.content else {}
        if rest == "" and method == "GET":
            return httpx.Response(200, json=list(hooks.values()))
        if rest == "" and method == "POST":
            if any(h["config"]["url"] == body["config"]["url"] for h in hooks.values()):
                return httpx.Response(422, json={"message": "Hook already exists"})
            hook_id = len(self.webhooks) * 1000 + len(hooks) + 1
            hooks[hook_id] = {"id": hook_id, **body}
            return httpx.Response(201, json=hooks[hook_id])
        hook_id = int(rest.strip("/"))
        if method == "PATCH" and hook_id in hooks:
            hooks[hook_id] = {**hooks[hook_id], **body, "id": hook_id}
            return httpx.Response(200, json=hooks[hook_id])
        return httpx.Response(404, json={"message": "Not Found"})

    def _access(self, request: httpx.Request) -> httpx.Response | None:
        prefix = f"/repos/{self.org}/"
        if not request.url.path.startswith(prefix):
            return None
        name, _, rest = request.url.path.removeprefix(prefix).partition("/")
        method = request.method
        body = json.loads(request.content) if request.content else {}
        if rest == "collaborators":
            listed = [
                {"login": k, "role_name": v} for k, v in self.collaborators.get(name, {}).items()
            ]
            return httpx.Response(200, json=listed)
        if rest == "invitations":
            invited = [{"invitee": {"login": k}, "permissions": v}
                       for k, v in self.repo_invitations.get(name, {}).items()]  # fmt: skip
            return httpx.Response(200, json=invited)
        if rest.startswith("collaborators/") and method == "PUT":
            role = {"pull": "read", "push": "write"}.get(body["permission"], body["permission"])
            self.repo_invitations.setdefault(name, {})[rest.split("/", 1)[1]] = role
            return httpx.Response(201, json={"id": 1})
        files = self.codeowners.setdefault(name, {})
        default = self.repo_settings.get(name, {}).get("default_branch", "main")
        if rest == "contents/.github/CODEOWNERS":
            if method == "PUT":
                files[body["branch"]] = base64.b64decode(body["content"]).decode()
                return httpx.Response(201, json={"content": {"path": ".github/CODEOWNERS"}})
            branch = request.url.params.get("ref", default)
            if branch not in files:
                return httpx.Response(404, json={"message": "Not Found"})
            text = base64.b64encode(files[branch].encode()).decode()
            return httpx.Response(200, json={"content": text, "sha": f"blob-{branch}"})
        if rest.startswith("git/ref/heads/"):
            branch = rest.removeprefix("git/ref/heads/")
            known = branch == default or branch in files
            if not known:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json={"object": {"sha": f"sha-{branch}"}})
        if rest == "git/refs" and method == "POST":
            branch = body["ref"].removeprefix("refs/heads/")
            if default in files:
                files[branch] = files[default]
            return httpx.Response(201, json={"ref": body["ref"]})
        if rest.startswith("git/refs/heads/") and method == "DELETE":
            files.pop(rest.removeprefix("git/refs/heads/"), None)
            return httpx.Response(204)
        pulls = self.pulls.setdefault(name, {})
        if rest == "pulls":
            if method == "POST":
                pulls[len(pulls) + 1] = body["head"]
                return httpx.Response(201, json={"number": len(pulls)})
            merged = {n for r, n in self.merged if r == name}
            return httpx.Response(200, json=[{"number": n} for n in pulls if n not in merged])
        if rest.startswith("pulls/") and rest.endswith("/merge"):
            number = int(rest.split("/")[1])
            files[default] = files[pulls[number]]
            self.merged.append((name, number))
            return httpx.Response(200, json={"merged": True})
        return None

    # A repository GEI imported: found, with a branch, and its property values set and read.
    def _imported(self, request: httpx.Request) -> httpx.Response | None:
        rest = request.url.path.removeprefix(f"/repos/{self.org}/").split("/")
        if not request.url.path.startswith(f"/repos/{self.org}/") or rest[0] not in self.gei.repos:
            return None
        name = rest[0]
        if len(rest) == 1:
            settings = self.repo_settings.setdefault(name, {"default_branch": "main",
                                                            "archived": False})  # fmt: skip
            if request.method == "PATCH":
                settings.update(json.loads(request.content))
            return httpx.Response(200, json={"name": name, "full_name": f"{self.org}/{name}",
                                             **settings})  # fmt: skip
        if rest[1:] == ["branches"]:
            return httpx.Response(200, json=[] if name in self.empty_repos else [{"name": "main"}])
        if rest[1:] == ["contents", "README.md"]:
            if request.method == "PUT":
                self.readmes[name] = json.loads(request.content)["content"]
                self.empty_repos.discard(name)
                return httpx.Response(201, json={"content": {"path": "README.md"}})
            if name not in self.readmes:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json={"path": "README.md", "content": self.readmes[name]})
        if rest[1:] == ["properties", "values"]:
            values = self.repo_properties.setdefault(name, {})
            if request.method == "PATCH":
                for item in json.loads(request.content)["properties"]:
                    values[item["property_name"]] = item["value"]
            listed = [{"property_name": k, "value": v} for k, v in sorted(values.items())]
            return httpx.Response(200, json=listed)
        return None

    def _listed_teams(self) -> list[dict[str, Any]]:
        planted = self.planted.get((f"/orgs/{self.org}/teams", None), []) if self.planted else []
        return [*planted, *self.created_teams.values()]

    # Creating a team and what is read of a created one; None leaves the request to the reads.
    def _team_write(self, request: httpx.Request) -> httpx.Response | None:
        base = f"/orgs/{self.org}/teams"
        path, method = request.url.path, request.method
        if path == base and method == "POST":
            body = json.loads(request.content)
            # GitHub's create takes parent_team_id as an integer only: null is refused (ADR-068).
            if "parent_team_id" in body and body["parent_team_id"] is None:
                return httpx.Response(422, json={"message": "Invalid request."})
            slug = body["name"]
            if slug in self.refuse_teams or any(t["slug"] == slug for t in self._listed_teams()):
                refusal = {"message": "Validation Failed", "errors": [{"code": "already_exists"}]}
                return httpx.Response(422, json=refusal)
            parent = next((t for t in self._listed_teams() if t.get("id") is not None
                           and t["id"] == body.get("parent_team_id")), None)  # fmt: skip
            self.created_teams[slug] = {
                "id": 900_000 + len(self.created_teams), "slug": slug, "name": slug,
                "privacy": body["privacy"],
                "parent": {"slug": parent["slug"], "id": parent["id"]} if parent else None,
            }  # fmt: skip
            return httpx.Response(201, json=self.created_teams[slug])
        if path == base and method == "GET" and self.created_teams:
            return httpx.Response(200, json=self._listed_teams())
        rest = path.removeprefix(base + "/").split("/")
        if not path.startswith(base + "/") or rest[0] not in self.created_teams:
            return None
        slug = rest[0]
        if len(rest) == 1 and method == "DELETE":
            del self.created_teams[slug]
            return httpx.Response(204)
        if len(rest) == 1:
            if method == "PATCH":
                self.created_teams[slug]["privacy"] = json.loads(request.content)["privacy"]
            return httpx.Response(200, json=self.created_teams[slug])
        if rest[1] == "members":
            role = request.url.params.get("role")
            found = [{"login": login} for login, r in self.team_members.get(slug, {}).items()
                     if r == role]  # fmt: skip
            return httpx.Response(200, json=found)
        if rest[1] == "memberships" and method == "PUT":
            role = json.loads(request.content)["role"]
            self.team_members.setdefault(slug, {})[rest[2]] = role
            return httpx.Response(200, json={"role": role, "state": "active"})
        if rest[1] == "repos":
            return httpx.Response(200, json=[])
        return None

    # The snapshot's reads: the planted org's recordings, or an empty org whose property schema
    # is what the foundation wrote.
    def _snapshot(self, request: httpx.Request) -> httpx.Response | None:
        path, role = request.url.path, request.url.params.get("role")
        if self.planted and (path, role) in self.planted:
            return httpx.Response(200, json=self.planted[(path, role)])
        if self.planted and (one := self._planted_one(path)) is not None:
            return httpx.Response(200, json=one)
        if path == f"/orgs/{self.org}/properties/schema":
            return httpx.Response(200, json=list(self.properties.values()))
        # Every organization has GitHub's default issue types (ADR-069).
        if path == f"/orgs/{self.org}/issue-types":
            return httpx.Response(200, json=planted_reads(self.org)[(path, None)])
        empty = (
            f"/orgs/{self.org}/{kind}" for kind in ("teams", "repos", "rulesets", "invitations")
        )
        return httpx.Response(200, json=[]) if path in empty else None

    # A dry run's GET of one planted repository or team, as its recorded listing holds it.
    def _planted_one(self, path: str) -> dict[str, Any] | None:
        lists = {f"/repos/{self.org}/": ("repos", "name"),
                 f"/orgs/{self.org}/teams/": ("teams", "slug")}  # fmt: skip
        for prefix, (kind, field) in lists.items():
            name = path.removeprefix(prefix)
            if path.startswith(prefix) and "/" not in name:
                listed = self.planted.get((f"/orgs/{self.org}/{kind}", None), [])
                return next((item for item in listed if item.get(field) == name), None)
        return None

    def _property(self, request: httpx.Request, name: str) -> httpx.Response:
        if request.method == "PUT":
            self.properties[name] = {
                "property_name": name,
                "source_type": "organization",
                **json.loads(request.content),
            }
        found = self.properties.get(name)
        if found is None:
            return replayed("property_missing")
        return httpx.Response(200, json=found)
