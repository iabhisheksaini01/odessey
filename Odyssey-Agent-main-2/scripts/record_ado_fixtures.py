import argparse
import asyncio
import hashlib
import json
import re
import sys
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import httpx
import yaml
from pydantic import JsonValue, TypeAdapter
from urmp_contracts.envelopes import CallerContext, Role
from urmp_contracts.secret_ref import SecretRef
from urmp_contracts.skill_pack import SkillPack, load_skill_pack
from urmp_contracts.skills import FIXTURE_CASES, FixtureCase, Skill
from urmp_contracts.skills import FIXTURES_DIR as SKILL_FIXTURES
from urmp_gateway.errors import GatewayError
from urmp_gateway.pipeline.creds import CredentialBroker, CredentialPurpose, PatSource
from urmp_gateway.pipeline.rates import RATE_LIMITS, InMemoryBudgetStore, RateLimiter
from urmp_gateway.registry import ToolContext, ToolRegistry
from urmp_gateway.toolboxes import GATEWAY_TOOLS
from urmp_gateway.toolboxes.ado.analytics import runs_params
from urmp_gateway.toolboxes.ado.git import file_params, items_path
from urmp_gateway.toolboxes.ado.graph import GRAPH_API, VSSPS, groups_params
from urmp_gateway.toolboxes.ado.pipelines import DEFINITIONS_PARAMS, readable_yaml
from urmp_gateway.toolboxes.ado.wit import ANALYTICS, WORK_ITEM_COUNT, work_items_path
from urmp_gateway.toolboxes.http import AdoDialect, ProviderHttp
from urmp_secrets.env import EnvSecretBackend

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures" / "ado"
SKILLS_DIR = REPO_ROOT / "skills"
FIXTURE_ORG = "contoso-source"
FIXTURE_DOMAIN = "example.invalid"
ADO = "dev.azure.com"
KEPT_HEADERS = ("content-type", "x-ms-continuationtoken")
API_7_1 = {"api-version": "7.1"}
CONNECTION_SERVICES = {"connectOptions": "IncludeServices", "api-version": "7.1-preview"}
# Fixed, so the same real id always becomes the same fake id across fixtures and re-recordings.
ID_NAMESPACE = uuid.UUID("6f1d2c3e-8a4b-4c5d-9e6f-0a1b2c3d4e5f")
GUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
IDENTITY_MARKERS = frozenset({"uniqueName", "descriptor", "subjectDescriptor", "imageUrl"})
NAME_KEYS = ("displayName", "providerDisplayName")
# A commit's author and committer carry a person's name and address, with no identity markers.
GIT_PERSON = frozenset({"name", "email", "date"})
# Graph's mailbox alias of a person (for a guest, the home address); aliased without spaces.
ALIAS_KEYS = ("directoryAlias",)
# The identities API nests a person's account, mail, alias, directory name, PUID and description
# under properties, each as {"$type": ..., "$value": ...}.
PERSON_PROPERTIES = ("Account", "Mail", "DirectoryAlias", "DN", "PUID", "Description")
DESCRIPTOR_KEYS = ("descriptor", "subjectDescriptor")
# An identity's own addresses, learned in the identity's order before any text is replaced, so
# every recording of the users list numbers them alike (ADR-053).
ADDRESS_KEYS = ("uniqueName", "principalName", "mailAddress")
USERS_PATH = "/_apis/graph/users"
# Credentials never reach a recording. "token" is a secret only in a session token (a PAT read
# through tokenadmin, which carries authorizationId); in an ACL it is the security token.
SECRET_KEYS = frozenset({"password", "accessToken", "refreshToken", "alternateToken"})
SESSION_MARKER = "authorizationId"
# A service hook's consumer inputs: the receiver URL can carry a token in its path or query, and
# the other inputs hold credentials and header values (ADR-076). Only the URL's scheme and host
# are kept; every other value is redacted.
CONSUMER_INPUTS = "consumerInputs"
SESSION_SECRET_KEYS = SECRET_KEYS | {"token"}
# A Graph descriptor is <subject type>.<base64 id>. The id is the org's (a SID for groups), so it
# is aliased; the subject type says user, group or service and is kept. Ids already aliased
# (contoso-n) and short test values are left alone.
SUBJECT_TYPES = "aad|aadgp|aadsp|msa|vssgp|svc|s2s|scp|imp|unauth|bnd|cuid"
DESCRIPTOR = re.compile(rf"\b(?:{SUBJECT_TYPES})\.(?!contoso-)[A-Za-z0-9+/_=-]{{16,}}")


# Replaces everything that identifies the real org, tenant or people (coding standards: no real
# org names, emails or tokens in fixtures). Two passes: collect() learns every identity (name,
# email, descriptor) from identity objects, then text() replaces those values wherever they
# appear, including inside URLs. Display names outside identity objects (policy types, for
# example) are product names and are kept. Ids are remapped consistently so cross-references
# between fixtures (a policy's repositoryId, a repo's project id) still line up.
def descriptor_alias(real: str) -> str:
    kind = real.partition(".")[0] if "." in real else "aad"
    return f"{kind}.contoso-{hashlib.sha256(real.lower().encode()).hexdigest()[:12]}"


@dataclass
class Scrubber:
    org: str
    domains: tuple[str, ...]
    # Product constants, the same in every org (policy type ids); mapping rules key on them.
    kept_ids: frozenset[str] = frozenset()
    aliases: dict[str, dict[str, str]] = field(default_factory=dict)

    def alias(self, kind: str, real: str, fake: str) -> str:
        table = self.aliases.setdefault(kind, {})
        return table.setdefault(real, fake.format(len(table) + 1))

    def sensitive_values(self) -> list[str]:
        return [real for kind, table in self.aliases.items() if kind != "token" for real in table]

    def collect(self, value: JsonValue) -> None:
        if isinstance(value, list):
            for item in value:
                self.collect(item)
        if not isinstance(value, dict):
            return
        if IDENTITY_MARKERS & value.keys():
            self._identity(value)
        elif value.keys() >= GIT_PERSON:
            self._git_person(value)
        for item in value.values():
            self.collect(item)

    # A group's names are the org's own group names (Contributors, a team), not a person's.
    def _identity(self, identity: dict[str, JsonValue]) -> None:
        if identity.get("subjectKind") != "group":
            for key in NAME_KEYS:
                if isinstance(name := identity.get(key), str):
                    self.alias("person", name, "Contoso User {}")
            for key in ALIAS_KEYS:
                if isinstance(alias := identity.get(key), str):
                    self.alias("alias", alias, "contoso-user-{}")
            properties = identity.get("properties")
            for key in PERSON_PROPERTIES if isinstance(properties, dict) else ():
                held = properties.get(key) if isinstance(properties, dict) else None
                value = held.get("$value") if isinstance(held, dict) else None
                if isinstance(value, str) and value:
                    self.alias("alias", value, "contoso-user-{}")
        for key in DESCRIPTOR_KEYS:
            if isinstance(descriptor := identity.get(key), str):
                self._descriptor(descriptor)
        for key in ADDRESS_KEYS:
            if isinstance(value := identity.get(key), str):
                for email in EMAIL.findall(value):
                    self._email(email)

    # A commit's author or committer: a person by name and address.
    def _git_person(self, person: dict[str, JsonValue]) -> None:
        if isinstance(name := person.get("name"), str) and name:
            self.alias("person", name, "Contoso User {}")
        if isinstance(email := person.get("email"), str):
            for found in EMAIL.findall(email):
                self._email(found)

    # Stable across recordings: descriptors sit in request paths, and the rig serves one answer
    # per path, so two skills' recordings must name the same subject alike and different
    # subjects differently, whatever order each met them in (ADR-054).
    def _descriptor(self, real: str) -> str:
        return self.alias("descriptor", real, descriptor_alias(real))

    def _email(self, real: str) -> str:
        if real.lower().endswith(f"@{FIXTURE_DOMAIN}"):
            return real
        return self.alias("email", real.lower(), "user{}@" + FIXTURE_DOMAIN)

    def _guid(self, match: re.Match[str]) -> str:
        if match[0].lower() in self.kept_ids:
            return match[0]
        return str(uuid.uuid5(ID_NAMESPACE, match[0].lower()))

    # Emails go first: a person's alias is often their email's local part, and replacing it
    # inside the address would leave the rest of the real address behind.
    def text(self, value: str) -> str:
        value = GUID.sub(self._guid, value)
        value = DESCRIPTOR.sub(lambda m: self._descriptor(m[0]), value)
        value = EMAIL.sub(lambda m: self._email(m[0]), value)
        known = [
            (real, fake)
            for kind in ("person", "alias", "descriptor")
            for real, fake in self.aliases.get(kind, {}).items()
        ]
        for real, fake in sorted(known, key=lambda pair: -len(pair[0])):
            value = re.sub(re.escape(real), fake, value, flags=re.IGNORECASE)
        value = re.sub(re.escape(self.org), FIXTURE_ORG, value, flags=re.IGNORECASE)
        for domain in self.domains:
            value = re.sub(re.escape(domain), FIXTURE_DOMAIN, value, flags=re.IGNORECASE)
        return value

    def _redacted(self, value: JsonValue) -> JsonValue:
        if isinstance(value, str) and value:
            return self.alias("secret", value, "redacted-{}")
        return value if value in (None, "") else "redacted"

    def _consumer_inputs(self, inputs: dict[str, JsonValue]) -> dict[str, JsonValue]:
        kept: dict[str, JsonValue] = {}
        for name, value in inputs.items():
            if name == "url" and isinstance(value, str) and value:
                parts = urlsplit(value)
                kept[name] = self.text(f"{parts.scheme}://{parts.hostname}/receiver")
            else:
                kept[name] = self._redacted(value)
        return kept

    # Keys too: ACLs key their entries by descriptor, which can hold a person's UPN.
    def _replace(self, value: JsonValue) -> JsonValue:
        if isinstance(value, dict):
            secret = SESSION_SECRET_KEYS if SESSION_MARKER in value else SECRET_KEYS
            return {
                self.text(k): self._redacted(v)
                if k in secret
                else self._consumer_inputs(v)
                if k == CONSUMER_INPUTS and isinstance(v, dict)
                else self._replace(v)
                for k, v in value.items()
            }
        if isinstance(value, list):
            return [self._replace(item) for item in value]
        return self.text(value) if isinstance(value, str) else value

    def scrub(self, value: JsonValue) -> JsonValue:
        self.collect(value)
        return self._replace(value)

    def record(self, record: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
        headers = record.get("headers")
        kept: dict[str, JsonValue] = {}
        if isinstance(headers, dict):
            for name, value in headers.items():
                if name == "x-ms-continuationtoken" and isinstance(value, str):
                    kept[name] = self.alias("token", value, "continuation-{}")
                elif isinstance(value, str):
                    kept[name] = value
        request = record.get("request")
        return {
            "request": self.scrub(request) if request is not None else None,
            "status": record.get("status"),
            "headers": kept,
            "body": self.scrub(record.get("body")),
        }


def leaks(text: str, sensitive: Iterable[str]) -> list[str]:
    found = [s for s in sensitive if s and s.lower() in text.lower()]
    found += [e for e in EMAIL.findall(text) if not e.endswith(f"@{FIXTURE_DOMAIN}")]
    return found


@dataclass(frozen=True)
class Call:
    name: str
    path: str
    params: dict[str, str]
    host: str = ADO

    def url(self, org: str) -> str:
        return f"https://{self.host}/{org}{self.path}"

    # The host is recorded only when it is not dev.azure.com, as the tools name it.
    def request(self) -> dict[str, JsonValue]:
        request: dict[str, JsonValue] = {
            "method": "GET",
            "path": self.path,
            "params": dict(self.params),
        }
        if self.host != ADO:
            request["host"] = self.host
        return request


def policy_type_ids(body: JsonValue) -> frozenset[str]:
    values = body.get("value") if isinstance(body, dict) else None
    if not isinstance(values, list):
        return frozenset()
    ids = (item.get("id") for item in values if isinstance(item, dict))
    return frozenset(found.lower() for found in ids if isinstance(found, str))


# connectionData with IncludeServices lists every service definition of the org's hosts (960
# on the seeded org, about 380 KB). The tools read only the access mappings, so the definitions
# are dropped from the fixture.
def trimmed(body: JsonValue) -> JsonValue:
    location = body.get("locationServiceData") if isinstance(body, dict) else None
    if not isinstance(body, dict) or not isinstance(location, dict):
        return body
    if "serviceDefinitions" not in location:
        return body
    return {**body, "locationServiceData": {**location, "serviceDefinitions": []}}


def read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip("'\"")
    return values


def _calls(client: httpx.Client, org: str, project: str, repo: str, disabled: str) -> list[Call]:
    v = {"api-version": "7.1"}
    p = quote(project, safe="")
    repos = f"/{p}/_apis/git/repositories"
    r, d = quote(repo, safe=""), quote(disabled, safe="")
    types = client.get(f"https://{ADO}/{org}/{p}/_apis/policy/types", params=v).json()["value"]
    return [
        Call("connection_data", "/_apis/connectionData", {"api-version": "7.1-preview"}),
        Call("connection_data.unversioned_preview", "/_apis/connectionData", v),
        Call("connection_data.services", "/_apis/connectionData", CONNECTION_SERVICES),
        Call("list_projects", "/_apis/projects", v),
        Call("list_projects.page1", "/_apis/projects", {**v, "$top": "2"}),
        Call("list_repos", repos, {**v, "includeHidden": "true"}),
        Call("get_repository", f"{repos}/{r}", v),
        Call("get_repository.disabled", f"{repos}/{d}", v),
        Call("get_repository.missing", f"{repos}/no-such-repo", v),
        Call("list_refs", f"{repos}/{r}/refs", v),
        Call("list_refs.page1", f"{repos}/{r}/refs", {**v, "$top": "2"}),
        Call("list_refs.disabled", f"{repos}/{d}/refs", v),
        Call("list_policies", f"/{p}/_apis/policy/configurations", v),
        Call("list_policies.page1", f"/{p}/_apis/policy/configurations", {**v, "$top": "2"}),
        Call("list_policy_types", f"/{p}/_apis/policy/types", v),
        Call("list_wikis", f"/{p}/_apis/wiki/wikis", v),
        Call("get_policy_type", f"/{p}/_apis/policy/types/{types[0]['id']}", v),
        Call("get_policy_type.missing", f"/{p}/_apis/policy/types/{uuid.uuid4()}", v),
    ]  # fmt: skip


# More projects, so mapping tests see every policy and wiki in the org, not one project's.
def project_calls(project: str) -> list[Call]:
    v = {"api-version": "7.1"}
    p = quote(project, safe="")
    slug = re.sub(r"[^a-z0-9]+", "-", project.lower()).strip("-")
    return [
        Call(f"list_repos.{slug}", f"/{p}/_apis/git/repositories", {**v, "includeHidden": "true"}),
        Call(f"list_policies.{slug}", f"/{p}/_apis/policy/configurations", v),
        Call(f"list_wikis.{slug}", f"/{p}/_apis/wiki/wikis", v),
    ]


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def _values(client: httpx.Client, org: str, call: Call) -> list[dict[str, JsonValue]]:
    response = client.get(call.url(org), params=call.params)
    response.raise_for_status()
    if response.headers.get("x-ms-continuationtoken"):
        raise SystemExit(f"{call.name} has more than one page; record it by hand")
    values = response.json().get("value")
    return [v for v in values if isinstance(v, dict)] if isinstance(values, list) else []


def _named(folder: str, kind: str, names: Iterable[str]) -> list[str]:
    slugs = [slug(name) for name in names]
    repeated = sorted({s for s in slugs if slugs.count(s) > 1})
    if repeated:
        raise SystemExit(f"{folder}: two {kind} share the fixture name {', '.join(repeated)}")
    return [f"{folder}/{kind}.{s}" for s in slugs]


# The calls the topology evidence tools make for one project (doc 10, 6.2), found by reading
# the project the way the tools do: its groups, its pipeline definitions and its repos.
# The plan's quiet-window reads (doc 10, 10.2; ADR-058), as ado.analytics.pipeline_runs sends
# them. The rig serves them by path, since the date moves with every run.
def plan_runs_call(project: str, since: date) -> Call:
    return Call(
        f"plan/pipeline_runs.{slug(project)}",
        f"/{quote(project, safe='')}/_odata/v4.0-preview/PipelineRuns",
        runs_params(since),
        ANALYTICS,
    )


def topology_calls(client: httpx.Client, org: str, project: str) -> list[Call]:
    v = {"api-version": "7.1"}
    p = quote(project, safe="")
    folder = f"topology/{slug(project)}"
    get_project = Call(f"{folder}/get_project", f"/_apis/projects/{p}", v)
    project_id = client.get(get_project.url(org), params=v).json()["id"]
    descriptor_call = Call(
        f"{folder}/graph_descriptor", f"/_apis/graph/descriptors/{project_id}", GRAPH_API, VSSPS
    )
    descriptor = client.get(descriptor_call.url(org), params=GRAPH_API).json()["value"]
    groups_call = Call(
        f"{folder}/graph_groups", "/_apis/graph/groups", groups_params(descriptor), VSSPS
    )
    groups = _values(client, org, groups_call)
    group_names = _named(
        folder, "memberships", (str(g["principalName"]).split("\\")[-1] for g in groups)
    )
    memberships = [
        Call(name, f"/_apis/graph/memberships/{quote(str(g['descriptor']), safe='')}",
             {**GRAPH_API, "direction": "down"}, VSSPS)
        for name, g in zip(group_names, groups, strict=True)
    ]  # fmt: skip
    definitions_call = Call(
        f"{folder}/build_definitions", f"/{p}/_apis/build/definitions", DEFINITIONS_PARAMS
    )
    readable = [
        (definition, found)
        for definition in _values(client, org, definitions_call)
        if (found := readable_yaml(definition)) is not None
    ]
    yaml_names = _named(folder, "pipeline_yaml", (str(d["name"]) for d, _ in readable))
    yamls = [
        Call(name, items_path(project, repo), file_params(path, branch))
        for name, (_, (repo, path, branch)) in zip(yaml_names, readable, strict=True)
    ]
    repos_call = Call(
        f"{folder}/list_repos", f"/{p}/_apis/git/repositories", {**v, "includeHidden": "true"}
    )
    repos = [str(r["name"]) for r in _values(client, org, repos_call)]
    gitmodules = [
        Call(name, items_path(project, repo), file_params("/.gitmodules"))
        for name, repo in zip(_named(folder, "gitmodules", repos), repos, strict=True)
    ]
    work_items = Call(
        f"{folder}/work_items", work_items_path(project), dict(WORK_ITEM_COUNT), ANALYTICS
    )
    return [
        get_project, descriptor_call, groups_call, *memberships,
        definitions_call, *yamls, repos_call, *gitmodules, work_items,
    ]  # fmt: skip


# A skill's fixtures are refreshed from their own recorded requests (doc 10, 3.5): each response
# file named by the skill's fixture cases, once, in case order.
def find_skill(pack: SkillPack, name: str) -> Skill:
    for skill in pack.skills.values():
        if skill.ref.partition("@")[0] == name:
            return skill
    raise SystemExit(f"no skill {name} in {pack.ref}")


def skill_calls(skill: Skill) -> list[Call]:
    calls: list[Call] = []
    seen: set[str] = set()
    for case in skill.fixtures:
        for file_name in case.responses:
            if file_name in seen:
                continue
            seen.add(file_name)
            record = json.loads((skill.folder / SKILL_FIXTURES / file_name).read_text("utf-8"))
            request = record["request"]
            host = request.get("host", ADO)
            calls.append(
                Call(file_name.removesuffix(".json"), request["path"], request["params"], host)
            )
    return calls


def projects_in(calls: Iterable[Call]) -> list[str]:
    segments = (call.path.lstrip("/").split("/")[0] for call in calls)
    return sorted({unquote(segment) for segment in segments if segment != "_apis"})


# Recorded paths are scrubbed: an id in one was remapped and does not exist in the live org.
def scrubbed_ids(call: Call, kept: frozenset[str]) -> list[str]:
    return [found for found in GUID.findall(call.path) if found.lower() not in kept]


def _fetch(client: httpx.Client, org: str, call: Call) -> dict[str, JsonValue]:
    response = client.get(call.url(org), params=call.params)
    print(f"{call.name}: {response.status_code}", file=sys.stderr)
    return {
        "request": call.request(),
        "status": response.status_code,
        "headers": {k: v for k, v in response.headers.items() if k.lower() in KEPT_HEADERS},
        "body": trimmed(response.json()) if response.content else None,
    }


# Scrubs every response with one scrubber; None if any sensitive string survives.
def _users_list(raw: Mapping[str, JsonValue]) -> bool:
    request = raw.get("request")
    return isinstance(request, dict) and str(request.get("path", "")).endswith(USERS_PATH)


def _scrubbed(
    raws: Mapping[str, dict[str, JsonValue]], scrubber: Scrubber, secrets: Iterable[str]
) -> dict[str, str] | None:
    # Users lists first: their aliases then do not depend on what else the skill recorded, so
    # every skill's recording of the list is the same (ADR-054).
    for raw in sorted(raws.values(), key=lambda r: not _users_list(r)):
        scrubber.collect(raw["body"])
    fixtures = {
        name: json.dumps(scrubber.record(raw), indent=2, ensure_ascii=False) + "\n"
        for name, raw in raws.items()
    }
    sensitive = [*secrets, *scrubber.sensitive_values()]
    for name, text in fixtures.items():
        found = leaks(text, sensitive)
        if found:
            print(f"{name}: {len(found)} sensitive strings survived scrubbing", file=sys.stderr)
            return None
    return fixtures


def _refresh_skill(
    client: httpx.Client,
    org: str,
    skill: Skill,
    scrubber: Scrubber,
    secrets: list[str],
) -> int:
    calls = skill_calls(skill)
    kept: frozenset[str] = frozenset()
    for project in projects_in(calls):
        path = f"/{quote(project, safe='')}/_apis/policy/types"
        types = _fetch(client, org, Call("policy_types", path, {"api-version": "7.1"}))
        kept |= policy_type_ids(types["body"])
    blocked = [call.name for call in calls if scrubbed_ids(call, kept)]
    if blocked:
        print(f"cannot replay {', '.join(blocked)}: the path holds a scrubbed id", file=sys.stderr)
        return 1
    raws = {call.name: _fetch(client, org, call) for call in calls}
    scrubber.kept_ids = kept
    fixtures = _scrubbed(raws, scrubber, secrets)
    if fixtures is None:
        return 1
    folder = skill.folder / SKILL_FIXTURES
    for name, text in fixtures.items():
        target = folder / f"{name}.json"
        changed = not target.is_file() or target.read_text("utf-8") != text
        target.write_text(text, encoding="utf-8")
        print(f"{skill.ref} {name}.json: {'changed' if changed else 'unchanged'}")
    return 0


# Records a skill's fixtures by running each fixture case's tool against the live org (GET
# only) and capturing every request it makes, in order, so tools that chain reads (an id from
# one response in the next request's path) record as they run. The case's responses name the
# captured exchanges in order; a count that differs is reported, not guessed.
RECORDER = CallerContext(
    run_id="run_record", tenant="fixture-recorder", principal="service:fixture-recorder",
    role=Role.READ,
)  # fmt: skip
PAT_ENV = "URMP_RECORD_PAT"


def _exchange(response: httpx.Response, org: str) -> dict[str, JsonValue]:
    request = response.request
    host = request.url.host
    record: dict[str, JsonValue] = {
        "method": request.method,
        "path": unquote(request.url.raw_path.decode().split("?")[0]).removeprefix(f"/{org}"),
        "params": dict(request.url.params),
    }
    if host != ADO:
        record["host"] = host
    return {
        "request": record,
        "status": response.status_code,
        "headers": {k: v for k, v in response.headers.items() if k.lower() in KEPT_HEADERS},
        "body": trimmed(response.json()) if response.content else None,
    }


async def _capture(org: str, pat: str, case: FixtureCase) -> list[dict[str, JsonValue]]:
    captured: list[dict[str, JsonValue]] = []

    async def keep(response: httpx.Response) -> None:
        if response.request.method != "GET":
            raise SystemExit(f"{case.tool} sent {response.request.method}; recording is GET only")
        await response.aread()
        captured.append(_exchange(response, org))

    def clock() -> datetime:
        return datetime.now(UTC)

    purpose = CredentialPurpose.ADO_API
    ref = SecretRef.parse(f"secret://env/{PAT_ENV}")
    source = PatSource(purpose, ref, "basic", {"env": EnvSecretBackend({PAT_ENV: pat})})
    limiter = RateLimiter(RATE_LIMITS, InMemoryBudgetStore(), clock)
    spec = ToolRegistry.from_specs(GATEWAY_TOOLS).get(case.tool)
    if spec is None:
        raise SystemExit(f"{case.tool} is not a gateway tool")
    hooks = {"response": [keep]}
    async with httpx.AsyncClient(event_hooks=hooks, timeout=30, follow_redirects=False) as http:
        ado = ProviderHttp(AdoDialect(org), http, CredentialBroker({purpose: source}, clock),
                           limiter, clock)  # fmt: skip
        ctx = ToolContext(caller=RECORDER, tool=spec.name, endpoint_class=spec.endpoint_class,
                          clients={"ado": ado})  # fmt: skip
        try:
            await spec.fn(ctx, spec.input_model.model_validate(case.args))
        except GatewayError as error:
            if case.error is None:
                raise SystemExit(f"{case.tool} {case.args}: {error.code}") from None
    return captured


# Read from the skill's folder alone: a new skill has no recordings yet, so the pack would not load.
def skill_cases(folder: Path) -> list[FixtureCase]:
    raw = yaml.safe_load((folder / SKILL_FIXTURES / FIXTURE_CASES).read_text("utf-8"))
    return TypeAdapter(list[FixtureCase]).validate_python(raw)


# The projects whose paths the captured requests read, e.g. /Payments/_apis/... .
def captured_projects(raws: Iterable[Mapping[str, JsonValue]]) -> list[str]:
    paths = [r.get("path") for raw in raws if isinstance(r := raw.get("request"), dict)]
    segments = (path.lstrip("/").split("/")[0] for path in paths if isinstance(path, str))
    return sorted({unquote(segment) for segment in segments if segment and segment != "_apis"})


def namespace_ids(body: JsonValue) -> frozenset[str]:
    values = body.get("value") if isinstance(body, dict) else None
    if not isinstance(values, list):
        return frozenset()
    ids = (item.get("namespaceId") for item in values if isinstance(item, dict))
    return frozenset(found.lower() for found in ids if isinstance(found, str))


def _product_ids(org: str, pat: str, projects: Iterable[str]) -> frozenset[str]:
    headers = {"Accept": "application/json"}
    with httpx.Client(
        auth=("", pat), headers=headers, timeout=30, follow_redirects=False
    ) as client:
        namespaces = _fetch(client, org, Call("namespaces", "/_apis/securitynamespaces", API_7_1))
        kept = namespace_ids(namespaces["body"])
        for project in projects:
            path = f"/{quote(project, safe='')}/_apis/policy/types"
            kept |= policy_type_ids(
                _fetch(client, org, Call("policy_types", path, API_7_1))["body"]
            )
    return kept


def _record_skill(org: str, pat: str, folder: Path, scrubber: Scrubber, secrets: list[str]) -> int:
    raws: dict[str, dict[str, JsonValue]] = {}
    for case in skill_cases(folder):
        captured = asyncio.run(_capture(org, pat, case))
        if len(captured) != len(case.responses):
            paths = [str(r.get("path")) for c in captured if isinstance(r := c["request"], dict)]
            print(f"{case.tool} {case.args}: made {len(captured)} requests {paths}, the case "
                  f"names {len(case.responses)}", file=sys.stderr)  # fmt: skip
            return 1
        for name, raw in zip(case.responses, captured, strict=True):
            raws.setdefault(name.removesuffix(".json"), raw)
    # Policy type and security namespace ids are product constants the tools and maps key on;
    # they are kept, not remapped.
    scrubber.kept_ids = _product_ids(org, pat, captured_projects(raws.values()))
    fixtures = _scrubbed(raws, scrubber, secrets)
    if fixtures is None:
        return 1
    for name, text in fixtures.items():
        (folder / SKILL_FIXTURES / f"{name}.json").write_text(text, encoding="utf-8")
        print(f"{folder.name} {name}.json: recorded")
    return 0


# Read-only: every call is a GET. Raw responses stay in memory; only scrubbed fixtures are
# written, and nothing is written if any sensitive string survives scrubbing.
def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Record scrubbed ADO fixtures (GET only).")
    parser.add_argument("--env", type=Path, required=True, help="KEY=VALUE file with the PAT")
    parser.add_argument("--skill", help="refresh one skill's fixtures, e.g. azure-devops/code.repo")
    parser.add_argument(
        "--record-skill",
        type=Path,
        help="record a skill folder's fixtures by running its tools live, "
        "e.g. skills/providers/azure-devops/project/project",
    )
    parser.add_argument(
        "--topology", action="store_true", help="record the topology evidence of every project"
    )
    parser.add_argument(
        "--plan-runs", action="store_true", help="record each project's recent pipeline runs"
    )
    parser.add_argument("--skills", type=Path, default=SKILLS_DIR)
    parser.add_argument("--project")
    parser.add_argument("--repo")
    parser.add_argument("--disabled-repo")
    parser.add_argument("--extra-project", action="append", default=[], metavar="PROJECT")
    parser.add_argument("--out", type=Path, default=FIXTURES_DIR)
    args = parser.parse_args(argv)
    if (
        args.skill is None
        and args.record_skill is None
        and not args.topology
        and not args.plan_runs
        and None in (args.project, args.repo, args.disabled_repo)
    ):
        parser.error("give --skill, --topology, or --project, --repo and --disabled-repo")
    env = read_env(args.env)
    org, pat = env["ORG_NAME"], env["AZURE_DEVOPS_EXT_PAT"]
    domains = tuple(d for d in (env.get("TENANT_DOMAIN"), env.get("HOME_DOMAIN")) if d)
    secrets = [org, pat, *domains]
    kept: frozenset[str] = frozenset()
    # The gateway's ADO dialect asks for JSON; without it the items API answers with the raw file.
    headers = {"Accept": "application/json"}
    with httpx.Client(
        auth=("", pat), headers=headers, timeout=30, follow_redirects=False
    ) as client:
        if args.record_skill is not None:
            return _record_skill(org, pat, args.record_skill, Scrubber(org, domains), secrets)
        if args.skill is not None:
            skill = find_skill(load_skill_pack(args.skills), args.skill)
            return _refresh_skill(client, org, skill, Scrubber(org, domains), secrets)
        if args.plan_runs:
            projects = _values(
                client, org, Call("projects", "/_apis/projects", {"api-version": "7.1"})
            )
            since = (datetime.now(UTC) - timedelta(days=30)).date()
            calls = [plan_runs_call(str(p["name"]), since) for p in projects]
        elif args.topology:
            projects = _values(
                client, org, Call("projects", "/_apis/projects", {"api-version": "7.1"})
            )
            calls = [c for p in projects for c in topology_calls(client, org, str(p["name"]))]
        else:
            calls = _calls(client, org, args.project, args.repo, args.disabled_repo)
            calls += [c for project in args.extra_project for c in project_calls(project)]
        raws = {call.name: _fetch(client, org, call) for call in calls}
    if not (args.topology or args.plan_runs):
        kept = policy_type_ids(raws["list_policy_types"]["body"])
    scrubber = Scrubber(org, domains, kept)
    fixtures = _scrubbed(raws, scrubber, secrets)
    if fixtures is None:
        return 1
    args.out.mkdir(parents=True, exist_ok=True)
    for name, text in fixtures.items():
        target = args.out / f"{name}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
