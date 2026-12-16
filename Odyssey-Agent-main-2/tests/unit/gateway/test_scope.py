import pytest
from gateway_fakes import SCOPES, caller, worker
from urmp_contracts.envelopes import ToolErrorCode
from urmp_gateway.errors import GatewayError
from urmp_gateway.pipeline.scope import Scope

pytestmark = pytest.mark.unit


def scope_denied(scope: Scope, **overrides: object) -> str:
    with pytest.raises(GatewayError) as caught:
        SCOPES.check(caller(**overrides), scope)
    assert caught.value.code is ToolErrorCode.SCOPE_DENIED
    return caught.value.message


def test_home_org_fills_in_when_a_tool_names_none() -> None:
    resolved = SCOPES.check(caller(), Scope(provider="ado", project="Payments"))
    assert resolved.org == "contoso-source"


def test_allowed_org_passes_case_insensitively() -> None:
    SCOPES.check(caller(), Scope(provider="github", org="Contoso-Target", repository="api"))


def test_org_outside_the_allow_list_is_denied() -> None:
    assert "allow-list" in scope_denied(Scope(provider="github", org="someone-else"))


def test_provider_without_an_allow_list_is_denied() -> None:
    assert "allow-list" in scope_denied(Scope(provider="gitlab", org="contoso-source"))


def test_tenant_mismatch_is_denied() -> None:
    assert "tenant" in scope_denied(Scope(provider="ado"), tenant="fabrikam-poc")


@pytest.mark.parametrize("project", ["test1", "TEST1"])
def test_denied_project_is_refused(project: str) -> None:
    assert "deny" in scope_denied(Scope(provider="ado", project=project, repository="r"))


def test_deny_rule_does_not_reach_other_projects() -> None:
    SCOPES.check(caller(), Scope(provider="ado", project="test10"))


def test_sandbox_principal_stays_in_the_sandbox_org() -> None:
    sandbox = worker(principal="sandbox:rule-check")
    SCOPES.check(sandbox, Scope(provider="github", org="contoso-sandbox"))
    with pytest.raises(GatewayError, match="sandbox"):
        SCOPES.check(sandbox, Scope(provider="github", org="contoso-target"))


def test_sandbox_principal_cannot_touch_the_source() -> None:
    with pytest.raises(GatewayError, match="sandbox"):
        SCOPES.check(worker(principal="sandbox:rule-check"), Scope(provider="ado"))


def test_denial_names_the_rule_not_the_caller_input() -> None:
    message = scope_denied(Scope(provider="github", org="secret-looking-org"))
    assert "secret-looking-org" not in message
