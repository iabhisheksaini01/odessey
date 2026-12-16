import json
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest
from pack_builder import write_pack, write_skill
from pydantic import JsonValue
from record_ado_fixtures import (
    FIXTURE_DOMAIN,
    FIXTURE_ORG,
    Call,
    Scrubber,
    _scrubbed,
    captured_projects,
    descriptor_alias,
    find_skill,
    leaks,
    namespace_ids,
    plan_runs_call,
    policy_type_ids,
    project_calls,
    projects_in,
    scrubbed_ids,
    skill_calls,
    topology_calls,
    trimmed,
)
from urmp_contracts.skill_pack import load_skill_pack
from urmp_contracts.skills import Skill
from urmp_gateway.toolboxes.ado.graph import VSSPS
from urmp_gateway.toolboxes.ado.wit import ANALYTICS
from urmp_gateway.toolboxes.http import ADO_HOSTS

pytestmark = pytest.mark.unit

REAL_ORG = "realorg-x"
REAL_ID = "e17e4084-f707-4a0e-b56c-bf1ad5b00b39"


def alias(real: str) -> str:
    return descriptor_alias(real)


def scrubber() -> Scrubber:
    return Scrubber(REAL_ORG, ("corp.example.com",))


def test_org_name_is_replaced_in_any_case() -> None:
    url = f"https://dev.azure.com/{REAL_ORG.upper()}/_apis/projects"
    assert scrubber().text(url) == f"https://dev.azure.com/{FIXTURE_ORG}/_apis/projects"


def test_ids_are_remapped_consistently() -> None:
    s = scrubber()
    first = s.scrub({"id": REAL_ID, "url": f"https://x/{REAL_ID.upper()}"})
    assert isinstance(first, dict)
    assert first["id"] != REAL_ID
    assert first["url"] == f"https://x/{first['id']}"
    assert scrubber().scrub({"id": REAL_ID}) == {"id": first["id"]}


def test_emails_become_numbered_placeholders() -> None:
    s = scrubber()
    out = s.scrub({"uniqueName": "Ann@corp.example.com", "other": "ann@corp.example.com"})
    assert out == {
        "uniqueName": f"user1@{FIXTURE_DOMAIN}",
        "other": f"user1@{FIXTURE_DOMAIN}",
    }


def identity(name: str, email: str, descriptor: str) -> dict[str, JsonValue]:
    return {"displayName": name, "uniqueName": email, "descriptor": descriptor}


def test_identities_are_aliased_consistently() -> None:
    s = scrubber()
    out = s.scrub(
        {
            "creator": identity("Ann Lee", "ann@corp.example.com", "aad.AbC"),
            "createdBy": identity("Raj K", "raj@corp.example.com", "aad.XyZ"),
            "again": identity("Ann Lee", "ann@corp.example.com", "aad.AbC"),
        }
    )
    assert out == {
        "creator": identity("Contoso User 1", f"user1@{FIXTURE_DOMAIN}", alias("aad.AbC")),
        "createdBy": identity("Contoso User 2", f"user2@{FIXTURE_DOMAIN}", alias("aad.XyZ")),
        "again": identity("Contoso User 1", f"user1@{FIXTURE_DOMAIN}", alias("aad.AbC")),
    }


# Graph users carry the person's mailbox alias, for a guest the home address in #EXT# form.
def test_a_graph_users_directory_alias_is_replaced() -> None:
    s = scrubber()
    user: dict[str, JsonValue] = {
        "subjectKind": "user",
        "descriptor": "aad.AbCdEfGhIjKlMnOpQr",
        "displayName": "Ann Lee",
        "principalName": "ann@corp.example.com",
        "directoryAlias": "ann.lee_home.example#EXT#",
    }
    other: dict[str, JsonValue] = {
        **user,
        "descriptor": "aad.ZyXwVuTsRqPoNmLkJi",
        "displayName": "Raj K",
        "principalName": "raj@corp.example.com",
        "directoryAlias": "raj.k",
    }
    out = s.scrub({"value": [user, other]})
    text = json.dumps(out)
    assert "ann.lee" not in text
    assert "raj.k" not in text
    assert "home.example" not in text
    assert leaks(text, s.sensitive_values()) == []


# The alias is often the email's local part; the address must stay one whole placeholder.
def test_an_alias_inside_an_email_leaves_a_valid_placeholder_address() -> None:
    user: JsonValue = {
        "subjectKind": "user",
        "descriptor": "aad.AbCdEfGhIjKlMnOpQr",
        "displayName": "Ann Lee",
        "principalName": "ann.lee@corp.example.com",
        "mailAddress": "ann.lee@corp.example.com",
        "directoryAlias": "ann.lee",
    }
    out = scrubber().scrub(user)
    assert isinstance(out, dict)
    assert out["principalName"] == out["mailAddress"] == f"user1@{FIXTURE_DOMAIN}"
    assert out["directoryAlias"] == "contoso-user-1"


# The identities API nests a person's account, mail, alias, directory name and PUID under
# properties, each as {"$type": ..., "$value": ...}.
def test_identity_properties_are_replaced() -> None:
    def prop(value: str) -> dict[str, JsonValue]:
        return {"$type": "System.String", "$value": value}

    identity: dict[str, JsonValue] = {
        "id": REAL_ID,
        "descriptor": "Microsoft.TeamFoundation.Identity;abc",
        "subjectDescriptor": "aad.AbCdEfGhIjKlMnOpQr",
        "providerDisplayName": "Ann Lee",
        "properties": {
            "Account": prop("ann.lee@corp.example.com"),
            "Mail": prop("ann.lee@corp.example.com"),
            "DirectoryAlias": prop("ann.lee"),
            "DN": prop("CN=Ann Lee,OU=People"),
            "PUID": prop("10032000ABCDEF12"),
            "Description": prop("Ann's account"),
        },
    }
    s = scrubber()
    text = json.dumps(s.scrub({"value": [identity]}))
    for real in ("ann.lee", "Ann Lee", "10032000ABCDEF12", "corp.example.com", "Ann's"):
        assert real not in text
    assert leaks(text, s.sensitive_values()) == []


# Policy type ids are read for every project a live recording touched, and kept.
def test_captured_projects_come_from_the_request_paths() -> None:
    raws: list[dict[str, JsonValue]] = [
        {"request": {"path": "/Payments/_apis/policy/configurations"}},
        {"request": {"path": "/_apis/identities"}},
        {"request": {"path": "/Check%20out/_apis/git/repositories"}},
    ]
    assert captured_projects(raws) == ["Check out", "Payments"]


# ACLs key their entries by descriptor; an Entra user's descriptor holds the person's UPN.
def test_object_keys_are_scrubbed_too() -> None:
    upn = "ann.lee@corp.example.com"
    claims = f"Microsoft.IdentityModel.Claims.ClaimsIdentity;{REAL_ID}\\{upn}"
    acl: dict[str, JsonValue] = {
        "token": "repoV2/x",
        "acesDictionary": {claims: {"descriptor": claims, "allow": 2, "deny": 0}},
    }
    s = scrubber()
    text = json.dumps(s.scrub({"value": [acl]}))
    assert "ann.lee" not in text
    assert "corp.example.com" not in text
    assert REAL_ID not in text
    assert leaks(text, s.sensitive_values()) == []


def test_display_names_outside_identities_are_kept() -> None:
    policy_type: JsonValue = {"type": {"id": "x", "displayName": "Minimum number of reviewers"}}
    assert scrubber().scrub(policy_type) == policy_type


def test_identity_values_are_replaced_wherever_they_appear() -> None:
    s = scrubber()
    s.collect({"creator": identity("Ann Lee", "ann@corp.example.com", "aad.AbC")})
    avatar = "https://x/_apis/GraphProfile/MemberAvatars/aad.AbC"
    assert s.text(avatar) == f"https://x/_apis/GraphProfile/MemberAvatars/{alias('aad.AbC')}"
    assert s.text("pushed by Ann Lee") == "pushed by Contoso User 1"


def test_connection_data_user_is_an_identity() -> None:
    s = scrubber()
    out = s.scrub(
        {"authenticatedUser": {"providerDisplayName": "Ann Lee", "subjectDescriptor": "aad.Q"}}
    )
    assert out == {
        "authenticatedUser": {
            "providerDisplayName": "Contoso User 1",
            "subjectDescriptor": alias("aad.Q"),
        }
    }


def test_tenant_domain_is_replaced() -> None:
    assert scrubber().text("login.corp.example.com") == f"login.{FIXTURE_DOMAIN}"


def test_continuation_tokens_are_replaced() -> None:
    record = scrubber().record(
        {"status": 200, "headers": {"x-ms-continuationtoken": "opaque=="}, "body": None}
    )
    assert record["headers"] == {"x-ms-continuationtoken": "continuation-1"}


def test_numbers_and_booleans_are_kept() -> None:
    assert scrubber().scrub({"size": 10, "isDisabled": True, "x": None}) == {
        "size": 10,
        "isDisabled": True,
        "x": None,
    }


def test_leak_check_finds_real_values_and_foreign_emails() -> None:
    text = json.dumps({"a": "REALORG-X", "b": "x@corp.example.com", "c": f"u@{FIXTURE_DOMAIN}"})
    assert leaks(text, [REAL_ORG]) == [REAL_ORG, "x@corp.example.com"]


def test_continuation_tokens_are_not_treated_as_sensitive() -> None:
    s = scrubber()
    s.record({"status": 200, "headers": {"x-ms-continuationtoken": "2"}, "body": None})
    assert s.sensitive_values() == []


def test_scrubbed_record_passes_the_leak_check() -> None:
    s = scrubber()
    record = s.record(
        {
            "request": {"path": f"/{REAL_ORG}/x"},
            "status": 200,
            "headers": {},
            "body": {
                "creator": {"displayName": "Ann Lee", "uniqueName": "ann@corp.example.com"},
                "note": "reviewed by Ann Lee",
            },
        }
    )
    assert leaks(json.dumps(record), [REAL_ORG, "corp.example.com", *s.sensitive_values()]) == []
    assert "Ann Lee" in s.sensitive_values()


def test_extra_project_calls_read_hidden_repos_wikis_and_all_policies() -> None:
    calls = project_calls("Big Project")
    assert [(c.name, c.path, c.params) for c in calls] == [
        (
            "list_repos.big-project",
            "/Big%20Project/_apis/git/repositories",
            {"api-version": "7.1", "includeHidden": "true"},
        ),
        (
            "list_policies.big-project",
            "/Big%20Project/_apis/policy/configurations",
            {"api-version": "7.1"},
        ),
        ("list_wikis.big-project", "/Big%20Project/_apis/wiki/wikis", {"api-version": "7.1"}),
    ]


def test_product_ids_are_kept_while_other_ids_are_remapped() -> None:
    product = "FA4E907D-C16B-4A4C-9DFA-4906E5D171DD"
    s = Scrubber(REAL_ORG, (), kept_ids=frozenset({product.lower()}))
    assert s.scrub({"type": product, "repo": REAL_ID}) == {
        "type": product,
        "repo": scrubber().text(REAL_ID),
    }


def test_security_namespace_ids_are_product_ids() -> None:
    body: JsonValue = {"value": [{"namespaceId": "2E9EB7ED-3C0A-47D4-87C1-0FFDD275FD87"}, {"x": 1}]}
    assert namespace_ids(body) == {"2e9eb7ed-3c0a-47d4-87c1-0ffdd275fd87"}


def test_policy_type_ids_are_product_ids() -> None:
    body: JsonValue = {"value": [{"id": "A-1", "displayName": "Build"}, {"id": "b-2"}]}
    assert policy_type_ids(body) == frozenset({"a-1", "b-2"})


def recorded_skill(tmp_path: Path) -> Skill:
    root = write_pack(tmp_path)
    case = {"tool": "src.items.list", "responses": ["b.json", "a.json"], "output": "out.json"}
    second = {**case, "responses": ["a.json"], "output": "out.json"}
    folder = write_skill(root, cases=[case, second])

    def record(path: str) -> dict[str, Any]:
        return {"request": {"method": "GET", "path": path, "params": {"api-version": "7.1"}}}

    fixtures = folder / "fixtures"
    (fixtures / "b.json").write_text(json.dumps(record("/Project%20A/_apis/items")), "utf-8")
    (fixtures / "a.json").write_text(json.dumps(record("/_apis/things")), "utf-8")
    (fixtures / "out.json").write_text("{}", "utf-8")
    return find_skill(load_skill_pack(root), "provider-a/code.item")


def test_skill_calls_replay_each_recording_once_in_case_order(tmp_path: Path) -> None:
    calls = skill_calls(recorded_skill(tmp_path))
    assert calls == [
        Call("b", "/Project%20A/_apis/items", {"api-version": "7.1"}),
        Call("a", "/_apis/things", {"api-version": "7.1"}),
    ]


def test_projects_come_from_the_recorded_paths(tmp_path: Path) -> None:
    assert projects_in(skill_calls(recorded_skill(tmp_path))) == ["Project A"]


def test_skill_is_found_without_its_version(tmp_path: Path) -> None:
    assert recorded_skill(tmp_path).ref == "provider-a/code.item@0.1.0"


def test_unknown_skill_is_an_error(tmp_path: Path) -> None:
    root = write_pack(tmp_path)
    with pytest.raises(SystemExit, match=r"no skill provider-a/code\.none"):
        find_skill(load_skill_pack(root), "provider-a/code.none")


def test_a_skill_name_must_match_whole(tmp_path: Path) -> None:
    root = write_pack(tmp_path)
    write_skill(root, name="item-x")
    with pytest.raises(SystemExit, match="no skill"):
        find_skill(load_skill_pack(root), "provider-a/code.item")


def test_a_path_holding_a_scrubbed_id_cannot_be_replayed() -> None:
    call = Call("x", f"/_apis/policy/types/{REAL_ID}", {})
    assert scrubbed_ids(call, frozenset()) == [REAL_ID]
    assert scrubbed_ids(call, frozenset({REAL_ID})) == []


def test_service_definitions_are_trimmed_and_access_mappings_kept() -> None:
    mappings: list[JsonValue] = [
        {"moniker": "HostGuidAccessMapping", "accessPoint": "https://tfsprodcin2.example/"}
    ]
    body: JsonValue = {
        "deploymentType": "hosted",
        "locationServiceData": {
            "accessMappings": mappings,
            "serviceDefinitions": [{"serviceType": "core"}],
        },
    }
    assert trimmed(body) == {
        "deploymentType": "hosted",
        "locationServiceData": {"accessMappings": mappings, "serviceDefinitions": []},
    }


def test_bodies_without_service_definitions_are_unchanged() -> None:
    body: JsonValue = {"count": 1, "value": [{"id": REAL_ID}]}
    assert trimmed(body) == body


GROUP_DESCRIPTOR = "vssgp.Uy0xLTktMTU1MTM3NDI0NS0yNjQ3ODM4ODMwLTEwMDk1MjE0NzM"
USER_DESCRIPTOR = "aad.MDgyZTA4YjQtYWE1OC03Nzc2LWIzMTItNmVkNzIyMzI2MDIz"


def test_descriptors_keep_their_subject_type() -> None:
    out = scrubber().scrub(
        {"containerDescriptor": GROUP_DESCRIPTOR, "memberDescriptor": USER_DESCRIPTOR}
    )
    assert out == {
        "containerDescriptor": alias(GROUP_DESCRIPTOR),
        "memberDescriptor": alias(USER_DESCRIPTOR),
    }
    assert str(out["containerDescriptor"]).startswith("vssgp.contoso-")


def test_descriptors_are_replaced_inside_urls_too() -> None:
    s = scrubber()
    href = f"https://vssps.dev.azure.com/{REAL_ORG}/_apis/Graph/Memberships/{USER_DESCRIPTOR}"
    out = s.scrub({"memberDescriptor": USER_DESCRIPTOR, "href": href})
    assert out == {
        "memberDescriptor": alias(USER_DESCRIPTOR),
        "href": f"https://vssps.dev.azure.com/{FIXTURE_ORG}/_apis/Graph/Memberships/"
        f"{alias(USER_DESCRIPTOR)}",
    }
    assert USER_DESCRIPTOR in s.sensitive_values()


def test_aliased_descriptors_are_not_aliased_again() -> None:
    assert scrubber().text("aad.contoso-1") == "aad.contoso-1"


def test_group_names_are_kept_while_their_descriptors_are_aliased() -> None:
    group: dict[str, JsonValue] = {
        "subjectKind": "group",
        "displayName": "Contributors",
        "principalName": "[Payments]\\Contributors",
        "descriptor": GROUP_DESCRIPTOR,
    }
    s = scrubber()
    assert s.scrub(group) == {**group, "descriptor": alias(GROUP_DESCRIPTOR)}
    assert "Contributors" not in s.sensitive_values()


def test_a_call_on_another_host_is_sent_there_and_recorded_with_it() -> None:
    call = Call("g", "/_apis/graph/groups", {"api-version": "7.1-preview.1"}, VSSPS)
    assert call.url(REAL_ORG) == f"https://{VSSPS}/{REAL_ORG}/_apis/graph/groups"
    assert call.request()["host"] == VSSPS
    assert "host" not in Call("p", "/_apis/projects", {}).request()


def test_the_seeded_org_hosts_are_the_gateway_dialect_hosts() -> None:
    assert {VSSPS, ANALYTICS} <= ADO_HOSTS


def graph_org(request: httpx.Request) -> httpx.Response:
    path = request.url.path.removeprefix(f"/{REAL_ORG}")
    bodies: dict[str, JsonValue] = {
        "/_apis/projects/Big Project": {"id": REAL_ID, "name": "Big Project"},
        f"/_apis/graph/descriptors/{REAL_ID}": {"value": "scp.c2NvcGU"},
        "/_apis/graph/groups": {
            "value": [
                {"principalName": "[Big Project]\\Contributors", "descriptor": "vssgp.QQ"},
                {"principalName": "[Big Project]\\Big Project Team", "descriptor": "vssgp.Qg"},
            ]
        },
        "/Big Project/_apis/build/definitions": {
            "value": [
                {
                    "name": "web ci",
                    "process": {"type": 2, "yamlFilename": "ci/azure-pipelines.yml"},
                    "repository": {"id": REAL_ID, "type": "TfsGit", "defaultBranch": "main"},
                },
                {"name": "classic", "process": {"type": 1}, "repository": {"type": "TfsGit"}},
                {
                    "name": "from github",
                    "process": {"type": 2, "yamlFilename": "a.yml"},
                    "repository": {"id": "org/repo", "type": "GitHub"},
                },
            ]
        },
        "/Big Project/_apis/git/repositories": {"value": [{"name": "web"}, {"name": "Web.Wiki"}]},
    }
    return httpx.Response(200, json=bodies[path])


def test_topology_calls_follow_the_groups_pipelines_and_repos_of_a_project() -> None:
    with httpx.Client(transport=httpx.MockTransport(graph_org)) as client:
        calls = topology_calls(client, REAL_ORG, "Big Project")
    named = {c.name: c for c in calls}
    assert list(named) == [
        "topology/big-project/get_project",
        "topology/big-project/graph_descriptor",
        "topology/big-project/graph_groups",
        "topology/big-project/memberships.contributors",
        "topology/big-project/memberships.big-project-team",
        "topology/big-project/build_definitions",
        "topology/big-project/pipeline_yaml.web-ci",
        "topology/big-project/list_repos",
        "topology/big-project/gitmodules.web",
        "topology/big-project/gitmodules.web-wiki",
        "topology/big-project/work_items",
    ]
    groups = named["topology/big-project/graph_groups"]
    assert (groups.host, groups.params["scopeDescriptor"]) == (VSSPS, "scp.c2NvcGU")
    assert named["topology/big-project/memberships.contributors"].path == (
        "/_apis/graph/memberships/vssgp.QQ"
    )
    yaml = named["topology/big-project/pipeline_yaml.web-ci"]
    assert yaml.path == f"/Big%20Project/_apis/git/repositories/{REAL_ID}/items"
    assert (yaml.params["path"], yaml.params["versionDescriptor.version"]) == (
        "/ci/azure-pipelines.yml",
        "main",
    )
    assert named["topology/big-project/work_items"].host == ANALYTICS


def test_two_names_with_one_slug_cannot_both_be_recorded() -> None:
    def twins(request: httpx.Request) -> httpx.Response:
        body = graph_org(request)
        if request.url.path.endswith("/_apis/graph/groups"):
            twin = [
                {"principalName": f"[P]\\{n}", "descriptor": "vssgp.QQ"} for n in ("A B", "a-b")
            ]
            return httpx.Response(200, json={"value": twin})
        return body

    with (
        httpx.Client(transport=httpx.MockTransport(twins)) as client,
        pytest.raises(SystemExit, match="a-b"),
    ):
        topology_calls(client, REAL_ORG, "Big Project")


def test_an_identity_email_is_learned_before_any_text_is_replaced() -> None:
    s = scrubber()
    s.collect({"creator": identity("Ann Lee", "Ann@corp.example.com", "aad.AbC")})
    assert "ann@corp.example.com" in s.sensitive_values()


# A personal access token read through tokenadmin: ADO returns the secret fields empty today,
# but a recording must never hold one if it ever does.
def test_session_token_secrets_are_redacted() -> None:
    s = scrubber()
    pat: dict[str, JsonValue] = {
        "authorizationId": REAL_ID,
        "displayName": "build bot",
        "token": "s3cr3t-token-value",
        "alternateToken": "s3cr3t-alternate",
        "scope": "vso.code",
    }
    out = s.scrub(pat)
    text = json.dumps(out)
    assert "s3cr3t" not in text
    assert leaks(text, s.sensitive_values()) == []
    assert "s3cr3t-token-value" in s.sensitive_values()
    assert isinstance(out, dict)
    assert out["scope"] == "vso.code"
    assert out["displayName"] == "build bot"


def test_empty_secret_fields_keep_their_shape() -> None:
    out = scrubber().scrub({"authorizationId": "a", "token": None, "alternateToken": ""})
    assert out == {"authorizationId": "a", "token": None, "alternateToken": ""}


def test_always_secret_fields_are_redacted_in_any_object() -> None:
    out = scrubber().scrub({"settings": {"password": "hunter2", "accessToken": "abc"}})
    assert "hunter2" not in json.dumps(out)
    assert "abc" not in json.dumps(out)


def test_an_acl_security_token_is_not_a_secret() -> None:
    acl: JsonValue = {"token": "repoV2/x", "inheritPermissions": True}
    assert scrubber().scrub(acl) == acl


# A web hook's receiver URL can carry a token in its path or query, and its other consumer
# inputs hold credentials and header values (ADR-076): only the URL's scheme and host remain.
def test_a_service_hook_keeps_only_its_receivers_scheme_and_host() -> None:
    s = scrubber()
    hook: dict[str, JsonValue] = {
        "eventType": "git.push",
        "consumerInputs": {
            "url": "https://hooks.example.invalid/in/abc?token=s3cr3t-in-query",
            "basicAuthPassword": "s3cr3t-password",
            "httpHeaders": "X-Key:s3cr3t-header",
            "resourceDetailsToSend": "all",
        },
    }
    out = s.scrub(hook)
    text = json.dumps(out)
    assert "s3cr3t" not in text
    assert "/in/abc" not in text
    assert isinstance(out, dict)
    inputs = out["consumerInputs"]
    assert isinstance(inputs, dict)
    assert inputs["url"] == "https://hooks.example.invalid/receiver"
    assert sorted(inputs) == ["basicAuthPassword", "httpHeaders", "resourceDetailsToSend", "url"]
    assert out["eventType"] == "git.push"


# A commit's author and committer are people: {name, email, date}, with no identity markers.
def test_commit_authors_are_aliased_as_people() -> None:
    s = scrubber()
    commit: JsonValue = {
        "author": {"name": "Ann Lee", "email": "ann@corp.example.com", "date": "2026-12-01"},
        "committer": {"name": "Ann Lee", "email": "ann@corp.example.com", "date": "2026-12-01"},
        "comment": "Fix billing, reviewed by Ann Lee",
    }
    text = json.dumps(s.scrub(commit))
    assert "Ann Lee" not in text
    assert "corp.example.com" not in text
    assert leaks(text, s.sensitive_values()) == []


# Every skill's recording of the users list must alias addresses the same way, whatever else
# the skill recorded first, so the rig serves one consistent org (ADR-053).
def test_a_users_addresses_are_learned_in_the_users_own_order() -> None:
    def user(name: str, mark: str) -> dict[str, JsonValue]:
        address = f"{name.lower()}@corp.example.com"
        return {"descriptor": f"aad.{mark * 20}", "displayName": name, "mailAddress": address,
                "principalName": address}  # fmt: skip

    users: JsonValue = {"value": [user("Ann", "A"), user("Bob", "B")]}
    commits: JsonValue = {"value": [{"author": {"name": "Bob", "email": "bob@corp.example.com",
                                                "date": "d"}}]}  # fmt: skip
    s = scrubber()
    s.collect(users)
    s.collect(commits)
    out = json.dumps(s.scrub(users))
    assert out.index("user1@") < out.index("user2@")
    assert json.dumps(s.scrub(commits)).count("user2@example.invalid") == 1


# The users list is learned before anything else a skill recorded, so its descriptors and
# addresses get the same aliases in every skill's recording of it (ADR-054).
def test_the_users_list_is_aliased_first_whatever_was_recorded_before_it() -> None:
    group: dict[str, JsonValue] = {
        "descriptor": "vssgp." + "G" * 20, "displayName": "Group", "subjectKind": "group",
    }  # fmt: skip
    address = "ann@corp.example.com"
    user: dict[str, JsonValue] = {
        "descriptor": "aad." + "U" * 20, "displayName": "Ann", "subjectKind": "user",
        "mailAddress": address, "principalName": address,
    }  # fmt: skip

    def raw(path: str, body: JsonValue) -> dict[str, JsonValue]:
        return {"request": {"path": path}, "status": 200, "headers": {}, "body": body}

    raws = {
        "groups": raw("/_apis/graph/groups", {"value": [group]}),
        "users": raw("/_apis/graph/users", {"value": [user]}),
    }
    fixtures = _scrubbed(raws, scrubber(), [])
    assert fixtures is not None
    assert f'"{alias(str(user["descriptor"]))}"' in fixtures["users"]
    assert f'"{alias(str(group["descriptor"]))}"' in fixtures["groups"]


# Descriptors sit in request paths; the rig serves one answer per path, so every recording names
# a subject alike and different subjects differently, in any order (ADR-054).
def test_descriptor_aliases_are_the_same_in_every_recording_and_differ_by_subject() -> None:
    first, second = scrubber(), scrubber()
    first.scrub({"a": {"descriptor": USER_DESCRIPTOR}, "b": {"descriptor": GROUP_DESCRIPTOR}})
    second.scrub({"b": {"descriptor": GROUP_DESCRIPTOR}, "a": {"descriptor": USER_DESCRIPTOR}})
    assert first.text(USER_DESCRIPTOR) == second.text(USER_DESCRIPTOR)
    assert first.text(USER_DESCRIPTOR) != first.text(GROUP_DESCRIPTOR)


# The plan's pipeline-run reads (ADR-058): one Analytics query per project, as the tool sends it.
def test_a_plan_runs_call_asks_analytics_for_runs_since_a_date() -> None:
    call = plan_runs_call("Big Project", date(2026, 11, 9))
    assert (call.name, call.host) == ("plan/pipeline_runs.big-project", "analytics.dev.azure.com")
    assert call.path == "/Big%20Project/_odata/v4.0-preview/PipelineRuns"
    assert call.params == {"$select": "PipelineRunId,StartedDate,CompletedDate",
                           "$filter": "CompletedDate ge 2026-11-09T00:00:00Z"}  # fmt: skip
