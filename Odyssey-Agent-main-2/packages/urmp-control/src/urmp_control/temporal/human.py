from dataclasses import dataclass
from datetime import datetime

from urmp_contracts.errors import (
    ChoiceInvalidError,
    FourEyesError,
    NotPendingError,
    RoleMissingError,
)
from urmp_contracts.human import (
    FOUR_EYES,
    REQUEST_ROLES,
    Abort,
    Decision,
    HumanAnswer,
    RequestKind,
    RoleGrants,
)

# A run's human state (doc 10, 5.3; ADR-037): requests waiting for an answer, the answers, and
# pause and abort. Every kind of request takes one path; the role and four-eyes rules come from
# the kind. It is plain state with no Temporal import, so a workflow holds it and replays it.
APPROVE = "approve"
# A plan approver may send the plan back instead, with a reason (doc 10, 10.4; ADR-060).
SEND_BACK = "send_back"


@dataclass(frozen=True, slots=True)
class _Open:
    choices: tuple[str, ...]
    # Distinct approvals that close the request; a plan may need more than one.
    needed: int = 1
    # Findings each approval must acknowledge by id (ADR-061).
    acknowledge: tuple[str, ...] = ()
    # Principals who may not answer it: who chose a rule's test does not pass its result
    # (ADR-066).
    excluded: tuple[str, ...] = ()


class HumanGate:
    def __init__(self, started_by: str, roles: RoleGrants) -> None:
        self.started_by = started_by
        self.roles = roles
        self.paused = False
        self.aborted: Abort | None = None
        self._open: dict[tuple[RequestKind, str], _Open] = {}
        self._decisions: dict[str, Decision] = {}
        self._answers: dict[tuple[RequestKind, str], HumanAnswer] = {}
        self._approvals: dict[str, list[HumanAnswer]] = {}

    # choices is empty for an approval, which has the one choice APPROVE.
    def open(
        self,
        kind: RequestKind,
        key: str,
        choices: tuple[str, ...] = (),
        excluded: tuple[str, ...] = (),
    ) -> None:
        if (kind, key) in self._open or (kind, key) in self._answers:
            raise ValueError(f"{kind} {key} was already asked")
        self._open[(kind, key)] = _Open(choices or (APPROVE,), excluded=excluded)

    def open_plan(self, manifest_hash: str, needed: int, acknowledge: tuple[str, ...] = ()) -> None:
        if ("plan", manifest_hash) in self._open or ("plan", manifest_hash) in self._answers:
            raise ValueError(f"plan {manifest_hash} was already asked")
        self._open[("plan", manifest_hash)] = _Open((APPROVE, SEND_BACK), needed, acknowledge)
        self._approvals[manifest_hash] = []

    def ask(self, decision: Decision) -> None:
        self.open("decision", decision.id, decision.options)
        self._decisions[decision.id] = decision

    def check(
        self,
        kind: RequestKind,
        key: str,
        choice: str,
        by: str,
        reason: str | None = None,
        acknowledged: tuple[str, ...] = (),
    ) -> None:
        request = self._open.get((kind, key))
        if request is None:
            raise NotPendingError(f"{kind} {key} is not awaiting an answer")
        role = REQUEST_ROLES[kind]
        if not self.roles.holds(by, role):
            raise RoleMissingError(f"{by} does not hold the {role} role")
        if kind in FOUR_EYES and by == self.started_by:
            raise FourEyesError(f"{by} started the run and may not approve its {kind}")
        if by in request.excluded:
            raise FourEyesError(f"{by} answered an earlier step and may not answer {key}")
        if choice not in request.choices:
            raise ChoiceInvalidError(f"choice must be one of {', '.join(request.choices)}")
        if kind == "plan" and any(a.by == by for a in self._approvals.get(key, ())):
            raise ChoiceInvalidError(f"{by} has already approved this plan")
        if choice == SEND_BACK and reason is None:
            raise ChoiceInvalidError(f"{choice} needs a reason")
        missing = sorted(set(request.acknowledge) - set(acknowledged))
        if choice == APPROVE and missing:
            raise ChoiceInvalidError(
                f"approving needs the high findings acknowledged: {', '.join(missing)}"
            )
        asked = self._decisions.get(key) if kind == "decision" else None
        if asked is not None and choice in asked.needs_reason and reason is None:
            raise ChoiceInvalidError(f"{choice} needs a reason")

    def answer(
        self,
        kind: RequestKind,
        key: str,
        choice: str,
        by: str,
        at: datetime,
        reason: str | None = None,
        acknowledged: tuple[str, ...] = (),
    ) -> HumanAnswer:
        self.check(kind, key, choice, by, reason, acknowledged)
        answer = HumanAnswer(kind=kind, key=key, choice=choice, by=by, at=at, reason=reason,
                             acknowledged=tuple(sorted(acknowledged)))  # fmt: skip
        request = self._open[(kind, key)]
        if kind == "plan":
            self._approvals.setdefault(key, []).append(answer)
            approved = sum(1 for a in self._approvals[key] if a.choice == APPROVE)
            if choice == APPROVE and approved < request.needed:
                return answer
        del self._open[(kind, key)]
        self._answers[(kind, key)] = answer
        return answer

    # Every answer a plan request received, in order: approvals, and a send-back if one came.
    def approvals(self, manifest_hash: str) -> tuple[HumanAnswer, ...]:
        return tuple(self._approvals.get(manifest_hash, ()))

    # The open plan request: its hash, the approvals it needs and who has approved so far.
    def pending_plan(self) -> tuple[str, int, tuple[str, ...], tuple[str, ...]] | None:
        for (kind, key), request in self._open.items():
            if kind == "plan":
                approved = tuple(a.by for a in self._approvals.get(key, ()))
                return key, request.needed, approved, request.acknowledge
        return None

    def answered(self, kind: RequestKind, key: str) -> HumanAnswer | None:
        return self._answers.get((kind, key))

    def answers(self) -> tuple[HumanAnswer, ...]:
        return tuple(self._answers.values())

    def pending_decisions(self) -> tuple[Decision, ...]:
        return tuple(d for d in self._decisions.values() if ("decision", d.id) in self._open)

    # Signals cannot be refused back to the sender, so one from a principal without the operator
    # role is ignored; the workflow logs it.
    def pause(self, by: str) -> bool:
        if not self.roles.holds(by, "operator"):
            return False
        self.paused = True
        return True

    def resume(self, by: str) -> bool:
        if not self.roles.holds(by, "operator"):
            return False
        self.paused = False
        return True

    def abort(self, signal: Abort) -> bool:
        if self.aborted is not None or not self.roles.holds(signal.by, "operator"):
            return False
        self.aborted = signal
        return True
