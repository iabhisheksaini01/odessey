from typing import Any

import pytest
from extraction_rig import PACK, REPO_SKILL, target_ref
from urmp_contracts.access_run import AccessSummary, Widening
from urmp_contracts.canonical.entity import Domain, Principal
from urmp_contracts.checklist import ChecklistQuestion, asked_item, unreadable_item
from urmp_contracts.discovery import (
    ActivityTimeouts,
    DomainPlan,
    DomainResult,
    DomainTask,
    EntityExtractionPlan,
    EntityInvocation,
    PlanSkip,
    RunInput,
    invocation_id,
)
from urmp_contracts.envelopes import ArtifactRef
from urmp_contracts.human import MAX_QUESTION, RoleGrants
from urmp_contracts.mapping_proposals import ProposedMapping, rule_proposal
from urmp_contracts.mapping_run import MappingIssue, UnmappedItem, unmapped_id
from urmp_contracts.org_dag import DroppedOp, OrgDagSummary
from urmp_contracts.reconcile import ReconcileItem, ReconcileSummary
from urmp_contracts.rules import RuleMatch
from urmp_contracts.target_snapshot import (
    PlannedTargetReads,
    TargetEvidence,
    TargetPick,
    TargetReadPlan,
    TargetSnapshot,
    read_everything,
)
from urmp_contracts.unknowns import InvestigatedUnknown, Unknown, UnknownFinding, unknown_id
from urmp_contracts.waves import PlanFinding, RepoLane, Wave, WavesSummary, WaveWindow
from urmp_control.engines.snapshot import target_candidates
from urmp_control.temporal.human import APPROVE
from urmp_control.temporal.story import (
    MAX_REASON,
    access_story,
    checklist_story,
    domain_story,
    mappings_story,
    org_dag_story,
    org_story,
    reconcile_story,
    result_story,
    target_reads_story,
    target_snapshot_story,
    unknowns_story,
    waves_story,
)
from urmp_control.temporal.workflows import (
    ACCEPT_ADMIN,
    CATALOG,
    DOMAIN_DECISION,
    DOWNGRADE,
    KEEP,
    SKIP,
    computes_access,
    hierarchy_decision,
    mapping_decision,
    reconcile_decision,
    skip_decision,
    unknown_decision,
    widening_decision,
)

pytestmark = pytest.mark.unit

# The run's story and the org plan's decisions (ADR-045): every line names who decided, a rule,
# an agent (AI) with its reason, a fallback or a human.
RUN = RunInput(
    tenant="contoso-poc",
    run_id="run_0007",
    timeouts=ActivityTimeouts(attempt_seconds=600, total_seconds=3600),
    started_by="user:starter-1",
    roles=RoleGrants(),
    reminder_seconds=60,
)


def plan(**changes: Any) -> DomainPlan:
    code = DomainTask(domain=Domain.CODE, order=2, skills=(REPO_SKILL.ref,), entities=("repo",),
                      reason="repos need their projects")  # fmt: skip
    base: dict[str, Any] = {
        "source": "agent",
        "pack": PACK.ref,
        "domains": (code,),
        "catalog_order": {Domain.CODE: 3},
        "skipped": (PlanSkip(kind="domain", target="identity", reason="no skill"),),
        "summary": "Code after projects.",
    }
    return DomainPlan.model_validate({**base, **changes})


SKIP_QUALITY = PlanSkip(
    kind="domain", target="quality", reason="no test plans", evidence=("ledger:4",)
)


class TestOrgStory:
    def test_the_agent_is_named_with_its_account(self) -> None:
        first, *_ = org_story(plan())
        assert first == "Org plan: Org Supervisor (AI) says: Code after projects."

    def test_each_domain_shows_its_order_reason_and_the_catalogs_order(self) -> None:
        assert "  order 2, catalog had 3: code: repos need their projects" in org_story(plan())

    def test_a_fallback_is_named_with_its_reason(self) -> None:
        first, *_ = org_story(plan(source="fallback", reason="model unavailable", summary=None))
        assert first == "Org plan: Org Supervisor fallback (model unavailable)"

    def test_proposed_skips_and_uncovered_parts_are_listed(self) -> None:
        lines = org_story(plan(proposed=(SKIP_QUALITY,)))
        assert "  proposes skipping domain quality: no test plans" in lines
        assert lines[-1] == "  not planned yet: 1 domains, 0 entities without a skill"


def test_each_mode_shows_who_picked_it_and_why() -> None:
    scope = {"project": "alpha"}
    invocation = EntityInvocation(
        tenant="contoso-poc", run_id="run_0007", pack=PACK.ref, skill=REPO_SKILL.ref,
        mode="deterministic", scope=scope, invocation_id=invocation_id(REPO_SKILL.ref, scope),
        volume=4, mode_source="agent", mode_reason="4 is under inline_max 80",
    )  # fmt: skip
    domain = EntityExtractionPlan(domain=Domain.CODE, source="agent", invocations=(invocation,))
    assert domain_story(domain) == [
        "Modes for code: domain supervisor (AI)",
        "  code.repo in alpha (4 items) -> deterministic [AI]: 4 is under inline_max 80",
    ]


# An org-level skill, such as users, has no scope values (ADR-046).
def test_an_org_level_invocation_is_shown_as_the_org() -> None:
    invocation = EntityInvocation(
        tenant="contoso-poc", run_id="run_0007", pack=PACK.ref, skill=REPO_SKILL.ref,
        mode="deterministic", scope={}, invocation_id=invocation_id(REPO_SKILL.ref, {}),
    )  # fmt: skip
    domain = EntityExtractionPlan(domain=Domain.CODE, source="agent", invocations=(invocation,))
    assert (
        domain_story(domain)[1]
        == "  code.repo in org (count unknown) -> deterministic [skill default]"
    )


# Doc 10, 7.4 (ADR-049): the operator, not the run, answers; blocking items are named.
def test_checklist_items_name_who_answers_and_what_blocks() -> None:
    question = ChecklistQuestion(
        key="public-projects", when="always", question="Public projects?", choices=("on", "off"),
        blocking=False,
    )  # fmt: skip
    asked = asked_item("azure-devops/governance.org-policies@0.1.0", question)
    refused = unreadable_item(
        "azure-devops/integrations.pat@0.1.0", "inv_0123456789abcdef01234567", "403", None
    )
    first, *items = checklist_story([asked, refused])
    assert first == (
        "Checklist for an operator (human): 2 items, 1 blocking plan approval. The run goes on."
    )
    assert items[0] == f"  {asked.id}: Public projects? (on / off)"
    assert items[1].startswith(f"  {refused.id} [blocking]: integrations.pat could not be read")


UNKNOWN_RECORD = "ent:contoso-poc:azure-devops:project-a:policy:7"
UNKNOWN = Unknown(
    id=unknown_id(UNKNOWN_RECORD, "status-producer"),
    skill="azure-devops/code.repo-policy@0.2.0",
    kind="status-producer",
    record_id=UNKNOWN_RECORD,
    record={"id": UNKNOWN_RECORD},
    question="Which service posts this status?",
)
CLASSIFIED = InvestigatedUnknown(
    unknown=UNKNOWN,
    finding=UnknownFinding(
        classification="extension",
        producer="publisher-a.scanner",
        evidence=("ado.extensions.list_installed: publisher-a.scanner",),
        reason="The genre names the extension.",
    ),
    source="agent",
)
UNCLEAR = InvestigatedUnknown(
    unknown=UNKNOWN,
    finding=UnknownFinding(classification="unclear", reason="Could not finish."),
    source="fallback",
    reason="LLM_BLOCKED: no",
)


# Doc 10, 7.4 (ADR-050): who classified each unknown, on what evidence; a human confirms.
class TestUnknowns:
    def test_the_story_names_the_classification_its_producer_and_evidence(self) -> None:
        _, line, evidence = unknowns_story([CLASSIFIED])
        assert line == (
            f"  status-producer {UNKNOWN_RECORD} -> extension by publisher-a.scanner [AI]: "
            "The genre names the extension."
        )
        assert evidence == "    evidence: ado.extensions.list_installed: publisher-a.scanner"

    def test_the_story_says_when_the_fallback_classified(self) -> None:
        _, line = unknowns_story([UNCLEAR])
        assert "-> unclear [fallback: LLM_BLOCKED: no]" in line

    def test_a_classified_finding_is_confirmed_by_default(self) -> None:
        asked = unknown_decision(RUN, CLASSIFIED)
        assert (asked.id, asked.options, asked.default) == (
            f"dec:unknown:{UNKNOWN.id}",
            ("confirm", "reject"),
            "confirm",
        )
        assert "the Unknown Investigator (AI) classifies it extension" in asked.question
        assert "Evidence: ado.extensions.list_installed: publisher-a.scanner." in asked.question
        assert asked.evidence == (UNKNOWN_RECORD,)

    def test_an_unclear_finding_is_rejected_by_default(self) -> None:
        asked = unknown_decision(RUN, UNCLEAR)
        assert asked.default == "reject"
        assert "its fallback classifies it unclear" in asked.question


# Doc 10, 8.1 (ADR-051): queued items are named; a clean domain gets no extra line.
def test_a_domain_with_queued_items_says_so() -> None:
    plan = EntityExtractionPlan(domain=Domain.CODE, source="agent", invocations=())
    clean = DomainResult.collect(plan, [], [])
    queued = clean.model_copy(update={"unmapped": 2, "mapping_failed": 1})
    assert len(result_story(clean)) == 1
    assert result_story(queued)[1] == (
        "  mapping queue: 2 unmapped (for the Mapping Agent), 1 mapping_failed (a bug in the map)."
    )


def test_a_long_reason_is_cut() -> None:
    long = plan(summary="x" * (MAX_REASON * 2))
    first, *_ = org_story(long)
    assert first.endswith("...")
    assert len(first) < MAX_REASON + 60


class TestDecisions:
    def test_the_hierarchy_question_is_the_plans_story(self) -> None:
        asked = hierarchy_decision(RUN, plan())
        assert (asked.id, asked.options, asked.default) == (
            DOMAIN_DECISION,
            (APPROVE, CATALOG),
            APPROVE,
        )
        assert asked.question == "\n".join(org_story(plan()))

    def test_a_long_plan_is_cut_to_the_question_limit(self) -> None:
        many = tuple(
            PlanSkip(kind="entity", target=f"code.e{n}", reason="r" * 200, evidence=("ledger:1",))
            for n in range(40)
        )
        assert len(hierarchy_decision(RUN, plan(proposed=many)).question) == MAX_QUESTION

    def test_keeping_is_the_default_for_a_proposed_skip(self) -> None:
        asked = skip_decision(RUN, SKIP_QUALITY)
        assert (asked.id, asked.options, asked.default) == (
            f"{DOMAIN_DECISION}:skip:domain:quality",
            (KEEP, SKIP),
            KEEP,
        )
        assert asked.evidence == ("ledger:4",)
        assert "no test plans" in asked.question


# Doc 10, 8.4 (ADR-054): what access compiled to, and a human decides each widening to admin.
WIDENING = Widening(
    principal=Principal(kind="group", id="ent:contoso-poc:azure-devops:org:group:release-managers"),
    name="Release Managers",
    repositories=("cart-service", "web-app"),
)
ACCESS = AccessSummary(
    tenant="contoso-poc",
    run_id="run_0007",
    identities=6,
    repositories=4,
    grants=12,
    flagged=3,
    bypasses=2,
    rules={"block_force_push": 4, "restrict_updates": 1},
    widening=(WIDENING,),
)


class TestAccess:
    def test_the_story_counts_grants_and_rules(self) -> None:
        first, *_ = access_story(ACCESS)
        assert first == (
            "Access (rule): 6 identities on 4 repositories; 12 grants (3 flagged), "
            "2 bypass grants, rules: 4 block_force_push, 1 restrict_updates."
        )

    def test_the_story_names_each_widening(self) -> None:
        assert access_story(ACCESS)[-1] == (
            "  widens to admin: Release Managers (group) on cart-service, web-app"
        )

    def test_no_rules_say_none(self) -> None:
        first, *_ = access_story(ACCESS.model_copy(update={"rules": {}, "widening": ()}))
        assert first.endswith("rules: none.")

    def test_a_widening_is_downgraded_by_default(self) -> None:
        asked = widening_decision(RUN, WIDENING)
        assert asked.id.startswith("dec:access:")
        assert (asked.options, asked.default) == ((DOWNGRADE, ACCEPT_ADMIN), DOWNGRADE)
        assert asked.evidence == (WIDENING.principal.id,)
        assert "Release Managers (group)" in asked.question

    def test_the_decision_id_holds_no_principal_id(self) -> None:
        asked = widening_decision(RUN, WIDENING)
        assert "release-managers" not in asked.id
        assert asked.id == widening_decision(RUN, WIDENING).id

    def test_a_long_question_is_cut(self) -> None:
        many = WIDENING.model_copy(
            update={"repositories": tuple(f"repo-{i:03}" for i in range(200))}
        )
        asked = widening_decision(RUN, many)
        assert len(asked.question) <= MAX_QUESTION
        assert asked.question.endswith("...")


def test_access_is_computed_only_when_the_run_reads_access() -> None:
    access = DomainTask(domain=Domain.ACCESS, order=3, skills=(REPO_SKILL.ref,), reason="acl")
    assert not computes_access(plan())
    assert computes_access(plan(domains=(*plan().domains, access)))


# Doc 10, 9.1 (ADR-055): who picked the target reads and why, then what the snapshot found.
def target_evidence() -> TargetEvidence:
    return TargetEvidence(
        tenant="contoso-poc",
        run_id="run_0007",
        candidates=tuple(target_candidates(PACK.skills.values(), {"repository": 2}, "github")),
    )


class TestTargetSnapshot:
    def test_the_supervisor_and_each_pick_are_named(self) -> None:
        evidence = target_evidence()
        picks = tuple(
            TargetPick(skill=c.skill, read=c.entity != "identity.team", reason="counts")
            for c in evidence.candidates
        )
        planned = PlannedTargetReads(
            evidence=evidence, plan=TargetReadPlan(picks=picks, summary="Read the repos."),
            source="agent",
        )  # fmt: skip
        lines = target_reads_story(planned)
        assert lines[0] == "Target reads: Target Supervisor (AI) says: Read the repos."
        assert f"  read {target_ref('code.repo')} (required): counts" in lines
        assert f"  skip {target_ref('identity.team')}: counts" in lines

    def test_a_fallback_is_named_with_its_reason(self) -> None:
        evidence = target_evidence()
        planned = PlannedTargetReads(
            evidence=evidence, plan=read_everything(evidence), source="fallback",
            reason="model unavailable",
        )  # fmt: skip
        first, *_ = target_reads_story(planned)
        assert first == "Target reads: Target Supervisor fallback (model unavailable)"

    def test_the_snapshot_counts_each_kind(self) -> None:
        snapshot = TargetSnapshot(
            tenant="contoso-poc", run_id="run_0007", artifact=None,
            counts={"code.repo": 2, "identity.team": 0},
        )  # fmt: skip
        assert target_snapshot_story(snapshot) == [
            "Target snapshot (rule): 2 code.repo, 0 identity.team."
        ]


# Doc 10, 9.2 (ADR-056): each class counted; what asks a human and what is only noted, named.
def reconciled(label: str, classification: str, **more: Any) -> ReconcileItem:
    action = {"equivalent": "skip", "orphan": "report"}.get(classification, "decide")
    return ReconcileItem.model_validate({"entity": "code.repo", "key": f'["{label}"]',
                                         "label": f"code.repo:{label}",
                                         "classification": classification, "action": action,
                                         **more})  # fmt: skip


class TestReconcile:
    def test_counts_asks_and_noted_items_are_told(self) -> None:
        conflict = reconciled("common-lib", "conflict", detail="empty: GitHub false, desired true",
                              options=("rename_ours", "skip"), default="rename_ours")  # fmt: skip
        summary = ReconcileSummary(
            tenant="contoso-poc", run_id="run_0007",
            counts={"absent": 4, "conflict": 1, "equivalent": 1},
            asks=(conflict,),
            noted=(reconciled("ado_project", "equivalent", detail="superset (extra: Data)"),),
            notes=("n1",),
        )  # fmt: skip
        assert reconcile_story(summary) == [
            "Reconcile (rule): 4 absent, 1 conflict, 1 equivalent.",
            "  conflict code.repo:common-lib: empty: GitHub false, desired true "
            "(default rename_ours)",
            "  equivalent code.repo:ado_project: superset (extra: Data)",
            "  note: n1",
        ]

    def test_a_reconcile_question_names_the_object_why_and_the_options(self) -> None:
        conflict = reconciled("common-lib", "conflict", detail="empty differs",
                              options=("rename_ours", "delete_existing"), default="rename_ours",
                              needs_reason=("delete_existing",),
                              sources=("ent:t:azure-devops:p:repository:x",))  # fmt: skip
        asked = reconcile_decision(RUN, conflict)
        assert asked.id.startswith("dec:reconcile:")
        assert (asked.options, asked.default, asked.needs_reason) == (
            ("rename_ours", "delete_existing"), "rename_ours", ("delete_existing",),
        )  # fmt: skip
        assert asked.question.startswith("code.repo:common-lib exists on GitHub and is not ours")
        assert asked.evidence == ("ent:t:azure-devops:p:repository:x",)


# Doc 10, 10.1 (ADR-057): the operations per level, and each one a human's answer dropped.
def test_the_org_dag_counts_levels_and_names_what_was_dropped() -> None:
    ref = ArtifactRef(bucket="urmp-artifacts", key="contoso-poc/run_0007/plan/dag.jsonl.gz",
                      sha256="sha256:" + "a" * 64, size_bytes=10,
                      media_type="application/x-ndjson+gzip", records=7)  # fmt: skip
    summary = OrgDagSummary(
        tenant="contoso-poc", run_id="run_0007", artifact=ref, levels={"L2": 3, "L3": 4},
        dropped=(DroppedOp(entity="code.repo", target="legacy", kind="create",
                           why="a human chose to skip"),),
    )  # fmt: skip
    assert org_dag_story(summary) == [
        "Org DAG (rule): 7 operations: L2 3, L3 4.",
        "  plan: contoso-poc/run_0007/plan/dag.jsonl.gz",
        "  dropped create code.repo legacy: a human chose to skip",
    ]


# Doc 10, 10.2 (ADR-058): each repository's lane and why, each wave with its window, and what the
# Plan Reviewer should look at.
def test_waves_name_lanes_windows_and_findings() -> None:
    ref = ArtifactRef(bucket="urmp-artifacts", key="contoso-poc/run_0007/plan/waves.jsonl.gz",
                      sha256="sha256:" + "a" * 64, size_bytes=10,
                      media_type="application/x-ndjson+gzip", records=1)  # fmt: skip
    window = WaveWindow(weekday="saturday", start="02:00", hours=3, timezone="Asia/Kolkata",
                        source="default", runs=1)  # fmt: skip
    summary = WavesSummary(
        tenant="contoso-poc", run_id="run_0007", artifact=ref,
        repositories=(RepoLane(repository="Platform/common-lib", project="Platform",
                               target="common-lib-ado", lane="assisted",
                               why="a human decided something about it", wave=1, native=4,
                               decisions=1),),
        waves=(Wave(number=0, operations=40, window=window),
               Wave(number=1, repositories=("Platform/common-lib",), operations=5, window=window)),
        findings=(PlanFinding(kind="quiet_window_unknown", detail="wave 1: too few runs"),),
    )  # fmt: skip
    assert waves_story(summary) == [
        "Waves (rule): 1 repositories in 1 waves after the org-level wave 0.",
        "  assisted Platform/common-lib -> common-lib-ado (wave 1): a human decided something "
        "about it [4 native, 0 emulated, 0 gap, 0 pending, 1 decisions]",
        "  wave 0: 40 operations, window saturday 02:00 for 3 hours Asia/Kolkata (default)",
        "  wave 1: 5 operations, 1 repositories, window saturday 02:00 for 3 hours "
        "Asia/Kolkata (default)",
        "  finding quiet_window_unknown: wave 1: too few runs",
    ]


# Proposals from the rule library (doc 10, 11.2; ADR-064): named as rules, still asked.
class TestRuleProposals:
    ISSUE = MappingIssue(
        item_key="item_" + "a" * 24, kind="unmapped", source_signature="ado.policy.push",
        item={"type_id": "t"}, call={"project": "project-a"},
        emitted={"scope": {"kind": "project", "project": "project-a"}, "enforcement": "blocking"},
    )  # fmt: skip
    ITEM = UnmappedItem(
        id=unmapped_id("inv_0123456789abcdef01234567", ISSUE.item_key),
        invocation_id="inv_0123456789abcdef01234567",
        skill="azure-devops/code.push-policy@0.1.0", entity="push_policy", issue=ISSUE,
    )  # fmt: skip

    def proposed(self, outcome: str, similarity: float | None = None) -> ProposedMapping:
        emit = {
            "proposed_ir": {"blocked_paths": ["**/CON"]},
            "github_lowering": {"ruleset_rule": "file_path_restriction",
                                "level": "organization", "target": "repositories of project-a"},
        }  # fmt: skip
        match = RuleMatch.model_validate({
            "outcome": outcome, "evidence_sha256": "sha256:" + "a" * 64,
            "hit": {"rule": {"rule_id": "rule:push.reserved", "version": 2},
                    "lowering": "emulated", "emit": emit, "evidence": "entity: push_policy",
                    "similarity": similarity, "approved_by": "user:rule-approver",
                    "passed_validations": 3, "failed_validations": 1},
        })  # fmt: skip
        return ProposedMapping(
            item=self.ITEM.ref(), proposal=rule_proposal(match, self.ITEM), source="rule",
            rule=match,
        )  # fmt: skip

    def test_a_found_rule_is_asked_with_its_record_and_approve_preselected(self) -> None:
        decision = mapping_decision(RUN, self.proposed("found"))
        assert decision.default == APPROVE
        assert decision.evidence == (self.ITEM.id, "rule:push.reserved@2")
        assert "matches its signature exactly" in decision.question
        assert "3 passed and 1 failed sandbox runs, approved by user:rule-approver" in (
            decision.question
        )

    def test_a_candidate_says_it_waits_for_a_sandbox_run(self) -> None:
        decision = mapping_decision(RUN, self.proposed("candidate", 0.91))
        assert "0.91 similar" in decision.question
        assert "waits for a sandbox run on this item" in decision.question

    def test_the_story_names_the_rule_instead_of_the_agent(self) -> None:
        lines = mappings_story([self.proposed("found"), self.proposed("candidate", 0.91)])
        assert "[rule rule:push.reserved@2, exact, 3 validations]" in lines[1]
        assert "[rule rule:push.reserved@2, 0.91 similar, needs a sandbox run]" in lines[2]
