import base64
import json
import re
from typing import Any

import httpx
import pytest
from ado_replay import SERVICE
from github_replay import github_client
from urmp_contracts.base import ContractModel
from urmp_contracts.envelopes import ToolErrorCode, WouldAction, WouldResult
from urmp_contracts.tools.sandbox import (
    SandboxBranch,
    SandboxCheck,
    SandboxFile,
    SandboxForcePush,
    SandboxMerge,
    SandboxPull,
    SandboxRepo,
    SandboxResult,
)
from urmp_gateway.errors import GatewayError
from urmp_gateway.registry import ToolContext, ToolRegistry
from urmp_gateway.toolboxes.github import GITHUB_TOOLS

pytestmark = pytest.mark.unit

# The rule sandbox's tools (doc 10, 11.3; ADR-065) against a small stateful GitHub. Refusals are
# GitHub's documented answers: a ruleset violation is a 409 or 422 whose message names the rule;
# an unmergeable pull request is a 405.
REGISTRY = ToolRegistry.from_specs(GITHUB_TOOLS)
ORG, REPO = "contoso-sandbox", "urmp-sbx-0123456789"
R = f"/repos/{ORG}/{REPO}"
VIOLATION = {"message": "Repository rule violations found", "errors": ["file path is restricted"]}


class Hub:
    def __init__(self) -> None:
        self.repos: set[str] = set()
        self.refs: dict[str, str] = {}
        self.commits: dict[str, dict[str, Any]] = {}
        self.files: dict[tuple[str, str], int] = {}
        self.pulls: list[dict[str, Any]] = []
        self.refuse_paths: set[str] = set()
        self.refuse_branches: set[str] = set()
        self.refuse_force = False
        self.unmergeable_into: set[str] = set()
        self.stale_conflict = False

    def commit(self, parents: list[str]) -> str:
        sha = f"c{len(self.commits) + 1:039d}"
        self.commits[sha] = {
            "sha": sha,
            "tree": {"sha": "t1"},
            "parents": [{"sha": p} for p in parents],
        }
        return sha

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        body = json.loads(request.content) if request.content else None
        for pattern, handler in self.routes():
            match = re.fullmatch(pattern, path)
            if match:
                found: httpx.Response = handler(method, body, request, *match.groups())
                return found
        return httpx.Response(404, json={"message": "Not Found"})

    def routes(self) -> list[tuple[str, Any]]:
        return [
            (f"/orgs/{ORG}/repos", self.create_repo),
            (R, self.repo),
            (f"{R}/git/ref/heads/(.+)", self.ref),
            (f"{R}/git/refs", self.new_ref),
            (f"{R}/git/refs/heads/(.+)", self.move_ref),
            (f"{R}/git/commits", self.new_commit),
            (f"{R}/git/commits/([^/]+)", self.get_commit),
            (f"{R}/contents/(.+)", self.contents),
            (f"{R}/pulls", self.pull_list),
            (f"{R}/pulls/(\\d+)", self.pull),
            (f"{R}/pulls/(\\d+)/merge", self.merge),
            (f"{R}/commits/([^/]+)/check-runs", self.checks),
        ]

    def create_repo(self, method: str, body: Any, request: httpx.Request) -> httpx.Response:
        if body["name"] in self.repos:
            return httpx.Response(422, json={"message": "name already exists on this account"})
        self.repos.add(body["name"])
        self.refs["main"] = self.commit([])
        return httpx.Response(201, json={"name": body["name"]})

    def repo(self, method: str, body: Any, request: httpx.Request) -> httpx.Response:
        if REPO not in self.repos:
            return httpx.Response(404, json={"message": "Not Found"})
        if method == "DELETE":
            self.repos.discard(REPO)
            return httpx.Response(204)
        return httpx.Response(200, json={"name": REPO})

    def ref(self, method: str, body: Any, request: httpx.Request, branch: str) -> httpx.Response:
        if branch not in self.refs:
            return httpx.Response(404, json={"message": "Not Found"})
        return httpx.Response(200, json={"object": {"sha": self.refs[branch]}})

    def new_ref(self, method: str, body: Any, request: httpx.Request) -> httpx.Response:
        branch = body["ref"].removeprefix("refs/heads/")
        if branch in self.refuse_branches:
            errors = ["Cannot create ref due to creations being restricted."]
            return httpx.Response(
                422, json={"message": "Repository rule violations found", "errors": errors}
            )
        self.refs[branch] = body["sha"]
        return httpx.Response(201, json={"ref": body["ref"]})

    def move_ref(
        self, method: str, body: Any, request: httpx.Request, branch: str
    ) -> httpx.Response:
        if self.refuse_force and body.get("force"):
            errors = ["Cannot force-push to this branch"]
            return httpx.Response(
                422, json={"message": "Repository rule violations found", "errors": errors}
            )
        self.refs[branch] = body["sha"]
        return httpx.Response(200, json={"object": {"sha": body["sha"]}})

    def new_commit(self, method: str, body: Any, request: httpx.Request) -> httpx.Response:
        return httpx.Response(201, json={"sha": self.commit(body["parents"])})

    def get_commit(
        self, method: str, body: Any, request: httpx.Request, sha: str
    ) -> httpx.Response:
        if sha not in self.commits:
            return httpx.Response(404, json={"message": "Not Found"})
        return httpx.Response(200, json=self.commits[sha])

    def contents(self, method: str, body: Any, request: httpx.Request, path: str) -> httpx.Response:
        if method == "GET":
            branch = request.url.params.get("ref", "main")
            size = self.files.get((branch, path))
            if size is None:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json={"path": path, "size": size})
        if self.stale_conflict:
            return httpx.Response(409, json={"message": "is at abc but expected def"})
        if path in self.refuse_paths:
            return httpx.Response(409, json=VIOLATION)
        size = len(base64.b64decode(body["content"]))
        self.files[(body["branch"], path)] = size
        self.refs[body["branch"]] = self.commit([self.refs[body["branch"]]])
        return httpx.Response(201, json={"content": {"path": path}})

    def pull_list(self, method: str, body: Any, request: httpx.Request) -> httpx.Response:
        if method == "POST":
            self.pulls.append({"number": len(self.pulls) + 1, "head": body["head"],
                               "base": body["base"], "state": "open", "merged_at": None,
                               "mergeable": True})  # fmt: skip
            return httpx.Response(201, json=self.pulls[-1])
        params = request.url.params
        head = params["head"].split(":", 1)[1]
        found = [p for p in self.pulls if p["state"] == params["state"]
                 and p["head"] == head and p["base"] == params["base"]]  # fmt: skip
        return httpx.Response(200, json=found)

    def pull(self, method: str, body: Any, request: httpx.Request, number: str) -> httpx.Response:
        return httpx.Response(200, json=self.pulls[int(number) - 1])

    def merge(self, method: str, body: Any, request: httpx.Request, number: str) -> httpx.Response:
        pull = self.pulls[int(number) - 1]
        if pull["base"] in self.unmergeable_into:
            return httpx.Response(
                405,
                json={
                    "message": "At least 1 approving review is required by reviewers with "
                    "write access."
                },
            )
        pull.update(state="closed", merged_at="2026-12-10T09:00:00Z")
        return httpx.Response(200, json={"merged": True})

    def checks(self, method: str, body: Any, request: httpx.Request, ref: str) -> httpx.Response:
        name = request.url.params["check_name"]
        runs = [{"name": name, "conclusion": "success"}] if name == "work-item-linked" else []
        return httpx.Response(200, json={"check_runs": runs})


def ctx(hub: Hub, name: str) -> ToolContext:
    spec = REGISTRY.get(name)
    assert spec is not None
    return ToolContext(caller=SERVICE, tool=spec.name, endpoint_class=spec.endpoint_class,
                       clients={"github": github_client(hub)})  # fmt: skip


async def run(hub: Hub, name: str, args: ContractModel) -> SandboxResult:
    spec = REGISTRY.get(name)
    assert spec is not None
    found = await spec.fn(ctx(hub, name), args)
    assert isinstance(found, SandboxResult)
    return found


async def plan(hub: Hub, name: str, args: ContractModel) -> WouldResult:
    spec = REGISTRY.get(name)
    assert spec is not None
    assert spec.dry_run is not None
    return await spec.dry_run(ctx(hub, name), args)


def ready() -> Hub:
    hub = Hub()
    hub.repos.add(REPO)
    hub.refs["main"] = hub.commit([])
    return hub


REPO_ARGS = SandboxRepo(org=ORG, repo=REPO)


def file(path: str = "urmp/ok.txt", size: int = 16, branch: str = "main") -> SandboxFile:
    return SandboxFile(org=ORG, repo=REPO, branch=branch, path=path, size_bytes=size)


class TestRepositories:
    async def test_create_then_create_again_is_one_repository(self) -> None:
        hub = Hub()
        assert (await run(hub, "github.sandbox.create_repo", REPO_ARGS)).outcome == "created"
        assert (await plan(hub, "github.sandbox.create_repo", REPO_ARGS)).would is WouldAction.NOOP
        again = await run(hub, "github.sandbox.create_repo", REPO_ARGS)
        assert (again.outcome, again.detail) == ("created", "it existed already")

    async def test_delete_then_delete_again_is_absent(self) -> None:
        hub = ready()
        assert (await run(hub, "github.sandbox.delete_repo", REPO_ARGS)).outcome == "deleted"
        assert (await run(hub, "github.sandbox.delete_repo", REPO_ARGS)).outcome == "absent"
        assert (await plan(hub, "github.sandbox.delete_repo", REPO_ARGS)).would is WouldAction.NOOP


class TestPushes:
    async def test_an_accepted_file_is_found_by_its_read_back(self) -> None:
        hub = ready()
        assert (await run(hub, "github.sandbox.put_file", file(size=1024))).outcome == "accepted"
        assert (await run(hub, "github.sandbox.find_file", file(size=1024))).outcome == "accepted"
        assert (
            await plan(hub, "github.sandbox.put_file", file(size=1024))
        ).would is WouldAction.NOOP

    async def test_a_rule_refusal_is_an_observation_with_githubs_reason(self) -> None:
        hub = ready()
        hub.refuse_paths.add("urmp/CON")
        found = await run(hub, "github.sandbox.put_file", file("urmp/CON"))
        assert (found.outcome, found.status) == ("refused", 409)
        assert found.detail == "Repository rule violations found file path is restricted"

    async def test_a_conflict_that_is_not_a_rule_is_an_error(self) -> None:
        hub = ready()
        hub.stale_conflict = True
        with pytest.raises(GatewayError) as caught:
            await run(hub, "github.sandbox.put_file", file())
        assert caught.value.code is ToolErrorCode.PROVIDER_REJECTED

    async def test_a_restricted_branch_creation_is_refused(self) -> None:
        hub = ready()
        hub.refuse_branches.add("urmp-sandbox-new")
        args = SandboxBranch(org=ORG, repo=REPO, branch="urmp-sandbox-new", start="main")
        assert (await run(hub, "github.sandbox.create_branch", args)).outcome == "refused"
        allowed = args.model_copy(update={"branch": "urmp-sandbox-open"})
        assert (await run(hub, "github.sandbox.create_branch", allowed)).outcome == "accepted"
        assert (await plan(hub, "github.sandbox.create_branch", allowed)).would is WouldAction.NOOP

    async def test_a_force_push_rewrites_history_unless_refused(self) -> None:
        hub = ready()
        hub.refs["main"] = hub.commit([hub.refs["main"]])
        args = SandboxForcePush(org=ORG, repo=REPO, branch="main")
        assert (await run(hub, "github.sandbox.force_push", args)).outcome == "accepted"
        assert hub.commits[hub.refs["main"]]["parents"] == []
        assert (await plan(hub, "github.sandbox.force_push", args)).would is WouldAction.NOOP
        hub.refuse_force = True
        hub.refs["main"] = hub.commit([hub.refs["main"]])
        assert (await run(hub, "github.sandbox.force_push", args)).outcome == "refused"


class TestPullRequests:
    async def test_a_merge_the_rule_blocks_is_blocked_with_githubs_reason(self) -> None:
        hub = ready()
        hub.unmergeable_into.add("main")
        hub.refs["change"] = hub.refs["main"]
        pull = SandboxPull(org=ORG, repo=REPO, head="change", base="main", title="t")
        assert (await run(hub, "github.sandbox.open_pr", pull)).outcome == "opened"
        assert (await plan(hub, "github.sandbox.open_pr", pull)).would is WouldAction.NOOP
        merge = SandboxMerge(org=ORG, repo=REPO, head="change", base="main")
        found = await run(hub, "github.sandbox.merge_pr", merge)
        assert (found.outcome, found.status) == ("blocked", 405)
        assert found.detail is not None
        assert "approving review" in found.detail

    async def test_a_merge_into_an_open_branch_merges_once(self) -> None:
        hub = ready()
        merge = SandboxMerge(org=ORG, repo=REPO, head="change", base="open")
        await run(
            hub,
            "github.sandbox.open_pr",
            SandboxPull(org=ORG, repo=REPO, head="change", base="open", title="t"),
        )
        assert (await run(hub, "github.sandbox.merge_pr", merge)).outcome == "merged"
        assert (await run(hub, "github.sandbox.find_merge", merge)).outcome == "merged"
        assert (await plan(hub, "github.sandbox.merge_pr", merge)).would is WouldAction.NOOP

    async def test_merging_with_no_open_pull_request_is_not_found(self) -> None:
        with pytest.raises(GatewayError) as caught:
            await run(ready(), "github.sandbox.merge_pr",
                      SandboxMerge(org=ORG, repo=REPO, head="x", base="main"))  # fmt: skip
        assert caught.value.code is ToolErrorCode.NOT_FOUND


async def test_a_check_is_read_by_name() -> None:
    hub = ready()
    found = await run(
        hub,
        "github.sandbox.read_check",
        SandboxCheck(org=ORG, repo=REPO, ref="main", name="work-item-linked"),
    )
    assert found.outcome == "success"
    missing = await run(hub, "github.sandbox.read_check",
                        SandboxCheck(org=ORG, repo=REPO, ref="main", name="other"))  # fmt: skip
    assert missing.outcome == "missing"
