from pathlib import Path
from typing import Any

import pytest
import yaml
from repo_layout import REPO_ROOT
from urmp_contracts.errors import ConfigError
from urmp_contracts.settings import load_settings
from urmp_control.cli import main
from urmp_control.profile import ado_org, github_org, retarget

pytestmark = pytest.mark.unit

# A profile for a client's orgs from an existing one (ADR-073): the orgs and scopes change, and
# nothing that names the old orgs' people or projects is carried over.
EXAMPLE = REPO_ROOT / "config" / "profiles" / "example.yaml"


def example() -> dict[str, Any]:
    raw: dict[str, Any] = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["gateway"]["deny"] = [{"provider": "ado", "org": "contoso-source", "project": "test1"}]
    raw["gateway"]["attested_identities"] = "/somewhere/attested.csv"
    raw["target"]["gei_user"] = "old-migrator"
    return raw


@pytest.mark.parametrize(
    ("url", "org"),
    [("https://dev.azure.com/fabrikam", "fabrikam"),
     ("https://dev.azure.com/fabrikam/", "fabrikam"),
     ("https://fabrikam.visualstudio.com", "fabrikam"),
     ("  https://dev.azure.com/fab-1 ", "fab-1")],
)  # fmt: skip
def test_the_ado_org_comes_from_its_url(url: str, org: str) -> None:
    assert ado_org(url) == org


@pytest.mark.parametrize("url", ["http://dev.azure.com/x", "https://dev.azure.com/x/proj",
                                 "https://example.invalid/x", "fabrikam"])  # fmt: skip
def test_anything_else_is_refused(url: str) -> None:
    with pytest.raises(ConfigError, match="ADO org URL"):
        ado_org(url)


@pytest.mark.parametrize("value", ["fabrikam-gh", "https://github.com/fabrikam-gh", "fabrikam-gh/"])
def test_the_github_org_is_its_name_or_url(value: str) -> None:
    assert github_org(value) == "fabrikam-gh"


def test_the_orgs_and_scopes_change_and_the_old_orgs_people_are_dropped() -> None:
    made = retarget(example(), "https://dev.azure.com/fabrikam", "fabrikam-gh", "fabrikam-sbx",
                    tenant="fabrikam")  # fmt: skip
    assert made["source"]["org_url"] == "https://dev.azure.com/fabrikam"
    assert (made["target"]["org"], made["target"]["sandbox_org"]) == ("fabrikam-gh",
                                                                      "fabrikam-sbx")  # fmt: skip
    scopes = {"ado_orgs": ["fabrikam"], "github_orgs": ["fabrikam-gh", "fabrikam-sbx"]}
    assert made["gateway"]["allowed_scopes"] == scopes
    assert "deny" not in made["gateway"]
    assert "attested_identities" not in made["gateway"]
    assert "gei_user" not in made["target"]
    assert made["tenant"] == "fabrikam"
    assert made["source"]["credential_ref"] == example()["source"]["credential_ref"]


def test_without_a_sandbox_org_none_is_kept() -> None:
    made = retarget(example(), "https://dev.azure.com/fabrikam", "fabrikam-gh")
    assert "sandbox_org" not in made["target"]
    assert made["gateway"]["allowed_scopes"]["github_orgs"] == ["fabrikam-gh"]


def test_a_tenant_must_be_a_slug() -> None:
    with pytest.raises(ConfigError, match="tenant"):
        retarget(example(), "https://dev.azure.com/fabrikam", "fabrikam-gh", tenant="Fab Rikam")


def test_the_command_writes_a_profile_that_loads_and_never_replaces_one(tmp_path: Path) -> None:
    out = tmp_path / "fabrikam.local.yaml"
    args = ["profile", "--profile", str(EXAMPLE), "--ado-org-url", "https://dev.azure.com/fabrikam",
            "--github-org", "https://github.com/fabrikam-gh", "--out", str(out)]  # fmt: skip
    assert main(args) == 0
    settings = load_settings(out, {})
    assert (str(settings.source.org_url).rstrip("/"), settings.target.org) == (
        "https://dev.azure.com/fabrikam", "fabrikam-gh",
    )  # fmt: skip
    before = out.read_text(encoding="utf-8")
    assert main(args) == 1
    assert out.read_text(encoding="utf-8") == before


def test_a_profile_that_does_not_load_is_not_left_behind(tmp_path: Path) -> None:
    out = tmp_path / "broken.local.yaml"
    broken = tmp_path / "base.yaml"
    raw = example()
    raw["plan"] = {"approvals_required": 99}
    broken.write_text(yaml.safe_dump(raw), encoding="utf-8")
    args = ["profile", "--profile", str(broken), "--ado-org-url", "https://dev.azure.com/fabrikam",
            "--github-org", "fabrikam-gh", "--out", str(out)]  # fmt: skip
    assert main(args) == 1
    assert not out.exists()
