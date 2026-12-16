from pathlib import Path

import pytest
from gateway_fakes import caller
from urmp_contracts.errors import ConfigError
from urmp_contracts.tools.github import AttestedLogins, AttestedLookupArgs
from urmp_gateway.registry import ToolContext
from urmp_gateway.toolboxes.github.attested import AttestedMap, lookup

pytestmark = pytest.mark.unit

# Step 3 of identity resolution (doc 10, 8.3; ADR-053): logins attested for source addresses.
CSV = "ado_email,github_login\nAnn@Example.Invalid,ann-gh\nbob@example.invalid,bob-gh\n"


def attested(tmp_path: Path, text: str = CSV) -> AttestedMap:
    path = tmp_path / "attested.csv"
    path.write_text(text, "utf-8")
    return AttestedMap.load(path)


def test_addresses_are_looked_up_without_regard_to_case(tmp_path: Path) -> None:
    found = attested(tmp_path).lookup(["ANN@example.invalid", "nobody@example.invalid"])
    assert [(f.email, f.login) for f in found] == [("ann@example.invalid", "ann-gh")]


def test_no_file_means_the_step_is_not_available() -> None:
    assert AttestedMap.load(None) == AttestedMap(available=False)


def test_a_file_without_the_columns_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="columns"):
        attested(tmp_path, "email,login\na@example.invalid,a\n")


def test_an_address_with_two_logins_is_refused_by_line_not_value(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="line 3") as caught:
        attested(tmp_path, "ado_email,github_login\na@example.invalid,a\na@example.invalid,b\n")
    assert "a@example.invalid" not in str(caught.value)


def test_a_login_github_cannot_have_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="line 2"):
        attested(tmp_path, "ado_email,github_login\na@example.invalid,-bad-\n")


def test_a_missing_file_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="attested identities"):
        AttestedMap.load(tmp_path / "missing.csv")


async def test_the_tool_returns_only_the_asked_addresses(tmp_path: Path) -> None:
    ctx = ToolContext(caller=caller(), tool=lookup.name, attested=attested(tmp_path))
    args = AttestedLookupArgs(org="contoso-target", emails=("bob@example.invalid",))
    out = await lookup.fn(ctx, args)
    assert isinstance(out, AttestedLogins)
    assert (out.available, [i.login for i in out.items]) == (True, ["bob-gh"])
