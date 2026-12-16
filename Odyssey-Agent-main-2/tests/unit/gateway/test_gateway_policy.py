from dataclasses import replace

import pytest
from urmp_contracts.envelopes import Role
from urmp_gateway.toolboxes import GATEWAY_TOOLS
from urmp_gateway.toolboxes.policy import gateway_policy

pytestmark = pytest.mark.unit

# Doc 10, 10.4 (ADR-060): a plan manifest pins the policy the gateway enforces; any change to
# the limits, a tool's role or the version gives a different digest.
LIMITS = b"github.rest.read: {rate: 10}\n"


def test_the_same_policy_gives_the_same_digest() -> None:
    assert gateway_policy(GATEWAY_TOOLS, LIMITS, "0.1.0") == gateway_policy(
        reversed(GATEWAY_TOOLS), LIMITS, "0.1.0"
    )


def test_changed_limits_change_the_digest() -> None:
    a = gateway_policy(GATEWAY_TOOLS, LIMITS, "0.1.0")
    b = gateway_policy(GATEWAY_TOOLS, LIMITS + b"#", "0.1.0")
    assert a.limits_sha256 != b.limits_sha256
    assert a.policy_sha256 != b.policy_sha256


def test_a_missing_tool_changes_the_digest() -> None:
    a = gateway_policy(GATEWAY_TOOLS, LIMITS, "0.1.0")
    b = gateway_policy(GATEWAY_TOOLS[1:], LIMITS, "0.1.0")
    assert a.tools_sha256 != b.tools_sha256


def test_a_new_version_changes_only_the_policy_digest() -> None:
    a = gateway_policy(GATEWAY_TOOLS, LIMITS, "0.1.0")
    b = gateway_policy(GATEWAY_TOOLS, LIMITS, "0.2.0")
    assert (a.tools_sha256, a.limits_sha256) == (b.tools_sha256, b.limits_sha256)
    assert a.policy_sha256 != b.policy_sha256


def test_the_gateway_serves_its_policy_tool() -> None:
    assert "gateway.policy.get" in {s.name for s in GATEWAY_TOOLS}


def test_a_tool_with_another_role_changes_the_digest() -> None:
    changed = (replace(GATEWAY_TOOLS[0], role=Role.EXECUTE), *GATEWAY_TOOLS[1:])
    a = gateway_policy(GATEWAY_TOOLS, LIMITS, "0.1.0")
    assert a.tools_sha256 != gateway_policy(changed, LIMITS, "0.1.0").tools_sha256
