from collections.abc import Mapping
from dataclasses import dataclass, field, replace

from urmp_contracts.envelopes import CallerContext, ToolErrorCode

from urmp_gateway.errors import GatewayError


# What a call touches. A tool leaves org unset when it works on the provider's configured org.
@dataclass(frozen=True, slots=True)
class Scope:
    provider: str
    org: str | None = None
    project: str | None = None
    repository: str | None = None


@dataclass(frozen=True, slots=True)
class DenyRule:
    provider: str
    org: str
    project: str | None = None
    repository: str | None = None

    def matches(self, scope: Scope) -> bool:
        pairs = (
            (self.provider, scope.provider),
            (self.org, scope.org),
            (self.project, scope.project),
            (self.repository, scope.repository),
        )
        return all(rule is None or _same(rule, value) for rule, value in pairs)


def _same(left: str, right: str | None) -> bool:
    return right is not None and left.casefold() == right.casefold()


def _scope_denied(message: str) -> GatewayError:
    return GatewayError(ToolErrorCode.SCOPE_DENIED, message)


# Checked on every call; nothing bypasses it, including tests and tooling (ADR-001).
@dataclass(frozen=True, slots=True)
class ScopePolicy:
    tenant: str
    home_orgs: Mapping[str, str]
    allowed_orgs: Mapping[str, frozenset[str]]
    denied: tuple[DenyRule, ...] = ()
    sandbox_orgs: frozenset[str] = field(default_factory=frozenset)

    def check(self, caller: CallerContext, scope: Scope) -> Scope:
        if caller.tenant != self.tenant:
            raise _scope_denied("caller tenant does not match the gateway tenant")
        org = scope.org or self.home_orgs.get(scope.provider)
        allowed = self.allowed_orgs.get(scope.provider, frozenset())
        if org is None or not any(_same(name, org) for name in allowed):
            raise _scope_denied("org is not in the gateway allow-list")
        resolved = replace(scope, org=org)
        if any(rule.matches(resolved) for rule in self.denied):
            raise _scope_denied("target matches a deny rule")
        in_sandbox = any(_same(name, org) for name in self.sandbox_orgs)
        if caller.principal_kind == "sandbox" and not in_sandbox:
            raise _scope_denied("sandbox principals work only in the sandbox org")
        return resolved
