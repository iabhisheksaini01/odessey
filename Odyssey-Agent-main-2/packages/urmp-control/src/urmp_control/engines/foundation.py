from collections.abc import Sequence

from pydantic import TypeAdapter, ValidationError
from urmp_contracts.base import ContractModel
from urmp_contracts.envelopes import FieldChange, WouldAction, WouldResult
from urmp_contracts.foundation import (
    FoundationCheck,
    FoundationOperation,
    FoundationReport,
    FoundationSpec,
)
from urmp_contracts.ids import make_operation_id
from urmp_contracts.settings import (
    MAX_ALLOWED_VALUES,
    SELECT_TYPES,
    PropertyValue,
    TargetProperty,
)
from urmp_contracts.tools.github import CustomProperty, OrgBaseline

# The target foundation as pure functions (doc 10, 6.3; ADR-043): the wanted state from the
# profile and the run's scopes, one check per dry run, and the report that seals the writes in a
# manifest. The activity does the reads and dry runs through the gateway.
UPDATE_BASELINE = "github.orgs.update_baseline"
PUT_PROPERTY = "github.custom_properties.put"
BASELINE_CHECK = "baseline"
SANDBOX_CHECK = "sandbox_org"
GEI_CHECK = "gei_user"
MAX_DETAIL = 500
_VALUE = TypeAdapter(PropertyValue)


def property_check_id(name: str) -> str:
    return f"property:{name}"


def _detail(text: str) -> str:
    return text if len(text) <= MAX_DETAIL else text[: MAX_DETAIL - 3] + "..."


def desired_baseline(spec: FoundationSpec) -> OrgBaseline:
    return OrgBaseline(
        org=spec.org,
        default_repository_permission=spec.baseline.default_repository_permission,
        members_can_create_repositories=spec.baseline.members_can_create_repositories,
    )


def _offerable(value: str) -> bool:
    try:
        _VALUE.validate_python(value)
    except ValidationError:
        return False
    return True


# A select keeps every value it already offers, in its order, and adds the projects in scope it
# lacks, sorted: removing a value could clear it on repositories, and a superset is equivalent.
def _values(
    prop: TargetProperty, projects: Sequence[str], current: CustomProperty | None
) -> tuple[tuple[str, ...], tuple[FoundationCheck, ...]]:
    kept = list(current.allowed_values or ()) if current else []
    new = sorted(set(projects) - set(kept))
    refused = [name for name in new if not _offerable(name)]
    problems: tuple[FoundationCheck, ...] = ()
    if refused:
        names = ", ".join(refused)
        text = (
            f"{len(refused)} project names cannot be values of {prop.name} (GitHub allows "
            f'printable ASCII without ", up to 75 characters): {names}'
        )
        problems = (
            FoundationCheck(
                id=f"{property_check_id(prop.name)}:values", status="missing", detail=_detail(text)
            ),
        )
    return tuple(kept + [name for name in new if name not in refused]), problems


def desired_property(
    org: str, prop: TargetProperty, projects: Sequence[str], current: CustomProperty | None
) -> tuple[CustomProperty | None, tuple[FoundationCheck, ...]]:
    check_id = property_check_id(prop.name)
    if current is not None and current.value_type != prop.value_type:
        text = f"{prop.name} exists as {current.value_type}, not {prop.value_type}"
        return None, (FoundationCheck(id=check_id, status="conflict", detail=text),)
    values: tuple[str, ...] | None = None
    problems: tuple[FoundationCheck, ...] = ()
    if prop.value_type in SELECT_TYPES:
        values, problems = _values(prop, projects, current)
        if not values:
            text = f"{prop.name} has no project in scope to offer as a value"
            return None, (*problems, FoundationCheck(id=check_id, status="missing", detail=text))
        if len(values) > MAX_ALLOWED_VALUES:
            text = (
                f"{prop.name} would offer {len(values)} values; GitHub allows {MAX_ALLOWED_VALUES}"
            )
            return None, (*problems, FoundationCheck(id=check_id, status="conflict", detail=text))
    desired = CustomProperty(
        org=org,
        property_name=prop.name,
        value_type=prop.value_type,
        required=False,
        default_value=None,
        description=prop.description,
        allowed_values=values,
        values_editable_by="org_actors",
    )
    return desired, problems


def _changes(diff: Sequence[FieldChange]) -> str:
    return "would change " + "; ".join(f"{c.path}: {c.current} -> {c.proposed}" for c in diff)


# The check one dry run gives, and the write it plans when it would send anything.
def planned(
    run_id: str, check_id: str, args: ContractModel, would: WouldResult, ledger_id: str
) -> tuple[FoundationCheck, FoundationOperation | None]:
    evidence = (ledger_id,)
    action = would.would
    if action is WouldAction.NOOP:
        return FoundationCheck(
            id=check_id, status="ok", detail="as wanted", evidence=evidence
        ), None
    if action not in (WouldAction.CREATE, WouldAction.UPDATE):
        text = f"the dry run says {action.value}"
        check = FoundationCheck(id=check_id, status="conflict", detail=text, evidence=evidence)
        return check, None
    diff = tuple(would.diff or ())
    text = "would be created" if action is WouldAction.CREATE else _changes(diff)
    check = FoundationCheck(id=check_id, status="change", detail=_detail(text), evidence=evidence)
    operation = FoundationOperation(
        operation_id=make_operation_id(
            run_id=run_id,
            target_entity=f"foundation:{check_id}",
            action=would.tool.rsplit(".", 1)[1],
        ),
        check=check_id,
        tool=would.tool,
        args=args.model_dump(mode="json"),
        would="create" if action is WouldAction.CREATE else "update",
        diff=diff,
    )
    return check, operation


# The sandbox org is created by hand (doc 10, 6.3). The gateway's App token belongs to the
# target org, so a read shows only that the sandbox org exists, not that the App is installed on
# it; Phase 11 finds that out when it first writes there. code is the read's error code.
def sandbox_check(org: str | None, code: str | None, ledger_id: str | None) -> FoundationCheck:
    if org is None:
        text = "no sandbox org in the profile; org rules are validated in one before Phase 11"
        return FoundationCheck(id=SANDBOX_CHECK, status="missing", detail=text)
    evidence = (ledger_id,) if ledger_id else ()
    if code is None:
        text = f"{org} exists; whether the App is installed on it is not checked yet"
        return FoundationCheck(
            id=SANDBOX_CHECK, status="unverified", detail=text, evidence=evidence
        )
    text = f"{org} cannot be read ({code}): create it and install the App on it"
    return FoundationCheck(id=SANDBOX_CHECK, status="missing", detail=text, evidence=evidence)


# The migrator role is granted to a user that exists; the grant tool comes with that user
# (ADR-043), so a named user is reported, not checked.
def gei_check(login: str | None) -> FoundationCheck:
    if login is None:
        text = (
            "no GEI user in the profile; repository migrations need a user with the migrator role"
        )
        return FoundationCheck(id=GEI_CHECK, status="missing", detail=text)
    text = f"the migrator role of {login} is not checked yet"
    return FoundationCheck(id=GEI_CHECK, status="unverified", detail=text)


def foundation_report(
    tenant: str,
    run_id: str,
    org: str,
    checks: Sequence[FoundationCheck],
    operations: Sequence[FoundationOperation],
) -> FoundationReport:
    draft = FoundationReport.model_construct(
        tenant=tenant, run_id=run_id, org=org, checks=tuple(checks), operations=tuple(operations)
    )
    manifest = draft.manifest()
    return FoundationReport(
        tenant=tenant,
        run_id=run_id,
        org=org,
        checks=tuple(checks),
        operations=tuple(operations),
        manifest_hash=manifest.manifest_hash() if manifest else None,
    )
