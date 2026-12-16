import base64
import json
import re
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from ado_replay import SERVICE
from github_replay import github_client
from urmp_contracts.base import ContractModel
from urmp_contracts.envelopes import ToolErrorCode, WouldAction, WouldResult
from urmp_contracts.tools.github import (
    CodeownersFile,
    CodeownersState,
    CollaboratorGrant,
    CollaboratorRef,
    CollaboratorState,
    OrgNameArgs,
    RepoRef,
)
from urmp_gateway.errors import GatewayError
from urmp_gateway.registry import ToolContext, ToolRegistry
from urmp_gateway.toolboxes.github import GITHUB_TOOLS

pytestmark = pytest.mark.unit

# Access at L4 (doc 10, 12.3; ADR-071): a person's direct permission, and CODEOWNERS through a
# pull request the platform merges, against GitHub's REST endpoints as a fake answers them.
ORG = "contoso-target"
REGISTRY = ToolRegistry.from_specs(GITHUB_TOOLS)
LINES = ("# Generated from Azure DevOps required reviewers by the migration (urmp)",
         "/src/Billing/ @payments-leads")  # fmt: skip


@dataclass
class Repo:
    default_branch: str = "main"
    # branch -> file text
    files: dict[str, str] = field(default_factory=dict)
    branches: set[str] = field(default_factory=lambda: {"main"})
    pulls: dict[int, str] = field(default_factory=dict)
    merged: list[int] = field(default_factory=list)
    protected: bool = False
    collaborators: dict[str, str] = field(default_factory=dict)
    invitations: dict[str, str] = field(default_factory=dict)


@dataclass
class Hub:
    repos: dict[str, Repo] = field(default_factory=dict)
    members: set[str] = field(default_factory=set)
    writes: list[tuple[str, str]] = field(default_factory=list)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        body = json.loads(request.content) if request.content else None
        if method != "GET":
            self.writes.append((method, path))
        if path == f"/orgs/{ORG}/repos":
            return httpx.Response(200, json=[{"name": n, "default_branch": r.default_branch}
                                             for n, r in self.repos.items()])  # fmt: skip
        match = re.fullmatch(rf"/repos/{ORG}/([^/]+)(/.*)?", path)
        if match is None or match.group(1) not in self.repos:
            return httpx.Response(404, json={"message": "Not Found"})
        repo, rest = self.repos[match.group(1)], match.group(2) or ""
        return self._repo(repo, rest, method, body, request)

    def _repo(self, repo: Repo, rest: str, method: str, body: Any,
              request: httpx.Request) -> httpx.Response:  # fmt: skip
        if rest == "":
            return httpx.Response(200, json={"name": "r", "default_branch": repo.default_branch})
        if rest == "/branches":
            return httpx.Response(200, json=[{"name": b} for b in sorted(repo.branches)])
        if rest == "/contents/.github/CODEOWNERS":
            return self._contents(repo, method, body, request)
        if rest.startswith("/git/ref/heads/"):
            branch = rest.removeprefix("/git/ref/heads/")
            if branch not in repo.branches:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json={"object": {"sha": f"sha-{branch}"}})
        if rest == "/git/refs" and method == "POST":
            name = body["ref"].removeprefix("refs/heads/")
            repo.branches.add(name)
            if repo.default_branch in repo.files:
                repo.files[name] = repo.files[repo.default_branch]
            return httpx.Response(201, json={"ref": body["ref"]})
        if rest.startswith("/git/refs/heads/") and method == "DELETE":
            repo.branches.discard(rest.removeprefix("/git/refs/heads/"))
            return httpx.Response(204)
        if rest == "/pulls":
            if method == "POST":
                number = len(repo.pulls) + 1
                repo.pulls[number] = body["head"]
                return httpx.Response(201, json={"number": number})
            open_ = [{"number": n} for n, head in repo.pulls.items() if n not in repo.merged]
            return httpx.Response(200, json=open_)
        if (pull := re.fullmatch(r"/pulls/(\d+)/merge", rest)) is not None:
            if repo.protected:
                return httpx.Response(405, json={"message": "Repository rule violations found"})
            number = int(pull.group(1))
            repo.files[repo.default_branch] = repo.files[repo.pulls[number]]
            repo.merged.append(number)
            return httpx.Response(200, json={"merged": True})
        return self._access(repo, rest, method, body)

    def _contents(self, repo: Repo, method: str, body: Any,
                  request: httpx.Request) -> httpx.Response:  # fmt: skip
        if method == "PUT":
            branch = body["branch"]
            if branch in repo.files and body.get("sha") is None:
                return httpx.Response(422, json={"message": "sha wasn't supplied"})
            repo.files[branch] = base64.b64decode(body["content"]).decode()
            return httpx.Response(200, json={"content": {"path": ".github/CODEOWNERS"}})
        branch = request.url.params.get("ref", repo.default_branch)
        if branch not in repo.files:
            return httpx.Response(404, json={"message": "Not Found"})
        content = base64.b64encode(repo.files[branch].encode()).decode()
        return httpx.Response(200, json={"content": content, "sha": f"blob-{branch}"})

    def _access(self, repo: Repo, rest: str, method: str, body: Any) -> httpx.Response:
        if rest == "/collaborators":
            listed = [{"login": login, "role_name": role}
                      for login, role in repo.collaborators.items()]  # fmt: skip
            return httpx.Response(200, json=listed)
        if rest == "/invitations":
            invited = [{"invitee": {"login": login}, "permissions": role}
                       for login, role in repo.invitations.items()]  # fmt: skip
            return httpx.Response(200, json=invited)
        if (person := re.fullmatch(r"/collaborators/([^/]+)", rest)) is not None:
            login = person.group(1)
            role = {"pull": "read", "push": "write"}.get(body["permission"], body["permission"])
            if login in self.members:
                repo.collaborators[login] = role
                return httpx.Response(204)
            repo.invitations[login] = role
            return httpx.Response(201, json={"id": 1})
        return httpx.Response(404, json={"message": "Not Found"})


def ctx(hub: Hub, tool: str) -> ToolContext:
    spec = REGISTRY.get(tool)
    assert spec is not None
    return ToolContext(caller=SERVICE, tool=tool, endpoint_class=spec.endpoint_class,
                       clients={"github": github_client(hub)})  # fmt: skip


async def run(hub: Hub, tool: str, args: ContractModel) -> ContractModel:
    spec = REGISTRY.get(tool)
    assert spec is not None
    return await spec.fn(ctx(hub, tool), args)


async def plan(hub: Hub, tool: str, args: ContractModel) -> WouldResult:
    spec = REGISTRY.get(tool)
    assert spec is not None
    assert spec.dry_run is not None
    return await spec.dry_run(ctx(hub, tool), args)


FILE = CodeownersFile(org=ORG, repo="payments-api", lines=LINES)


class TestCodeowners:
    async def test_a_new_file_is_proposed_merged_and_its_branch_removed(self) -> None:
        hub = Hub(repos={"payments-api": Repo()})
        assert (await plan(hub, "github.codeowners.propose", FILE)).would is WouldAction.CREATE
        found = await run(hub, "github.codeowners.propose", FILE)
        assert found == CodeownersState(org=ORG, repo="payments-api", exists=True, lines=LINES)
        repo = hub.repos["payments-api"]
        assert repo.files["main"] == "\n".join(LINES) + "\n"
        assert repo.merged == [1]
        assert repo.branches == {"main"}
        assert (await plan(hub, "github.codeowners.propose", FILE)).would is WouldAction.NOOP

    async def test_the_default_branch_is_never_written_directly(self) -> None:
        hub = Hub(repos={"payments-api": Repo(default_branch="develop", branches={"develop"})})
        await run(hub, "github.codeowners.propose", FILE)
        puts = [p for m, p in hub.writes if m == "PUT" and p.endswith("CODEOWNERS")]
        assert len(puts) == 1
        assert hub.repos["payments-api"].files["develop"].startswith(LINES[0])

    async def test_an_existing_file_is_an_update_and_its_sha_is_sent(self) -> None:
        hub = Hub(repos={"payments-api": Repo(files={"main": "* @someone\n"})})
        planned = await plan(hub, "github.codeowners.propose", FILE)
        assert planned.would is WouldAction.UPDATE
        await run(hub, "github.codeowners.propose", FILE)
        assert hub.repos["payments-api"].files["main"].startswith(LINES[0])

    async def test_a_retry_after_the_pull_request_was_opened_only_merges(self) -> None:
        repo = Repo(branches={"main", "urmp/codeowners"},
                    files={"urmp/codeowners": "\n".join(LINES) + "\n"},
                    pulls={1: "urmp/codeowners"})  # fmt: skip
        hub = Hub(repos={"payments-api": repo})
        await run(hub, "github.codeowners.propose", FILE)
        assert repo.merged == [1]
        assert not any(p.endswith("/pulls") for m, p in hub.writes if m == "POST")
        assert not any(p.endswith("CODEOWNERS") for m, p in hub.writes if m == "PUT")

    async def test_a_merge_the_protection_refuses_fails_and_leaves_the_default_branch(
        self,
    ) -> None:
        repo = Repo(protected=True)
        hub = Hub(repos={"payments-api": repo})
        with pytest.raises(GatewayError) as raised:
            await run(hub, "github.codeowners.propose", FILE)
        assert raised.value.code is ToolErrorCode.PROVIDER_REJECTED
        assert "main" not in repo.files

    async def test_a_repository_still_to_import_waits_for_it(self) -> None:
        planned = await plan(Hub(), "github.codeowners.propose", FILE)
        assert (planned.would, planned.preconditions[0].check) == (
            WouldAction.CREATE, "repository exists",
        )  # fmt: skip

    async def test_the_list_reads_each_file_on_its_default_branch(self) -> None:
        hub = Hub(repos={"payments-api": Repo(files={"main": "\n".join(LINES) + "\n\n"}),
                         "empty": Repo()})  # fmt: skip
        found = await run(hub, "github.codeowners.list", OrgNameArgs(org=ORG))
        items = found.model_dump(mode="json")["items"]
        assert items == [{"repository": "payments-api", "header": LINES[0], "lines": list(LINES)}]

    async def test_the_read_back_of_a_missing_file_is_not_found(self) -> None:
        hub = Hub(repos={"payments-api": Repo()})
        with pytest.raises(GatewayError) as raised:
            await run(hub, "github.codeowners.get", RepoRef(org=ORG, repo="payments-api"))
        assert raised.value.code is ToolErrorCode.NOT_FOUND


GRANT = CollaboratorGrant(org=ORG, repo="cart-service", login="contractor-gh", permission="push")


class TestCollaborators:
    async def test_a_person_not_yet_a_collaborator_is_invited_and_pending(self) -> None:
        hub = Hub(repos={"cart-service": Repo()})
        assert (await plan(hub, "github.repos.add_collaborator", GRANT)).would is WouldAction.CREATE
        found = await run(hub, "github.repos.add_collaborator", GRANT)
        assert found == CollaboratorState(org=ORG, repo="cart-service", login="contractor-gh",
                                          permission="push", pending=True)  # fmt: skip
        assert (await plan(hub, "github.repos.add_collaborator", GRANT)).would is WouldAction.NOOP

    async def test_a_member_is_added_at_once(self) -> None:
        hub = Hub(repos={"cart-service": Repo()}, members={"contractor-gh"})
        found = await run(hub, "github.repos.add_collaborator", GRANT)
        assert isinstance(found, CollaboratorState)
        assert (found.permission, found.pending) == ("push", False)

    async def test_another_permission_is_an_update_with_its_difference(self) -> None:
        hub = Hub(repos={"cart-service": Repo(collaborators={"contractor-gh": "read"})})
        planned = await plan(hub, "github.repos.add_collaborator", GRANT)
        assert planned.would is WouldAction.UPDATE
        assert [(c.current, c.proposed) for c in planned.diff or []] == [("pull", "push")]

    async def test_the_list_holds_collaborators_and_pending_invitations(self) -> None:
        repo = Repo(collaborators={"lead-gh": "admin"}, invitations={"contractor-gh": "write"})
        found = await run(Hub(repos={"cart-service": repo}), "github.collaborators.list",
                          OrgNameArgs(org=ORG))  # fmt: skip
        assert found.model_dump(mode="json")["items"] == [
            {"repository": "cart-service", "login": "contractor-gh", "permission": "push",
             "pending": True},
            {"repository": "cart-service", "login": "lead-gh", "permission": "admin",
             "pending": False},
        ]  # fmt: skip

    async def test_the_read_back_of_a_person_without_access_is_not_found(self) -> None:
        hub = Hub(repos={"cart-service": Repo()})
        ref = CollaboratorRef(org=ORG, repo="cart-service", login="nobody-gh")
        with pytest.raises(GatewayError) as raised:
            await run(hub, "github.repos.get_collaborator", ref)
        assert raised.value.code is ToolErrorCode.NOT_FOUND
