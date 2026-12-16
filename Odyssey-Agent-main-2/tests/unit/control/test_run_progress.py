import pytest
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.discovery import (
    DomainResult,
    EntityExtractionPlan,
    EntityFailure,
    EntityInvocation,
    invocation_id,
)
from urmp_contracts.human import Abort, Decision, RoleGrants
from urmp_control.temporal.human import HumanGate
from urmp_control.temporal.workflows import run_progress

pytestmark = pytest.mark.unit

# What progress() shows while WF1 runs (doc 10, 5.3; ADR-037).
OPERATOR = "user:ops-1"
SKILL = "azure-devops/code.repo@0.2.0"
SCOPE = {"project": "alpha"}
INVOCATION = EntityInvocation(
    tenant="contoso-poc",
    run_id="run_0007",
    pack="urmp-skills@0.4.0",
    skill=SKILL,
    mode="deterministic",
    scope=SCOPE,
    invocation_id=invocation_id(SKILL, SCOPE),
)
PLAN = EntityExtractionPlan(domain=Domain.CODE, source="agent", invocations=(INVOCATION,))
FAILED = DomainResult.collect(PLAN, [], [EntityFailure.of(INVOCATION, "SCOPE_DENIED", "no")])


def gate() -> HumanGate:
    return HumanGate("user:starter-1", RoleGrants(operator=(OPERATOR,)))


def test_progress_counts_the_domains_done_and_open_decisions() -> None:
    g = gate()
    g.ask(
        Decision(
            id="dec:discover:x:1", run_id="run_0007", question="q", options=("retry", "exclude")
        )
    )
    progress = run_progress("awaiting_decisions", g, 3, [FAILED])
    assert (progress.domains, progress.domains_done, progress.failures) == (3, 1, 1)
    assert (progress.pending_decisions, progress.abort_reason) == (1, None)


# The abort is accepted while the run still waits; the status says so at once.
def test_accepted_abort_shows_as_aborted_before_the_run_ends() -> None:
    g = gate()
    g.abort(Abort(reason="wrong org", by=OPERATOR))
    progress = run_progress("awaiting_decisions", g, 1, [FAILED])
    assert (progress.status, progress.abort_reason) == ("aborted", "wrong org")
