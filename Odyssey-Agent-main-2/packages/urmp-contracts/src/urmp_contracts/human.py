from collections.abc import Mapping
from types import MappingProxyType
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, Field, model_validator

from urmp_contracts.base import ContractModel
from urmp_contracts.ids import NonEmpty, RunId, Sha256Digest, Slug

# What humans send to a run and read from it (doc 10, 5.3; roles from 15.3; ADR-037).

# kind:name, such as user:<id>. Phase 15 fills it from the signed-in identity.
Principal = Annotated[str, Field(pattern=r"^[a-z][a-z-]*:[A-Za-z0-9._@+-]+$", max_length=256)]
Role = Literal["operator", "approver", "rule_approver"]
RequestKind = Literal["plan", "decision", "rule", "checklist"]
DecisionId = Annotated[str, Field(pattern=r"^dec:[A-Za-z0-9._:-]+$", max_length=256)]
RunStatus = Literal["discovering", "awaiting_decisions", "validating", "completed", "aborted"]
MAX_QUESTION = 2000
MAX_REASON = 500

# Who answers each kind of request (15.3): approvers approve plans and answer decisions,
# rule approvers approve rules, operators answer checklist items.
REQUEST_ROLES: Mapping[RequestKind, Role] = MappingProxyType(
    {"plan": "approver", "decision": "approver", "rule": "rule_approver", "checklist": "operator"}
)
# Four-eyes (5.3): the principal who started the run may not approve its plan.
FOUR_EYES: frozenset[RequestKind] = frozenset({"plan"})


def _unique(values: tuple[str, ...]) -> list[str]:
    return sorted({v for v in values if values.count(v) > 1})


class RoleGrants(ContractModel):
    operator: tuple[Principal, ...] = ()
    approver: tuple[Principal, ...] = ()
    rule_approver: tuple[Principal, ...] = ()

    @model_validator(mode="after")
    def _listed_once(self) -> Self:
        for role in ("operator", "approver", "rule_approver"):
            repeated = _unique(getattr(self, role))
            if repeated:
                raise ValueError(f"{role} lists {', '.join(repeated)} more than once")
        return self

    def holds(self, principal: str, role: Role) -> bool:
        granted: tuple[str, ...] = getattr(self, role)
        return principal in granted


# Doc 10, Storage 5. The safe default is shown first but must still be chosen.
class Decision(ContractModel):
    id: DecisionId
    run_id: RunId
    question: Annotated[str, Field(min_length=1, max_length=MAX_QUESTION)]
    options: Annotated[tuple[NonEmpty, ...], Field(min_length=2)]
    default: NonEmpty | None = None
    evidence: tuple[NonEmpty, ...] = ()
    affects_operations: tuple[NonEmpty, ...] = ()
    # Options that destroy what exists: the human states why (doc 10, 9.2; ADR-056).
    needs_reason: tuple[NonEmpty, ...] = ()

    @model_validator(mode="after")
    def _options_fit(self) -> Self:
        if _unique(self.options):
            raise ValueError("options must be distinct")
        if self.default is not None and self.default not in self.options:
            raise ValueError("default must be one of the options")
        if not set(self.needs_reason) <= set(self.options):
            raise ValueError("needs_reason must name options")
        if self.default is not None and self.default in self.needs_reason:
            raise ValueError("the default must not need a reason")
        return self


# The acknowledgement of an accepted update, and the record of the answer.
class HumanAnswer(ContractModel):
    kind: RequestKind
    key: NonEmpty
    choice: NonEmpty
    by: Principal
    at: AwareDatetime
    reason: Annotated[str, Field(min_length=1, max_length=MAX_REASON)] | None = None
    # For a plan approval: the review's high findings the approver acknowledged (ADR-061).
    acknowledged: tuple[NonEmpty, ...] = ()


# An approver approves the plan's hash or sends it back with a reason (doc 10, 10.4; ADR-060),
# acknowledging the review's high findings by id (ADR-061).
class ApprovePlan(ContractModel):
    manifest_hash: Sha256Digest
    approver: Principal
    choice: Literal["approve", "send_back"] = "approve"
    reason: Annotated[str, Field(min_length=1, max_length=MAX_REASON)] | None = None
    acknowledged: tuple[NonEmpty, ...] = ()

    @model_validator(mode="after")
    def _send_back_says_why(self) -> Self:
        if self.choice == "send_back" and self.reason is None:
            raise ValueError("sending a plan back needs a reason")
        return self


class AnswerDecision(ContractModel):
    decision_id: DecisionId
    choice: NonEmpty
    by: Principal
    reason: Annotated[str, Field(min_length=1, max_length=MAX_REASON)] | None = None


class ApproveRule(ContractModel):
    rule_id: NonEmpty
    version: NonEmpty
    by: Principal


class AnswerChecklist(ContractModel):
    item_id: NonEmpty
    answer: NonEmpty
    by: Principal


class Pause(ContractModel):
    by: Principal


class Resume(ContractModel):
    by: Principal


class Abort(ContractModel):
    reason: Annotated[str, Field(min_length=1, max_length=MAX_REASON)]
    by: Principal


class Progress(ContractModel):
    status: RunStatus
    paused: bool
    domains: Annotated[int, Field(ge=0)]
    domains_done: Annotated[int, Field(ge=0)]
    sets: Annotated[int, Field(ge=0)]
    records: Annotated[int, Field(ge=0)]
    failures: Annotated[int, Field(ge=0)]
    pending_decisions: Annotated[int, Field(ge=0)]
    abort_reason: NonEmpty | None = None

    @model_validator(mode="after")
    def _reason_when_aborted(self) -> Self:
        if (self.status == "aborted") != (self.abort_reason is not None):
            raise ValueError("abort_reason is set exactly when the run is aborted")
        return self


# One reminder for the items of one kind still open when a durable timer fires.
class Reminder(ContractModel):
    tenant: Slug
    run_id: RunId
    kind: RequestKind
    keys: Annotated[tuple[NonEmpty, ...], Field(min_length=1)]
    number: Annotated[int, Field(gt=0)]

    @model_validator(mode="after")
    def _keys_are_distinct(self) -> Self:
        if _unique(self.keys):
            raise ValueError("keys must be distinct")
        return self
