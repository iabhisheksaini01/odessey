from collections.abc import Mapping
from typing import Literal

from pydantic import JsonValue
from urmp_contracts.base import ContractModel
from urmp_contracts.envelopes import (
    FieldChange,
    Precondition,
    PreconditionStatus,
    RequestPreview,
    ToolErrorCode,
    WouldAction,
    WouldResult,
    request_body_hash,
)

from urmp_gateway.errors import GatewayError

Method = Literal["POST", "PATCH", "PUT"]
TEAM, USER = "team", "user"
REF = "ref://"


# A GitHub id a write looks up when it sends (ADR-067). Its request body names the object
# instead, so the body is a function of the arguments alone: the dry run hashes it and the
# gateway checks it. A write resolves only the fields it knows hold one.
def ref(kind: str, name: str) -> str:
    return f"{REF}{kind}/{name}"


def resolved(value: JsonValue, ids: Mapping[str, JsonValue]) -> JsonValue:
    if not (isinstance(value, str) and value.startswith(REF)):
        return value
    found = ids.get(value)
    if found is None:
        raise GatewayError(ToolErrorCode.PRECONDITION_FAILED,
                           f"{value.removeprefix(REF)} does not exist yet")  # fmt: skip
    return found


# A GitHub write's dry run (ADR-015): create when nothing is there, nothing to do when every
# field the write sets already holds the asked value, otherwise an update of the fields that
# differ. The preview hashes the very body the write sends.
def plan_write(
    tool: str,
    method: Method,
    path: str,
    body: dict[str, JsonValue],
    desired: ContractModel,
    current: ContractModel | None,
) -> WouldResult:
    preview = RequestPreview(method=method, path=path, body_hash=request_body_hash(body))
    if current is None:
        return WouldResult(tool=tool, would=WouldAction.CREATE, request_preview=preview)
    now, wanted = current.model_dump(mode="json"), desired.model_dump(mode="json")
    diff = [
        FieldChange(path=name, current=now.get(name), proposed=wanted[name])
        for name in wanted
        if now.get(name) != wanted[name]
    ]
    if not diff:
        return WouldResult(tool=tool, would=WouldAction.NOOP, current=now)
    return WouldResult(
        tool=tool, would=WouldAction.UPDATE, request_preview=preview, current=now, diff=diff
    )


# A write the plan cannot send yet because what it needs is created earlier in the same plan.
def pending(check: str, detail: str) -> Precondition:
    return Precondition(check=check, status=PreconditionStatus.PENDING, detail=detail)


def plan_create(
    tool: str, method: Method, path: str, body: dict[str, JsonValue], waits: list[Precondition]
) -> WouldResult:
    preview = RequestPreview(method=method, path=path, body_hash=request_body_hash(body))
    return WouldResult(tool=tool, would=WouldAction.CREATE, request_preview=preview,
                       preconditions=waits)  # fmt: skip


# A delete's dry run: delete what exists, nothing when it is already gone.
def plan_delete(tool: str, path: str, current: dict[str, JsonValue] | None) -> WouldResult:
    if current is None:
        return WouldResult(tool=tool, would=WouldAction.NOOP, current={"exists": False})
    preview = RequestPreview(method="DELETE", path=path)
    return WouldResult(tool=tool, would=WouldAction.DELETE, request_preview=preview,
                       current=current)  # fmt: skip


# An additive update: the fields that differ, or nothing to do.
def plan_update(
    tool: str,
    method: Method,
    path: str,
    body: dict[str, JsonValue],
    current: dict[str, JsonValue],
    diff: list[FieldChange],
    waits: list[Precondition] | None = None,
) -> WouldResult:
    if not diff:
        return WouldResult(tool=tool, would=WouldAction.NOOP, current=current)
    preview = RequestPreview(method=method, path=path, body_hash=request_body_hash(body))
    return WouldResult(tool=tool, would=WouldAction.UPDATE, request_preview=preview,
                       current=current, diff=diff, preconditions=waits or [])  # fmt: skip
