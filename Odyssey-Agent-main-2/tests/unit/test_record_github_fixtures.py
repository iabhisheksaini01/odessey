import json

import pytest
from pydantic import JsonValue
from record_ado_fixtures import leaks
from record_github_fixtures import (
    FIXTURE_ORG,
    FIXTURE_ORG_ID,
    FREE_TEXT,
    PERSON_ID_BASE,
    GitHubScrubber,
    calls,
    sampled,
)

pytestmark = pytest.mark.unit

REAL_ORG = "Realorg-Target"
REAL_ID = 98765432
ENTERPRISE = "real-ent"


def scrubber() -> GitHubScrubber:
    return GitHubScrubber(REAL_ORG, REAL_ID, ENTERPRISE)


def test_org_login_is_replaced_in_any_case_and_inside_urls() -> None:
    body: JsonValue = {"login": REAL_ORG, "url": f"https://api.github.com/orgs/{REAL_ORG.lower()}"}
    assert scrubber().scrub(body) == {
        "login": FIXTURE_ORG,
        "url": f"https://api.github.com/orgs/{FIXTURE_ORG}",
    }


def test_org_id_is_replaced_as_a_number_and_inside_text() -> None:
    body: JsonValue = {"id": REAL_ID, "avatar_url": f"https://avatars.example/u/{REAL_ID}?v=4"}
    assert scrubber().scrub(body) == {
        "id": FIXTURE_ORG_ID,
        "avatar_url": f"https://avatars.example/u/{FIXTURE_ORG_ID}?v=4",
    }


def test_node_id_and_enterprise_are_replaced() -> None:
    body: JsonValue = {"node_id": "O_kgDOFxyz", "note": f"in {ENTERPRISE}"}
    scrubbed = scrubber().scrub(body)
    assert scrubbed == {"node_id": f"O_{FIXTURE_ORG}", "note": "in contoso-enterprise"}


def test_emails_become_placeholders() -> None:
    scrubbed = scrubber().scrub({"billing_email": "Owner@corp.example.com"})
    assert scrubbed == {"billing_email": "user1@example.invalid"}


def test_free_text_set_by_the_org_is_replaced() -> None:
    body: JsonValue = {key: "Real Corp text" for key in FREE_TEXT}
    assert scrubber().scrub(body) == dict(FREE_TEXT)


def test_unset_free_text_stays_unset() -> None:
    assert scrubber().scrub({"description": None}) == {"description": None}


def test_numbers_booleans_and_settings_are_kept() -> None:
    body: JsonValue = {
        "public_repos": 3,
        "two_factor_requirement_enabled": False,
        "plan": {"name": "team"},
    }
    assert scrubber().scrub(body) == body


def test_scrubbed_org_passes_the_leak_check() -> None:
    body: JsonValue = {
        "login": REAL_ORG,
        "id": REAL_ID,
        "html_url": f"https://github.com/{REAL_ORG}",
        "billing_email": "owner@corp.example.com",
        "company": ENTERPRISE,
    }
    text = json.dumps(scrubber().scrub(body))
    assert leaks(text, [REAL_ORG, str(REAL_ID), ENTERPRISE]) == []


def test_lists_are_sampled_at_every_depth() -> None:
    body: JsonValue = {"api": ["a", "b", "c"], "domains": {"website": [1, 2, 3, 4]}, "ok": True}
    assert sampled(body) == {"api": ["a", "b"], "domains": {"website": [1, 2]}, "ok": True}


def test_records_meta_the_org_and_its_property_schema_by_name() -> None:
    assert [(c.name, c.path) for c in calls(REAL_ORG)] == [
        ("meta", "/meta"),
        ("get_org", f"/orgs/{REAL_ORG}"),
        ("properties_schema", f"/orgs/{REAL_ORG}/properties/schema"),
        ("property_missing", f"/orgs/{REAL_ORG}/properties/schema/urmp_fixture_absent"),
    ]


def test_a_record_scrubs_its_request_path_and_body() -> None:
    raw: dict[str, JsonValue] = {
        "request": {"method": "GET", "path": f"/orgs/{REAL_ORG}", "params": {}},
        "status": 200,
        "headers": {},
        "body": {"login": REAL_ORG, "description": "Real Corp"},
    }
    assert scrubber().record(raw) == {
        "request": {"method": "GET", "path": f"/orgs/{FIXTURE_ORG}", "params": {}},
        "status": 200,
        "headers": {},
        "body": {"login": FIXTURE_ORG, "description": FREE_TEXT["description"]},
    }


# A target skill's recordings name people: team members and org members (ADR-055). Each person's
# login and id get a placeholder, everywhere they appear, in the order the recordings meet them.
REAL_LOGIN, REAL_USER_ID = "Real-Person", 4242424
PERSON: dict[str, JsonValue] = {
    "login": REAL_LOGIN,
    "id": REAL_USER_ID,
    "type": "User",
    "avatar_url": f"https://avatars.githubusercontent.com/u/{REAL_USER_ID}?v=4",
    "html_url": f"https://github.com/{REAL_LOGIN.lower()}",
}


def people_scrubber(*bodies: JsonValue) -> GitHubScrubber:
    found = scrubber()
    found.learn_people(bodies)
    return found


def test_a_persons_login_and_id_get_placeholders_everywhere() -> None:
    assert people_scrubber([PERSON]).scrub([PERSON]) == [
        {
            "login": "contoso-user-1",
            "id": PERSON_ID_BASE + 1,
            "type": "User",
            "avatar_url": f"https://avatars.githubusercontent.com/u/{PERSON_ID_BASE + 1}?v=4",
            "html_url": "https://github.com/contoso-user-1",
        }
    ]


def test_people_are_numbered_in_the_order_the_recordings_meet_them() -> None:
    other: dict[str, JsonValue] = {"login": "second-person", "id": 7, "type": "User"}
    found = people_scrubber([PERSON], {"inviter": other})
    both: dict[str, JsonValue] = {"a": other, "b": PERSON}
    second: dict[str, JsonValue] = {"login": "contoso-user-2", "id": PERSON_ID_BASE + 2}
    assert found.scrub(both) == {"a": {**second, "type": "User"}, "b": found.scrub(PERSON)}


def test_an_apps_bot_account_is_kept() -> None:
    bot: dict[str, JsonValue] = {"login": "migrator-app[bot]", "id": 99, "type": "Bot"}
    assert people_scrubber([bot]).scrub(bot) == bot


def test_scrubbed_people_pass_the_leak_check() -> None:
    text = json.dumps(people_scrubber([PERSON]).scrub([PERSON]))
    assert leaks(text, [REAL_LOGIN, str(REAL_USER_ID)]) == []


# The org's own free text is replaced; another object's name, such as a ruleset's, is kept.
def test_free_text_is_replaced_only_in_the_org_object() -> None:
    raw: dict[str, JsonValue] = {
        "request": {"method": "GET", "path": "/repos/x/rulesets/1", "params": {}},
        "status": 200,
        "headers": {},
        "body": {"name": "[urmp] main-protection", "description": None},
    }
    assert scrubber().record(raw)["body"] == {"name": "[urmp] main-protection", "description": None}
