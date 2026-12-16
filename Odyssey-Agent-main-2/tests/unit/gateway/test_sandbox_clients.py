from typing import Any

import pytest
from gateway_fakes import worker
from urmp_contracts.envelopes import ToolErrorCode
from urmp_gateway.errors import GatewayError
from urmp_gateway.pipeline.handler import SANDBOX_CLIENT, clients_for

pytestmark = pytest.mark.unit

# Which provider client a caller's tools use (doc 10, 11.3; ADR-065): a sandbox principal only
# the sandbox org's GitHub client, everyone else never it.
TARGET: Any = object()
SANDBOX: Any = object()
ADO: Any = object()
CLIENTS = {"ado": ADO, "github": TARGET, SANDBOX_CLIENT: SANDBOX}


def test_a_worker_never_sees_the_sandbox_client() -> None:
    assert dict(clients_for(worker(), CLIENTS)) == {"ado": ADO, "github": TARGET}


def test_a_sandbox_principals_github_is_the_sandbox_org() -> None:
    sandbox = worker(principal="sandbox:rule-validator")
    assert dict(clients_for(sandbox, CLIENTS)) == {"github": SANDBOX}


def test_a_sandbox_principal_without_a_sandbox_org_is_refused() -> None:
    sandbox = worker(principal="sandbox:rule-validator")
    with pytest.raises(GatewayError) as caught:
        clients_for(sandbox, {"ado": ADO, "github": TARGET})
    assert caught.value.code is ToolErrorCode.AUTHZ_DENIED
