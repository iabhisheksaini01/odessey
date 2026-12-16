from datetime import UTC, datetime
from pathlib import Path

import pytest
from repo_layout import SKILLS_DIR
from urmp_contracts.access_run import AccessSummary, Widening
from urmp_contracts.canonical.entity import Principal
from urmp_contracts.dry_run import OpDryRun
from urmp_contracts.envelopes import ArtifactRef, Precondition, PreconditionStatus, WouldAction
from urmp_contracts.errors import ConfigError
from urmp_contracts.human import HumanAnswer
from urmp_contracts.plan_review import (
    PlanEvidence,
    PlanReview,
    PlanReviewResult,
    ProposedFinding,
    load_review_rules,
)
from urmp_contracts.waves import PlanFinding, RepoLane, WavesSummary
from urmp_control.agents.plan_reviewer import plan_reviewer_spec
from urmp_control.engines.review import (
    agent_findings,
    plan_evidence,
    review_digest,
    review_problems,
    rule_findings,
)

pytestmark = pytest.mark.unit

# Doc 10, 10.5 (ADR-061): the evidence pack names what an approver should look at, the pack's
# rules turn it into findings, and the agent may only add findings that cite the evidence.
RUN = "run_0007"
RULES = load_review_rules(SKILLS_DIR)
AT = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)
ARTIFACT = {
    "bucket": "urmp-test",
    "key": "contoso/run_0007/plan/waves.jsonl.gz",
    "sha256": "sha256:" + "a" * 64,
    "size_bytes": 1,
    "media_type": "application/x-ndjson+gzip",
    "records": 1,
}


def op(n: int, target: str, would: WouldAction, detail: str | None = None) -> OpDryRun:
    return OpDryRun(
        operation_id=f"op:{RUN}:{n:016x}",
        kind="create",
        entity="code.repo",
        target=target,
        would=would,
        detail=detail,
    )


def failed(result: OpDryRun, check: str) -> OpDryRun:
    pre = Precondition(check=check, status=PreconditionStatus.FAILED, detail=result.detail)
    return result.model_copy(update={"preconditions": (pre,)})


def lane(repository: str, gap: int = 0) -> RepoLane:
    project = repository.split("/")[0]
    return RepoLane(
        repository=repository, project=project, target="t", lane="expert", why="w", wave=1, gap=gap
    )


def waves(*findings: PlanFinding, lanes: tuple[RepoLane, ...] = ()) -> WavesSummary:
    return WavesSummary.model_validate(
        {
            "tenant": "contoso",
            "run_id": RUN,
            "artifact": ARTIFACT,
            "repositories": [x.model_dump() for x in lanes],
            "waves": [],
            "findings": [f.model_dump() for f in findings],
        }
    )


def proposed(cites: str, severity: str = "low") -> PlanReview:
    finding = ProposedFinding.model_validate(
        {
            "severity": severity,
            "domain": "code",
            "issue": "i",
            "suggestion": "s",
            "evidence": [cites],
        }
    )
    return PlanReview(summary="s", findings=(finding,))


DISABLED = failed(
    op(1, "legacy-billing", WouldAction.BLOCKED_PRECONDITION, "the ADO repository is disabled"),
    "source readable",
)
CASCADE = op(
    2, "legacy-billing", WouldAction.BLOCKED_PRECONDITION,
    "needs code.repo legacy-billing, which is blocked",
)  # fmt: skip
RESULTS = [DISABLED, CASCADE, op(3, "api", WouldAction.CREATE)]


def evidence(
    found: WavesSummary | None = None,
    access: AccessSummary | None = None,
    answers: tuple[HumanAnswer, ...] = (),
) -> PlanEvidence:
    return plan_evidence("contoso", RUN, RESULTS, found, access, (), answers)


def test_a_blocked_root_is_one_item_counting_what_it_blocks() -> None:
    (item,) = evidence().items
    assert item.id == "blocked_op:1"
    assert (item.facts["cause"], item.facts["dependents"]) == ("disabled", 1)


def test_a_disabled_source_is_a_medium_code_finding() -> None:
    (finding,) = rule_findings(evidence(), RULES)
    assert (finding.id, finding.severity, finding.domain) == (
        "rule:disabled-source", "medium", "code",
    )  # fmt: skip
    assert "legacy-billing is disabled" in finding.issue
    assert finding.evidence == ("blocked_op:1",)


def test_a_widening_is_a_high_access_finding() -> None:
    widened = Widening(
        principal=Principal(kind="identity", id="ent:contoso:azure-devops:aad:identity:g7"),
        name="Guest contractor",
        repositories=("Checkout/cart-service",),
    )
    access = AccessSummary(tenant="contoso", run_id=RUN, identities=1, repositories=1, grants=1,
                           flagged=1, bypasses=0, rules={}, widening=(widened,))  # fmt: skip
    found = {f.id: f for f in rule_findings(evidence(access=access), RULES)}
    assert found["rule:widening"].severity == "high"
    assert "Guest contractor" in found["rule:widening"].issue


def test_unknown_quiet_windows_and_gaps_are_findings() -> None:
    w = waves(
        PlanFinding(kind="quiet_window_unknown", detail="wave 0: 2 runs"),
        lanes=(lane("Payments/payments-api", gap=1),),
    )
    found = {f.id: f for f in rule_findings(evidence(w), RULES)}
    assert found["rule:quiet-window"].severity == "medium"
    assert "payments-api" in found["rule:rule-gap"].issue


def test_a_destructive_answer_is_a_finding() -> None:
    answer = HumanAnswer(kind="decision", key="dec:reconcile:1", choice="delete_existing",
                         by="user:a", at=AT, reason="an old copy")  # fmt: skip
    found = {f.id: f for f in rule_findings(evidence(answers=(answer,)), RULES)}
    assert "an old copy" in found["rule:destructive-decision"].issue


def test_two_items_of_one_rule_get_numbered_findings() -> None:
    w = waves(
        PlanFinding(kind="quiet_window_unknown", detail="wave 0"),
        PlanFinding(kind="quiet_window_unknown", detail="wave 1"),
    )
    ids = [f.id for f in rule_findings(evidence(w), RULES)]
    assert ids == ["rule:disabled-source", "rule:quiet-window", "rule:quiet-window.2"]


def test_agent_findings_must_cite_known_evidence() -> None:
    problems = review_problems(proposed("widening:9"), evidence())
    assert problems == ["finding 1 cites unknown evidence widening:9"]


def test_agent_findings_are_numbered_and_marked_as_the_agents() -> None:
    (finding,) = agent_findings(proposed("blocked_op:1", "medium"))
    assert (finding.id, finding.source) == ("agent:1", "agent")


def test_the_digest_changes_with_any_finding() -> None:
    findings = rule_findings(evidence(), RULES)
    changed = [findings[0].model_copy(update={"severity": "high"})]
    assert review_digest(findings) != review_digest(changed)


def test_a_rule_template_naming_a_missing_fact_is_a_config_error(tmp_path: Path) -> None:
    (tmp_path / "plan").mkdir()
    (tmp_path / "plan" / "review.yaml").write_text(
        "rules:\n  - {id: x, kind: blocked_op, severity: low, domain: d, issue: '{nope}',"
        " suggestion: s}\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="nope"):
        rule_findings(evidence(), load_review_rules(tmp_path))


def test_an_answer_without_a_reason_is_not_evidence() -> None:
    answer = HumanAnswer(kind="decision", key="dec:topology", choice="A", by="user:a", at=AT)
    assert [i.kind for i in evidence(answers=(answer,)).items] == ["blocked_op"]


def test_a_refused_operation_gets_the_refused_rule_not_the_first_of_its_kind() -> None:
    refused = op(4, "web", WouldAction.BLOCKED_PRECONDITION,
                 "bulk.gei.migrate_repo refused it (SCOPE_DENIED)")  # fmt: skip
    found = plan_evidence("contoso", RUN, [refused], None, None, (), ())
    (finding,) = rule_findings(found, RULES)
    assert (finding.id, finding.severity) == ("rule:refused", "critical")


def test_only_high_findings_must_be_acknowledged() -> None:
    w = waves(PlanFinding(kind="quiet_window_unknown", detail="wave 0"))
    widened = Widening(
        principal=Principal(kind="identity", id="ent:contoso:azure-devops:aad:identity:g7"),
        name="Guest contractor",
        repositories=("Checkout/cart-service",),
    )
    access = AccessSummary(tenant="contoso", run_id=RUN, identities=1, repositories=1, grants=1,
                           flagged=1, bypasses=0, rules={}, widening=(widened,))  # fmt: skip
    findings = tuple(rule_findings(evidence(w, access), RULES))
    review = PlanReviewResult(tenant="contoso", run_id=RUN, findings=findings, source="fallback",
                              reason="no model", review_sha256=review_digest(findings),
                              evidence=ArtifactRef.model_validate(ARTIFACT))  # fmt: skip
    assert review.must_acknowledge() == ("rule:widening",)


def guest_access() -> AccessSummary:
    widened = Widening(
        principal=Principal(kind="identity", id="ent:contoso:azure-devops:aad:identity:g7"),
        name="kim.lee example.invalid",
        repositories=("Checkout/cart-service",),
    )
    return AccessSummary(tenant="contoso", run_id=RUN, identities=1, repositories=1, grants=1,
                         flagged=1, bypasses=0, rules={}, widening=(widened,))  # fmt: skip


def test_a_persons_name_is_shown_to_approvers_but_withheld_from_the_model() -> None:
    found = evidence(access=guest_access())
    widening = next(i for i in found.items if i.kind == "widening")
    assert "kim.lee" not in widening.summary
    model_copy = next(i for i in found.for_model().items if i.kind == "widening")
    assert model_copy.facts["principal"] == "withheld"
    finding = next(f for f in rule_findings(found, RULES) if f.id == "rule:widening")
    assert "kim.lee example.invalid" in finding.issue


def test_the_reviewers_task_never_carries_a_persons_name() -> None:
    message = plan_reviewer_spec(evidence(access=guest_access())).task_message(
        evidence(access=guest_access()).model_dump(mode="json")
    )
    assert "kim.lee" not in str(message)


# Doc 10, 10.6 (ADR-062): a critical finding cannot be acknowledged; it stops approval.
def test_a_refused_write_is_critical_not_acknowledgeable() -> None:
    refused = op(5, "web", WouldAction.BLOCKED_PRECONDITION,
                 "github.teams.put refused it (PROVIDER_REJECTED)")  # fmt: skip
    found = tuple(rule_findings(plan_evidence("contoso", RUN, [refused]), RULES))
    review = PlanReviewResult(tenant="contoso", run_id=RUN, findings=found, source="fallback",
                              reason="no model", review_sha256=review_digest(found),
                              evidence=ArtifactRef.model_validate(ARTIFACT))  # fmt: skip
    assert (review.critical(), review.must_acknowledge()) == (("rule:refused",), ())


# Doc 10, 11.4 (ADR-066): a library rule the plan uses that was deprecated since the run found
# it is a high finding naming its successor; one no longer approved at all is critical.
def test_a_deprecated_library_rule_is_a_high_finding_naming_its_successor() -> None:
    evidence = plan_evidence("contoso-poc", RUN, [], library_rules=[
        ("rule:x@1", "deprecated", "rule:x@2"), ("rule:y@1", "approved", None),
    ])  # fmt: skip
    (finding,) = rule_findings(evidence, RULES)
    assert finding.id.startswith("rule:deprecated-rule")
    assert finding.severity == "high"
    assert "rule:x@1, which is deprecated; its successor is rule:x@2" in finding.issue


def test_a_library_rule_no_longer_approved_is_critical() -> None:
    evidence = plan_evidence("contoso-poc", RUN, [], library_rules=[
        ("rule:x@1", "rejected", None),
    ])  # fmt: skip
    (finding,) = rule_findings(evidence, RULES)
    assert finding.id.startswith("rule:unapproved-rule")
    assert finding.severity == "critical"
