import argparse
import asyncio
import json
import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import httpx
from pydantic import JsonValue
from record_ado_fixtures import (
    EMAIL,
    FIXTURE_DOMAIN,
    RECORDER,
    REPO_ROOT,
    leaks,
    read_env,
    skill_cases,
)
from urmp_contracts.secret_ref import SecretRef
from urmp_contracts.skills import FIXTURES_DIR as SKILL_FIXTURES
from urmp_contracts.skills import FixtureCase
from urmp_gateway.errors import GatewayError
from urmp_gateway.pipeline.creds import (
    GITHUB_API_URL,
    GITHUB_HEADERS,
    CredentialBroker,
    CredentialPurpose,
    GitHubAppSource,
)
from urmp_gateway.pipeline.rates import RATE_LIMITS, InMemoryBudgetStore, RateLimiter
from urmp_gateway.registry import ToolContext, ToolRegistry
from urmp_gateway.toolboxes import GATEWAY_TOOLS
from urmp_gateway.toolboxes.http import GitHubDialect, ProviderHttp
from urmp_secrets.env import EnvSecretBackend

FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures" / "github"
FIXTURE_ORG = "contoso-target"
FIXTURE_ORG_ID = 1000001
FIXTURE_ENTERPRISE = "contoso-enterprise"
KEPT_HEADERS = ("content-type",)
# Text the org's owners write themselves; it may name the real company.
FREE_TEXT: dict[str, JsonValue] = {
    "name": "Contoso Target",
    "description": "Contoso migration target",
    "company": "Contoso",
    "blog": f"https://{FIXTURE_DOMAIN}",
    "location": "Example City",
    "twitter_username": "contoso",
}
# /meta lists every GitHub IP range (about 200 KB). Two entries per list keep its shape.
SAMPLE = 2
# People in a target skill's recordings (team and org members) get these logins and ids.
PERSON_LOGIN = "contoso-user-{}"
PERSON_ID_BASE = 2000000
APP_ID_ENV = "URMP_GH_APP_ID"
APP_KEY_ENV = "URMP_GH_APP_PRIVATE_KEY"


# Replaces what identifies the real org: its login, id, node id, enterprise, emails and the
# free text its owners set (coding standards: no real org names or emails in fixtures).
@dataclass
class GitHubScrubber:
    org: str
    org_id: int
    enterprise: str | None
    emails: dict[str, str] = field(default_factory=dict)
    # Real login (lowercase) -> placeholder, and real user id -> placeholder id.
    people: dict[str, str] = field(default_factory=dict)
    person_ids: dict[int, int] = field(default_factory=dict)

    # Every GitHub user object in the recordings, in the order they appear. An App's bot account
    # names the App, not a person, and is kept.
    def learn_people(self, bodies: Iterable[JsonValue]) -> None:
        for body in bodies:
            self._learn(body)

    def _learn(self, value: JsonValue) -> None:
        if isinstance(value, list):
            for item in value:
                self._learn(item)
            return
        if not isinstance(value, dict):
            return
        login, number = value.get("login"), value.get("id")
        if value.get("type") == "User" and isinstance(login, str):
            alias = self.people.setdefault(login.lower(), PERSON_LOGIN.format(len(self.people) + 1))
            if isinstance(number, int) and not isinstance(number, bool):
                self.person_ids.setdefault(number, PERSON_ID_BASE + int(alias.rsplit("-", 1)[1]))
        for item in value.values():
            self._learn(item)

    def _email(self, real: str) -> str:
        if real.lower().endswith(f"@{FIXTURE_DOMAIN}"):
            return real
        return self.emails.setdefault(real.lower(), f"user{len(self.emails) + 1}@{FIXTURE_DOMAIN}")

    def text(self, value: str) -> str:
        value = EMAIL.sub(lambda m: self._email(m[0]), value)
        value = re.sub(re.escape(self.org), FIXTURE_ORG, value, flags=re.IGNORECASE)
        if self.enterprise:
            value = re.sub(re.escape(self.enterprise), FIXTURE_ENTERPRISE, value, flags=re.I)
        value = re.sub(rf"\b{self.org_id}\b", str(FIXTURE_ORG_ID), value)
        for real, alias in self.people.items():
            value = re.sub(rf"(?<![A-Za-z0-9-]){re.escape(real)}(?![A-Za-z0-9-])", alias, value,
                           flags=re.IGNORECASE)  # fmt: skip
        for real_id, alias_id in self.person_ids.items():
            value = re.sub(rf"\b{real_id}\b", str(alias_id), value)
        return value

    # Free text is the top-level object's own (an org's name, not its plan's name).
    def scrub(self, value: JsonValue) -> JsonValue:
        if not isinstance(value, dict):
            return self._scrub(value)
        return {
            k: FREE_TEXT[k] if k in FREE_TEXT and v is not None else self._scrub(v, k)
            for k, v in value.items()
        }

    # Only the org object's own free text is replaced; any other object keeps its name.
    def record(self, raw: dict[str, JsonValue]) -> dict[str, JsonValue]:
        request = raw["request"]
        path = request.get("path") if isinstance(request, dict) else None
        is_org = isinstance(path, str) and path.lower() == f"/orgs/{self.org.lower()}"
        body = self.scrub(raw["body"]) if is_org else self._scrub(raw["body"])
        return {**raw, "request": self._scrub(request), "body": body}

    def _scrub(self, value: JsonValue, key: str | None = None) -> JsonValue:
        if isinstance(value, dict):
            return {k: self._scrub(v, k) for k, v in value.items()}
        if isinstance(value, list):
            return [self._scrub(item) for item in value]
        if key == "node_id" and isinstance(value, str):
            return f"O_{FIXTURE_ORG}"
        if isinstance(value, int) and not isinstance(value, bool) and value == self.org_id:
            return FIXTURE_ORG_ID
        if isinstance(value, int) and not isinstance(value, bool) and value in self.person_ids:
            return self.person_ids[value]
        return self.text(value) if isinstance(value, str) else value


def sampled(value: JsonValue) -> JsonValue:
    if isinstance(value, dict):
        return {k: sampled(v) for k, v in value.items()}
    if isinstance(value, list):
        return [sampled(item) for item in value[:SAMPLE]]
    return value


@dataclass(frozen=True)
class Call:
    name: str
    path: str


# property_missing asks for a property no profile defines, so it records GitHub's answer for a
# property that does not exist whatever the foundation has written.
ABSENT_PROPERTY = "urmp_fixture_absent"


def calls(org: str) -> list[Call]:
    return [
        Call("meta", "/meta"),
        Call("get_org", f"/orgs/{org}"),
        Call("properties_schema", f"/orgs/{org}/properties/schema"),
        Call("property_missing", f"/orgs/{org}/properties/schema/{ABSENT_PROPERTY}"),
    ]


# The token comes from the gateway's own App token source, so this script holds no credential
# logic of its own.
def _app_source(env: dict[str, str], http: httpx.AsyncClient) -> GitHubAppSource:
    environ = {
        APP_ID_ENV: env["GITHUB_APP_ID"],
        APP_KEY_ENV: Path(env["GITHUB_APP_KEY_FILE"]).expanduser().read_text("utf-8"),
    }
    return GitHubAppSource(
        org=env["GITHUB_ORG"],
        app_id_ref=SecretRef.parse(f"secret://env/{APP_ID_ENV}"),
        private_key_ref=SecretRef.parse(f"secret://env/{APP_KEY_ENV}"),
        backends={"env": EnvSecretBackend(environ)},
        http=http,
    )


async def _token(env: dict[str, str], http: httpx.AsyncClient) -> str:
    credential = await _app_source(env, http).fetch(datetime.now(UTC))
    return credential.authorization().get_secret_value()


async def _record(env: dict[str, str]) -> dict[str, dict[str, JsonValue]]:
    raws: dict[str, dict[str, JsonValue]] = {}
    async with httpx.AsyncClient(timeout=60, follow_redirects=False) as http:
        headers = {**GITHUB_HEADERS, "Authorization": await _token(env, http)}
        for call in calls(env["GITHUB_ORG"]):
            response = await http.get(GITHUB_API_URL + call.path, headers=headers)
            print(f"{call.name}: {response.status_code}", file=sys.stderr)
            raws[call.name] = {
                "request": {"method": "GET", "path": call.path, "params": {}},
                "status": response.status_code,
                "headers": {k: v for k, v in response.headers.items() if k in KEPT_HEADERS},
                "body": sampled(response.json()),
            }
    return raws


def skill_exchange(response: httpx.Response) -> dict[str, JsonValue]:
    request = response.request
    return {
        "request": {
            "method": request.method,
            "path": request.url.raw_path.decode().split("?")[0],
            "params": dict(request.url.params),
        },
        "status": response.status_code,
        "headers": {k: v for k, v in response.headers.items() if k in KEPT_HEADERS},
        "body": response.json() if response.content else None,
    }


# Runs the real tool live through the gateway's own client and App token, keeping each exchange.
async def _capture(env: dict[str, str], case: FixtureCase) -> list[dict[str, JsonValue]]:
    captured: list[dict[str, JsonValue]] = []

    # Finding the App's installation and fetching its token are the gateway's credential calls,
    # not the tool's reads.
    async def keep(response: httpx.Response) -> None:
        path = response.request.url.path
        if path.startswith("/app/installations/") or path.endswith("/installation"):
            return
        if response.request.method != "GET":
            raise SystemExit(f"{case.tool} sent {response.request.method}; recording is GET only")
        await response.aread()
        captured.append(skill_exchange(response))

    def clock() -> datetime:
        return datetime.now(UTC)

    spec = ToolRegistry.from_specs(GATEWAY_TOOLS).get(case.tool)
    if spec is None:
        raise SystemExit(f"{case.tool} is not a gateway tool")
    args = {**case.args, "org": env["GITHUB_ORG"]} if "org" in case.args else dict(case.args)
    hooks = {"response": [keep]}
    async with httpx.AsyncClient(event_hooks=hooks, timeout=60, follow_redirects=False) as http:
        purpose = CredentialPurpose.GITHUB_API
        broker = CredentialBroker({purpose: _app_source(env, http)}, clock)
        limiter = RateLimiter(RATE_LIMITS, InMemoryBudgetStore(), clock)
        github = ProviderHttp(GitHubDialect(), http, broker, limiter, clock)
        ctx = ToolContext(caller=RECORDER, tool=spec.name, endpoint_class=spec.endpoint_class,
                          clients={"github": github})  # fmt: skip
        try:
            await spec.fn(ctx, spec.input_model.model_validate(args))
        except GatewayError as error:
            if case.error is None:
                raise SystemExit(f"{case.tool}: {error.code}") from None
    return captured


def _record_skill(env: dict[str, str], folder: Path) -> int:
    raws: dict[str, dict[str, JsonValue]] = {}
    for case in skill_cases(folder):
        captured = asyncio.run(_capture(env, case))
        if len(captured) != len(case.responses):
            paths = [str(r.get("path")) for c in captured if isinstance(r := c["request"], dict)]
            print(f"{case.tool}: made {len(captured)} requests {paths}, the case names "
                  f"{len(case.responses)}", file=sys.stderr)  # fmt: skip
            return 1
        for name, raw in zip(case.responses, captured, strict=True):
            raws.setdefault(name.removesuffix(".json"), raw)
    org_id = int(env["GITHUB_ORG_ID"])
    scrubber = GitHubScrubber(env["GITHUB_ORG"], org_id, env.get("GITHUB_ENTERPRISE"))
    scrubber.learn_people(raw["body"] for raw in raws.values())
    sensitive = [env["GITHUB_ORG"], str(org_id), *filter(None, [env.get("GITHUB_ENTERPRISE")])]
    sensitive += [*scrubber.people, *(str(n) for n in scrubber.person_ids)]
    texts = {}
    for name, raw in raws.items():
        text = json.dumps(scrubber.record(raw), indent=2, ensure_ascii=False) + "\n"
        if found := leaks(text, sensitive):
            print(f"{name}: {len(found)} sensitive strings survived scrubbing", file=sys.stderr)
            return 1
        texts[name] = text
    for name, text in texts.items():
        (folder / SKILL_FIXTURES / f"{name}.json").write_text(text, encoding="utf-8")
        print(f"{folder.name} {name}.json: recorded")
    return 0


# Read-only: every call is a GET. Nothing is written if a sensitive string survives scrubbing.
def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Record scrubbed GitHub fixtures (GET only).")
    parser.add_argument("--env", type=Path, required=True, help="KEY=VALUE file with the App ids")
    parser.add_argument("--out", type=Path, default=FIXTURES_DIR)
    parser.add_argument("--record-skill", type=Path, help="record one target skill's fixtures")
    args = parser.parse_args(argv)
    env = read_env(args.env)
    if args.record_skill is not None:
        return _record_skill(env, args.record_skill)
    raws = asyncio.run(_record(env))
    org_body = raws["get_org"]["body"]
    org_id = org_body.get("id") if isinstance(org_body, dict) else None
    if not isinstance(org_id, int):
        print("get_org returned no org id", file=sys.stderr)
        return 1
    scrubber = GitHubScrubber(env["GITHUB_ORG"], org_id, env.get("GITHUB_ENTERPRISE"))
    sensitive = [env["GITHUB_ORG"], str(org_id), *filter(None, [env.get("GITHUB_ENTERPRISE")])]
    texts = {}
    for name, raw in raws.items():
        text = json.dumps(scrubber.record(raw), indent=2, ensure_ascii=False) + "\n"
        if found := leaks(text, sensitive):
            print(f"{name}: {len(found)} sensitive strings survived scrubbing", file=sys.stderr)
            return 1
        texts[name] = text
    args.out.mkdir(parents=True, exist_ok=True)
    for name, text in texts.items():
        (args.out / f"{name}.json").write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
