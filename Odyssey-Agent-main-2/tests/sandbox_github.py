import base64
import fnmatch
import json
import re
from collections.abc import Callable
from datetime import datetime
from typing import Any

import httpx
from ado_replay import fixed_now
from gateway_fakes import StaticSource
from urmp_gateway.pipeline.creds import CredentialBroker, CredentialPurpose
from urmp_gateway.pipeline.rates import RATE_LIMITS, InMemoryBudgetStore, RateLimiter
from urmp_gateway.toolboxes.http import GitHubDialect, ProviderHttp

# The sandbox org's GitHub for the rule validation tests (doc 10, 11.3; ADR-065): repositories,
# branches, commits, files, pull requests and rulesets, with the rulesets enforced as GitHub's
# documentation describes, so a scenario's expectation meets a real refusal. The live run in the
# sandbox org is the check that GitHub agrees.
SANDBOX_ORG = "contoso-sandbox"
VIOLATION = "Repository rule violations found"
# What GitHub's REST API requires of these rule types: a ruleset missing one is refused with 422,
# as the sandbox org answered live (ADR-066).
REQUIRED_PARAMETERS = {
    "pull_request": {"required_approving_review_count", "dismiss_stale_reviews_on_push",
                     "require_code_owner_review", "require_last_push_approval",
                     "required_review_thread_resolution"},
    "required_status_checks": {"required_status_checks", "strict_required_status_checks_policy"},
}  # fmt: skip


def _invalid(ruleset: dict[str, Any]) -> httpx.Response | None:
    for rule in ruleset.get("rules", []):
        missing = REQUIRED_PARAMETERS.get(rule["type"], set()) - set(rule.get("parameters") or {})
        if missing:
            errors = [f"missing {', '.join(sorted(missing))}"]
            return httpx.Response(422, json={"message": "Invalid request.", "errors": errors})
    return None


def _glob(pattern: str, path: str) -> bool:
    # GitHub's fnmatch with ** spanning directories, and a leading **/ also matching the root.
    if fnmatch.fnmatch(path, pattern.replace("**/", "*/").replace("**", "*")):
        return True
    return pattern.startswith("**/") and fnmatch.fnmatch(path, pattern[3:])


class Repo:
    def __init__(self, hub: "SandboxGitHub") -> None:
        self.refs: dict[str, str] = {"main": hub.commit([])}
        self.files: dict[tuple[str, str], int] = {}
        self.pulls: list[dict[str, Any]] = []
        self.rulesets: dict[int, dict[str, Any]] = {}


class SandboxGitHub:
    def __init__(self) -> None:
        self.repos: dict[str, Repo] = {}
        self.commits: dict[str, dict[str, Any]] = {}
        self.created: list[str] = []
        self.deleted: list[str] = []
        # Set to refuse every ruleset write, as GitHub does for a ruleset it cannot take: the
        # validation's setup fails and no case runs.
        self.refuse_rulesets = False

    def commit(self, parents: list[str]) -> str:
        sha = f"{len(self.commits) + 1:040x}"
        self.commits[sha] = {"sha": sha, "tree": {"sha": "tree-1"},
                             "parents": [{"sha": p} for p in parents]}  # fmt: skip
        return sha

    # ---- rule enforcement ------------------------------------------------------------------
    def _active(self, repo: Repo, target: str, branch: str | None) -> list[dict[str, Any]]:
        found = []
        for ruleset in repo.rulesets.values():
            if ruleset["enforcement"] != "active" or ruleset["target"] != target:
                continue
            include = ruleset.get("conditions", {}).get("ref_name", {}).get("include", [])
            if target == "branch" and branch is not None and not self._covers(include, branch):
                continue
            found += ruleset["rules"]
        return found

    @staticmethod
    def _covers(include: list[str], branch: str) -> bool:
        names = {"~DEFAULT_BRANCH": "main", "~ALL": branch}
        return any(names.get(p, p.removeprefix("refs/heads/")) in (branch, "*") for p in include)

    def _push_refusal(self, repo: Repo, branch: str, path: str, size: int) -> str | None:
        for rule in self._active(repo, "push", None):
            params = rule.get("parameters", {})
            kind = rule["type"]
            if kind == "file_path_restriction" and any(
                _glob(p, path) for p in params["restricted_file_paths"]
            ):
                return f"{path}: file path is restricted"
            if kind == "max_file_size" and size > params["max_file_size"] * 1024 * 1024:
                return f"{path}: file is larger than {params['max_file_size']} MB"
            if kind == "max_file_path_length" and len(path) > params["max_file_path_length"]:
                return f"{path}: path is longer than {params['max_file_path_length']}"
        if any(r["type"] == "update" for r in self._active(repo, "branch", branch)):
            return f"Cannot update this protected ref {branch}"
        return None

    # ---- routing ----------------------------------------------------------------------------
    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        path = request.url.path
        for pattern, handler in self.routes():
            match = re.fullmatch(pattern, path)
            if match:
                found: httpx.Response = handler(request, body, *match.groups())
                return found
        return httpx.Response(404, json={"message": "Not Found"})

    def routes(self) -> list[tuple[str, Callable[..., httpx.Response]]]:
        r = f"/repos/{SANDBOX_ORG}/([^/]+)"
        return [
            (f"/orgs/{SANDBOX_ORG}/repos", self.org_repos),
            (f"/orgs/{SANDBOX_ORG}/teams", lambda req, body: httpx.Response(200, json=[])),
            (r, self.repo),
            (f"{r}/rulesets", self.ruleset_list),
            (f"{r}/rulesets/(\\d+)", self.ruleset),
            (f"{r}/git/ref/heads/(.+)", self.ref),
            (f"{r}/git/refs", self.new_ref),
            (f"{r}/git/refs/heads/(.+)", self.move_ref),
            (f"{r}/git/commits", self.new_commit),
            (f"{r}/git/commits/([^/]+)", self.get_commit),
            (f"{r}/contents/(.+)", self.contents),
            (f"{r}/pulls", self.pull_list),
            (f"{r}/pulls/(\\d+)", self.pull),
            (f"{r}/pulls/(\\d+)/merge", self.merge),
            (f"{r}/commits/([^/]+)/check-runs", self.checks),
        ]

    def _repo(self, name: str) -> Repo | None:
        return self.repos.get(name)

    def org_repos(self, request: httpx.Request, body: Any) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[{"name": n} for n in self.repos])
        if body["name"] in self.repos:
            return httpx.Response(422, json={"message": "name already exists on this account"})
        self.repos[body["name"]] = Repo(self)
        self.created.append(body["name"])
        return httpx.Response(201, json={"name": body["name"]})

    def repo(self, request: httpx.Request, body: Any, name: str) -> httpx.Response:
        if name not in self.repos:
            return httpx.Response(404, json={"message": "Not Found"})
        if request.method == "DELETE":
            del self.repos[name]
            self.deleted.append(name)
            return httpx.Response(204)
        return httpx.Response(200, json={"name": name})

    def ruleset_list(self, request: httpx.Request, body: Any, name: str) -> httpx.Response:
        repo = self._repo(name)
        if repo is None:
            return httpx.Response(404, json={"message": "Not Found"})
        if request.method == "POST":
            if self.refuse_rulesets:
                return httpx.Response(422, json={"message": "Validation Failed"})
            if (refused := _invalid(body)) is not None:
                return refused
            number = len(repo.rulesets) + 1
            repo.rulesets[number] = {**body, "id": number}
            return httpx.Response(201, json=repo.rulesets[number])
        summaries = [{"id": n, "name": r["name"]} for n, r in repo.rulesets.items()]
        return httpx.Response(200, json=summaries)

    def ruleset(self, request: httpx.Request, body: Any, name: str, number: str) -> httpx.Response:
        repo = self._repo(name)
        if repo is None or int(number) not in repo.rulesets:
            return httpx.Response(404, json={"message": "Not Found"})
        if request.method == "PUT":
            if (refused := _invalid(body)) is not None:
                return refused
            repo.rulesets[int(number)] = {**body, "id": int(number)}
        return httpx.Response(200, json=repo.rulesets[int(number)])

    def ref(self, request: httpx.Request, body: Any, name: str, branch: str) -> httpx.Response:
        repo = self._repo(name)
        if repo is None or branch not in repo.refs:
            return httpx.Response(404, json={"message": "Not Found"})
        return httpx.Response(200, json={"object": {"sha": repo.refs[branch]}})

    def new_ref(self, request: httpx.Request, body: Any, name: str) -> httpx.Response:
        repo = self._repo(name)
        assert repo is not None
        branch = body["ref"].removeprefix("refs/heads/")
        if any(r["type"] == "creation" for r in self._active(repo, "branch", branch)):
            return httpx.Response(422, json={"message": VIOLATION, "errors": [
                "Cannot create ref due to creations being restricted."]})  # fmt: skip
        repo.refs[branch] = body["sha"]
        return httpx.Response(201, json={"ref": body["ref"]})

    def move_ref(self, request: httpx.Request, body: Any, name: str, branch: str) -> httpx.Response:
        repo = self._repo(name)
        assert repo is not None
        rules = {r["type"] for r in self._active(repo, "branch", branch)}
        if body.get("force") and "non_fast_forward" in rules:
            errors = ["Cannot force-push to this branch"]
            return httpx.Response(422, json={"message": VIOLATION, "errors": errors})
        repo.refs[branch] = body["sha"]
        return httpx.Response(200, json={"object": {"sha": body["sha"]}})

    def new_commit(self, request: httpx.Request, body: Any, name: str) -> httpx.Response:
        return httpx.Response(201, json={"sha": self.commit(body["parents"])})

    def get_commit(self, request: httpx.Request, body: Any, name: str, sha: str) -> httpx.Response:
        if sha not in self.commits:
            return httpx.Response(404, json={"message": "Not Found"})
        return httpx.Response(200, json=self.commits[sha])

    def contents(self, request: httpx.Request, body: Any, name: str, path: str) -> httpx.Response:
        repo = self._repo(name)
        if repo is None:
            return httpx.Response(404, json={"message": "Not Found"})
        if request.method == "GET":
            size = repo.files.get((request.url.params.get("ref", "main"), path))
            if size is None:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json={"path": path, "size": size})
        branch, size = body["branch"], len(base64.b64decode(body["content"]))
        refusal = self._push_refusal(repo, branch, path, size)
        if refusal is not None:
            return httpx.Response(409, json={"message": VIOLATION, "errors": [refusal]})
        repo.files[(branch, path)] = size
        repo.refs[branch] = self.commit([repo.refs[branch]])
        return httpx.Response(201, json={"content": {"path": path}})

    def pull_list(self, request: httpx.Request, body: Any, name: str) -> httpx.Response:
        repo = self._repo(name)
        assert repo is not None
        if request.method == "POST":
            repo.pulls.append({"number": len(repo.pulls) + 1, "head": body["head"],
                               "base": body["base"], "state": "open", "merged_at": None,
                               "mergeable": True})  # fmt: skip
            return httpx.Response(201, json=repo.pulls[-1])
        params = request.url.params
        head = params["head"].split(":", 1)[1]
        found = [p for p in repo.pulls if p["state"] == params["state"]
                 and p["head"] == head and p["base"] == params["base"]]  # fmt: skip
        return httpx.Response(200, json=found)

    def pull(self, request: httpx.Request, body: Any, name: str, number: str) -> httpx.Response:
        repo = self._repo(name)
        assert repo is not None
        return httpx.Response(200, json=repo.pulls[int(number) - 1])

    def merge(self, request: httpx.Request, body: Any, name: str, number: str) -> httpx.Response:
        repo = self._repo(name)
        assert repo is not None
        pull = repo.pulls[int(number) - 1]
        active = self._active(repo, "branch", pull["base"])
        rules = {r["type"] for r in active}
        method = body.get("merge_method", "merge")
        # No review is ever given in the sandbox, so a count above 0 blocks; so does a method
        # the rule leaves out.
        for rule in (r for r in active if r["type"] == "pull_request"):
            params = rule["parameters"]
            why = None
            if params["required_approving_review_count"] > 0:
                why = "At least 1 approving review is required by reviewers with write access."
            elif method not in params.get("allowed_merge_methods", [method]):
                why = f"Merge method {method} is not allowed on this branch."
            if why:
                return httpx.Response(405, json={"message": why})
        if "required_status_checks" in rules:
            return httpx.Response(405, json={"message": "Required status check is expected."})
        pull.update(state="closed", merged_at="2026-12-10T09:00:00Z")
        return httpx.Response(200, json={"merged": True})

    def checks(self, request: httpx.Request, body: Any, name: str, ref: str) -> httpx.Response:
        return httpx.Response(200, json={"check_runs": []})


def sandbox_client(hub: SandboxGitHub, clock: Callable[[], datetime] = fixed_now) -> ProviderHttp:
    limiter = RateLimiter(RATE_LIMITS, InMemoryBudgetStore(), clock)
    purpose = CredentialPurpose.GITHUB_SANDBOX
    broker = CredentialBroker({purpose: StaticSource(purpose, "fixture-sandbox-token")}, clock)
    http = httpx.AsyncClient(transport=httpx.MockTransport(hub))
    return ProviderHttp(GitHubDialect(credential=purpose), http, broker, limiter, clock)
