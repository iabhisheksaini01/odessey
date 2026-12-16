import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import httpx
from gateway_fakes import StaticSource
from urmp_gateway.pipeline.creds import CredentialBroker, CredentialPurpose
from urmp_gateway.pipeline.rates import RATE_LIMITS, InMemoryBudgetStore, RateLimiter
from urmp_gateway.registry import GEI_CLIENT
from urmp_gateway.toolboxes.http import AdoDialect, GitHubDialect, ProviderHttp

# GitHub as GitHub Enterprise Importer meets it (ADR-070): the migration GraphQL gh-gei sends,
# the repository read and the pre-signed log link. It checks which token each request carries:
# GEI's own, the App's, or none for the log.
ADO_ORG, GITHUB_ORG = "contoso-source", "contoso-target"
ADO_PAT, APP_TOKEN, GEI_PAT = "fixture-ado-pat", "fixture-installation-token", "fixture-gei-pat"
LOG_HOST = "objects-origin.githubusercontent.com"
# Live, the log link answers 307 to a signed URL on GitHub's importer storage.
STORAGE_HOST = "octoshiftstorageprod.blob.core.windows.net"
ORG_ID = "O_contoso"


@dataclass
class Migration:
    id: str
    repo: str
    created_at: datetime
    states: list[str]
    failure_reason: str | None = None
    warnings: int = 0
    log: str | None = "migration started\nmigration done"
    log_url: str | None = None


@dataclass
class GeiGitHub:
    clock: Callable[[], datetime]
    repos: set[str] = field(default_factory=set)
    migrations: dict[str, Migration] = field(default_factory=dict)
    # States each new migration reports, one per read; the last one stays.
    states: list[str] = field(default_factory=lambda: ["QUEUED", "IN_PROGRESS", "SUCCEEDED"])
    failure_reason: str | None = None
    # Repositories whose migrations fail, whatever states says.
    failing: set[str] = field(default_factory=set)
    log_host: str = LOG_HOST
    # Where the log link redirects; None serves the log at the link itself.
    storage_host: str | None = STORAGE_HOST
    graphql_errors: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    failing_reads: int = 0
    starts: list[dict[str, Any]] = field(default_factory=list)
    lookups: int = 0
    # Mannequins GEI made (ADR-074): id, login, source email, claimant login or None.
    mannequins: list[dict[str, Any]] = field(default_factory=list)
    claims: list[dict[str, Any]] = field(default_factory=list)
    sources: list[dict[str, Any]] = field(default_factory=list)
    downloads: list[httpx.Request] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    auth_seen: list[tuple[str, str | None]] = field(default_factory=list)

    def planted(self, repo: str, *, states: list[str], age: timedelta) -> Migration:
        migration = Migration(f"RM_{len(self.migrations) + 1}", repo, self.clock() - age, states)
        self.migrations[migration.id] = migration
        return migration

    def __call__(self, request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("authorization")
        self.auth_seen.append((request.url.path, auth))
        if request.url.host == self.log_host and self.storage_host is not None:
            return self._redirect(request)
        if request.url.host in (self.log_host, self.storage_host):
            return self._log(request)
        if request.url.path == "/graphql":
            assert auth == f"Bearer {GEI_PAT}", "GEI calls carry the GEI token"
            return self._graphql(json.loads(request.content))
        assert auth == f"Bearer {APP_TOKEN}", "REST reads carry the App token"
        if request.url.path.endswith("/branches"):
            return httpx.Response(200, json=[{"name": "main"}])
        _, _, org, repo = request.url.path.split("/", 3)
        if request.url.path.startswith("/repos/") and org == GITHUB_ORG and repo in self.repos:
            if request.method == "DELETE":
                self.repos.discard(repo)
                self.deleted.append(repo)
                return httpx.Response(204)
            return httpx.Response(200, json={"name": repo, "full_name": f"{org}/{repo}"})
        return httpx.Response(404, json={"message": "Not Found"})

    def _graphql(self, body: dict[str, Any]) -> httpx.Response:
        query, variables = body["query"], body["variables"]
        for marker, errors in self.graphql_errors.items():
            if marker in query:
                return httpx.Response(200, json={"data": None, "errors": errors})
        if "mannequins(" in query:
            nodes = [{"id": m["id"], "login": m["login"], "email": m["email"],
                      "claimant": {"login": m["claimant"]} if m.get("claimant") else None}
                     for m in self.mannequins]  # fmt: skip
            page = {"pageInfo": {"endCursor": None, "hasNextPage": False}, "nodes": nodes}
            return _data({"organization": {"id": ORG_ID, "mannequins": page}})
        if "user(login:" in query:
            return _data({"user": {"id": f"U_{variables['login']}"}})
        if "createAttributionInvitation" in query:
            self.claims.append(variables)
            return _data(
                {
                    "createAttributionInvitation": {
                        "source": {"id": variables["sourceId"]},
                        "target": {"id": variables["targetId"]},
                    }
                }
            )
        if "createMigrationSource" in query:
            self.sources.append(variables)
            return _data({"createMigrationSource": {"migrationSource": {"id": "MS_1"}}})
        if "startRepositoryMigration" in query:
            self.starts.append(variables)
            name = variables["repositoryName"]
            states = ["QUEUED", "FAILED"] if name in self.failing else list(self.states)
            migration = Migration(f"RM_{len(self.migrations) + 1}", name, self.clock(), states,
                                  self.failure_reason)  # fmt: skip
            self.migrations[migration.id] = migration
            self.repos.add(migration.repo)
            return _data({"startRepositoryMigration": {
                "repositoryMigration": {"id": migration.id, "state": "QUEUED"}}})  # fmt: skip
        if "node(id:" in query:
            if self.failing_reads:
                self.failing_reads -= 1
                return httpx.Response(502, json={"message": "Bad Gateway"})
            return _data({"node": self._node(self.migrations[variables["id"]])})
        if "repositoryMigrations" in query:
            self.lookups += 1
            nodes = [{"id": m.id, "state": m.states[0], "createdAt": m.created_at.isoformat()}
                     for m in self.migrations.values() if m.repo == variables["repo"]]  # fmt: skip
            return _data({"organization": {"repositoryMigrations": {"nodes": nodes}}})
        if "organization(login: $login)" in query:
            assert variables["login"] == GITHUB_ORG
            return _data({"organization": {"id": ORG_ID}})
        raise AssertionError(f"unexpected query {query}")

    def _node(self, migration: Migration) -> dict[str, Any]:
        state = migration.states[0]
        if len(migration.states) > 1:
            migration.states.pop(0)
        done = state not in ("QUEUED", "IN_PROGRESS", "PENDING_VALIDATION")
        url = (f"https://{self.log_host}/migration-logs/{migration.id}?sig=s3cr3t"
               if done and migration.log is not None else "")  # fmt: skip
        return {"id": migration.id, "state": state, "failureReason": migration.failure_reason,
                "warningsCount": migration.warnings, "migrationLogUrl": url}  # fmt: skip

    def _redirect(self, request: httpx.Request) -> httpx.Response:
        assert "authorization" not in request.headers, "a signed link is fetched without a token"
        where = f"https://{self.storage_host}/logs{request.url.path}?sv=2025&sig=signed"
        return httpx.Response(307, headers={"location": where})

    def _log(self, request: httpx.Request) -> httpx.Response:
        assert "authorization" not in request.headers, "a signed link is fetched without a token"
        self.downloads.append(request)
        migration = self.migrations[request.url.path.rsplit("/", 1)[1]]
        return httpx.Response(200, content=(migration.log or "").encode())


def _data(data: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json={"data": data})


def gei_clients(fake: GeiGitHub, clock: Callable[[], datetime]) -> dict[str, ProviderHttp]:
    limiter = RateLimiter(RATE_LIMITS, InMemoryBudgetStore(), clock)
    broker = CredentialBroker({
        CredentialPurpose.ADO_API: StaticSource(CredentialPurpose.ADO_API, ADO_PAT),
        CredentialPurpose.GITHUB_API: StaticSource(CredentialPurpose.GITHUB_API, APP_TOKEN),
        CredentialPurpose.GITHUB_GEI: StaticSource(CredentialPurpose.GITHUB_GEI, GEI_PAT),
    }, clock)  # fmt: skip
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    gei = GitHubDialect(credential=CredentialPurpose.GITHUB_GEI)
    return {
        "ado": ProviderHttp(AdoDialect(ADO_ORG), http, broker, limiter, clock),
        "github": ProviderHttp(GitHubDialect(), http, broker, limiter, clock),
        GEI_CLIENT: ProviderHttp(gei, http, broker, limiter, clock),
    }
