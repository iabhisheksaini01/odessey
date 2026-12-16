import pytest
from pydantic import ValidationError
from urmp_contracts.envelopes import FieldChange, RequestPreview, WouldAction, WouldResult
from urmp_contracts.foundation import (
    FoundationApproval,
    FoundationCheck,
    FoundationReport,
    FoundationResult,
    FoundationSpec,
)
from urmp_contracts.manifests import args_digest
from urmp_contracts.settings import TargetBaseline, TargetProperty
from urmp_contracts.tools.github import CustomProperty, OrgBaseline
from urmp_control.engines.foundation import (
    BASELINE_CHECK,
    GEI_CHECK,
    PUT_PROPERTY,
    SANDBOX_CHECK,
    UPDATE_BASELINE,
    desired_baseline,
    desired_property,
    foundation_report,
    gei_check,
    planned,
    property_check_id,
    sandbox_check,
)

pytestmark = pytest.mark.unit

# The target foundation engine (doc 10, 6.3; ADR-043): the wanted state from the profile and the
# run's scopes, a check per dry run, and the manifest of the writes.
ORG = "contoso-target"
RUN = "run_0007"
PROJECTS = TargetProperty(
    name="ado_project",
    value_type="single_select",
    description="Azure DevOps project the repository came from",
    values_from="projects",
)
MANAGED = TargetProperty(
    name="urmp_managed", value_type="true_false", description="Managed by the platform"
)
SPEC = FoundationSpec(
    org=ORG,
    baseline=TargetBaseline(),
    custom_properties=(PROJECTS, MANAGED),
    sandbox_org="contoso-sandbox",
)
PREVIEW = RequestPreview(method="PATCH", path=f"/orgs/{ORG}", body_hash="sha256:" + "0" * 64)


def existing(values: tuple[str, ...] | None, **changes: object) -> CustomProperty:
    base = {
        "org": ORG,
        "property_name": "ado_project",
        "value_type": "single_select",
        "required": False,
        "default_value": None,
        "description": PROJECTS.description,
        "allowed_values": values,
        "values_editable_by": "org_actors",
    }
    return CustomProperty.model_validate({**base, **changes})


def update(*changes: FieldChange) -> WouldResult:
    return WouldResult(
        tool=UPDATE_BASELINE,
        would=WouldAction.UPDATE,
        request_preview=PREVIEW,
        current={},
        diff=list(changes),
    )


class TestBaseline:
    def test_the_baseline_comes_from_the_profile(self) -> None:
        assert desired_baseline(SPEC) == OrgBaseline(
            org=ORG, default_repository_permission="none", members_can_create_repositories=False
        )


class TestProperty:
    def test_a_new_select_offers_the_projects_in_scope_sorted(self) -> None:
        desired, problems = desired_property(ORG, PROJECTS, ("Platform", "Checkout"), None)
        assert desired == existing(("Checkout", "Platform"))
        assert problems == ()

    def test_values_already_offered_are_kept_first_and_new_ones_added(self) -> None:
        current = existing(("Payments", "Data"))
        desired, _ = desired_property(ORG, PROJECTS, ("Checkout", "Payments"), current)
        assert desired is not None
        assert desired.allowed_values == ("Payments", "Data", "Checkout")

    def test_a_superset_already_offered_is_left_as_it_is(self) -> None:
        current = existing(("Checkout", "Data", "Payments"))
        desired, _ = desired_property(ORG, PROJECTS, ("Payments",), current)
        assert desired == current

    def test_a_property_that_holds_no_values_gets_none(self) -> None:
        desired, _ = desired_property(ORG, MANAGED, ("Checkout",), None)
        assert desired is not None
        assert (desired.value_type, desired.allowed_values) == ("true_false", None)

    def test_a_project_name_github_cannot_offer_is_reported_and_left_out(self) -> None:
        desired, problems = desired_property(ORG, PROJECTS, ('say "hi"', "Checkout"), None)
        assert desired is not None
        assert desired.allowed_values == ("Checkout",)
        (problem,) = problems
        assert (problem.id, problem.status) == ("property:ado_project:values", "missing")
        assert 'say "hi"' in problem.detail

    def test_more_values_than_github_allows_is_a_conflict(self) -> None:
        names = tuple(f"p{n:03}" for n in range(201))
        desired, problems = desired_property(ORG, PROJECTS, names, None)
        assert desired is None
        (problem,) = problems
        assert (problem.id, problem.status) == (property_check_id("ado_project"), "conflict")

    def test_a_select_with_no_projects_to_offer_is_missing(self) -> None:
        desired, problems = desired_property(ORG, PROJECTS, (), None)
        assert desired is None
        assert [(p.id, p.status) for p in problems] == [("property:ado_project", "missing")]

    def test_a_property_of_another_type_is_a_conflict(self) -> None:
        current = existing(None, value_type="string")
        desired, problems = desired_property(ORG, PROJECTS, ("Checkout",), current)
        assert desired is None
        (problem,) = problems
        assert problem.status == "conflict"
        assert "string" in problem.detail


class TestPlanned:
    def test_nothing_to_do_is_ok_with_no_operation(self) -> None:
        noop = WouldResult(tool=UPDATE_BASELINE, would=WouldAction.NOOP, current={})
        check, operation = planned(RUN, BASELINE_CHECK, desired_baseline(SPEC), noop, "led_1")
        assert (check.status, check.evidence, operation) == ("ok", ("led_1",), None)

    def test_an_update_is_a_change_with_its_operation(self) -> None:
        change = FieldChange(path="default_repository_permission", current="read", proposed="none")
        baseline = desired_baseline(SPEC)
        check, operation = planned(RUN, BASELINE_CHECK, baseline, update(change), "led_1")
        assert check.status == "change"
        assert "default_repository_permission: read -> none" in check.detail
        assert operation is not None
        assert (operation.tool, operation.would, operation.diff) == (
            UPDATE_BASELINE,
            "update",
            (change,),
        )
        assert operation.args_sha256 == args_digest(baseline)

    def test_operation_ids_are_stable_and_differ_per_check(self) -> None:
        change = FieldChange(path="x", current=1, proposed=2)
        baseline = desired_baseline(SPEC)
        _, first = planned(RUN, BASELINE_CHECK, baseline, update(change), "led_1")
        _, again = planned(RUN, BASELINE_CHECK, baseline, update(change), "led_2")
        _, other = planned(RUN, "property:x", baseline, update(change), "led_3")
        assert first is not None
        assert again is not None
        assert other is not None
        assert first.operation_id == again.operation_id != other.operation_id

    def test_a_create_names_the_tool_of_the_plan(self) -> None:
        prop, _ = desired_property(ORG, MANAGED, (), None)
        assert prop is not None
        created = WouldResult(
            tool=PUT_PROPERTY,
            would=WouldAction.CREATE,
            request_preview=RequestPreview(
                method="PUT", path="/orgs/x", body_hash="sha256:" + "0" * 64
            ),
        )
        check, operation = planned(RUN, "property:urmp_managed", prop, created, "led_1")
        assert (check.status, check.detail) == ("change", "would be created")
        assert operation is not None
        assert (operation.tool, operation.would) == (PUT_PROPERTY, "create")

    def test_a_conflicting_plan_is_a_conflict_with_no_operation(self) -> None:
        conflict = WouldResult(tool=UPDATE_BASELINE, would=WouldAction.CONFLICT, current={})
        check, operation = planned(RUN, BASELINE_CHECK, desired_baseline(SPEC), conflict, "led_1")
        assert (check.status, operation) == ("conflict", None)


class TestManualItems:
    def test_a_sandbox_org_left_out_is_missing(self) -> None:
        check = sandbox_check(None, None, None)
        assert (check.id, check.status, check.evidence) == (SANDBOX_CHECK, "missing", ())

    def test_a_sandbox_org_that_exists_is_not_verified_yet(self) -> None:
        check = sandbox_check("contoso-sandbox", None, "led_1")
        assert (check.status, check.evidence) == ("unverified", ("led_1",))

    def test_a_sandbox_org_that_cannot_be_read_is_missing_with_the_code(self) -> None:
        check = sandbox_check("contoso-sandbox", "NOT_FOUND", "led_1")
        assert check.status == "missing"
        assert "NOT_FOUND" in check.detail

    def test_a_gei_user_left_out_is_missing(self) -> None:
        assert (gei_check(None).id, gei_check(None).status) == (GEI_CHECK, "missing")

    def test_a_named_gei_user_is_not_verified_yet(self) -> None:
        assert gei_check("migration-bot").status == "unverified"


class TestReport:
    def test_the_report_seals_its_operations_in_a_manifest(self) -> None:
        change = FieldChange(path="x", current=1, proposed=2)
        check, operation = planned(RUN, BASELINE_CHECK, desired_baseline(SPEC), update(change), "l")
        assert operation is not None
        report = foundation_report("contoso-poc", RUN, ORG, (check, gei_check(None)), (operation,))
        manifest = report.manifest()
        assert manifest is not None
        assert report.manifest_hash == manifest.manifest_hash()
        assert [i.id for i in report.open_items()] == [GEI_CHECK]

    def test_a_report_with_nothing_to_write_has_no_manifest(self) -> None:
        report = foundation_report("contoso-poc", RUN, ORG, (gei_check(None),), ())
        assert (report.manifest_hash, report.manifest()) == (None, None)

    def test_a_change_without_its_operation_is_refused(self) -> None:
        check = FoundationCheck(id=BASELINE_CHECK, status="change", detail="would change")
        with pytest.raises(ValidationError, match="operation"):
            foundation_report("contoso-poc", RUN, ORG, (check,), ())

    def test_a_tampered_manifest_hash_is_refused(self) -> None:
        change = FieldChange(path="x", current=1, proposed=2)
        check, operation = planned(RUN, BASELINE_CHECK, desired_baseline(SPEC), update(change), "l")
        assert operation is not None
        report = foundation_report("contoso-poc", RUN, ORG, (check,), (operation,))
        raw = report.model_dump(mode="json")
        raw["manifest_hash"] = "sha256:" + "f" * 64
        with pytest.raises(ValidationError, match="manifest_hash"):
            FoundationReport.model_validate(raw)


class TestResult:
    def test_a_report_with_nothing_to_approve_cannot_be_approved(self) -> None:
        report = foundation_report("contoso-poc", RUN, ORG, (gei_check(None),), ())
        with pytest.raises(ValidationError, match="nothing to approve"):
            FoundationApproval(report=report, approved_by="user:approver-1")

    def test_a_skipped_manifest_has_no_after_check(self) -> None:
        change = FieldChange(path="x", current=1, proposed=2)
        check, operation = planned(RUN, BASELINE_CHECK, desired_baseline(SPEC), update(change), "l")
        assert operation is not None
        report = foundation_report("contoso-poc", RUN, ORG, (check,), (operation,))
        with pytest.raises(ValidationError, match="after"):
            FoundationResult(
                report=report, decision="skip", decided_by="user:approver-1", after=report
            )
        FoundationResult(report=report, decision="skip", decided_by="user:approver-1")

    def test_no_decision_is_made_without_a_manifest(self) -> None:
        report = foundation_report("contoso-poc", RUN, ORG, (gei_check(None),), ())
        with pytest.raises(ValidationError, match="decision"):
            FoundationResult(report=report, decision="skip", decided_by="user:approver-1")
