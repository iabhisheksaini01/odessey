from collections.abc import Iterable, Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import Annotated, ClassVar, Literal, Self

from pydantic import AwareDatetime, BaseModel, Field, JsonValue, model_validator

from urmp_contracts.base import ContractModel
from urmp_contracts.digest import canonical_json, sha256_digest
from urmp_contracts.ids import (
    AgentName,
    LedgerId,
    NonEmpty,
    OperationId,
    PrincipalId,
    PromptVersion,
    RunId,
    S3Bucket,
    Sha256Digest,
    SkillRef,
    Slug,
    ToolName,
)

# Re-exported: the codes and their retry flags were defined here before the policy table.
from urmp_contracts.tool_errors import RETRYABLE_TOOL_ERRORS as RETRYABLE_TOOL_ERRORS
from urmp_contracts.tool_errors import ToolErrorCode as ToolErrorCode

ModelAlias = Literal["reasoning", "fast", "embed"]
ChatAlias = Literal["reasoning", "fast"]


class Role(StrEnum):
    READ = "read"
    EXECUTE = "execute"
    BULK = "bulk"
    ADMIN = "admin"


WRITE_ROLES = frozenset({Role.EXECUTE, Role.BULK})

# Which roles each principal kind may hold (doc 10, 2.3). Agents, the target supervisor and the
# verifier (service:) only read; only workers and the rule sandbox write; break-glass is human.
PRINCIPAL_ROLES: Mapping[str, frozenset[Role]] = MappingProxyType(
    {
        "agent": frozenset({Role.READ}),
        "service": frozenset({Role.READ}),
        "worker": WRITE_ROLES,
        "sandbox": frozenset({Role.EXECUTE}),
        "human": frozenset({Role.ADMIN}),
    }
)

# Caller tokens: minted by the control plane, verified by the gateway (doc 10, 2.3; ADR-011).
# These are public token parameters, not secrets; bandit flags them for the word "token".
CALLER_TOKEN_ISSUER = "urmp-control"  # noqa: S105
CALLER_TOKEN_AUDIENCE = "urmp-gateway"  # noqa: S105
CALLER_TOKEN_ALGORITHM = "ES256"  # noqa: S105
CALLER_TOKEN_MAX_SECONDS = 3600


# The control plane puts this in an agent's token; the gateway recomputes it from the loaded
# skill pack, so a token minted against another version of the skill is refused.
def tool_allowlist_hash(tools: Iterable[str]) -> str:
    return sha256_digest(canonical_json(sorted(set(tools))))


# All authority rules for a caller live here, in one place; the gateway relies on them
# (ADR-001). Doc 10, sections 2.1 and 2.3.
class CallerContext(ContractModel):
    schema_version: ClassVar[str] = "1.1.0"
    run_id: RunId
    tenant: Slug
    principal: PrincipalId
    role: Role
    skill: SkillRef | None = None
    tool_allowlist_hash: Sha256Digest | None = None
    manifest_hash: Sha256Digest | None = None
    operation_id: OperationId | None = None
    reason: NonEmpty | None = None
    dry_run: bool = False
    # A human chose to run a failed operation again (ADR-070): the gateway sends it again rather
    # than return the stored failure, and requeues a failed bulk job.
    rerun_failed: bool = False

    @property
    def principal_kind(self) -> str:
        return self.principal.split(":", 1)[0]

    @model_validator(mode="after")
    def _authority_is_consistent(self) -> Self:
        kind = self.principal_kind
        allowed = PRINCIPAL_ROLES[kind]
        if self.role not in allowed:
            names = " or ".join(sorted(role.value for role in allowed))
            raise ValueError(f"{kind} callers may only use role {names}")
        if kind == "agent" and (self.skill is None or self.tool_allowlist_hash is None):
            raise ValueError("agent callers need skill and tool_allowlist_hash")
        if self.role is Role.ADMIN and self.reason is None:
            raise ValueError("role admin needs a reason")
        lacks_approval = self.manifest_hash is None or self.operation_id is None
        if self.role in WRITE_ROLES and not self.dry_run and lacks_approval:
            raise ValueError("execute and bulk callers need manifest_hash and operation_id")
        if self.role is Role.READ and (self.manifest_hash or self.operation_id):
            raise ValueError("read callers cannot carry manifest_hash or operation_id")
        if self.rerun_failed and (self.role not in WRITE_ROLES or self.dry_run):
            raise ValueError("only an execute or bulk call may rerun a failed operation")
        return self


class ToolCall(ContractModel):
    schema_version: ClassVar[str] = "1.1.0"
    tool: ToolName
    args: dict[str, JsonValue]
    caller: CallerContext


# retryable is a stored field so it survives a JSON round trip, but the taxonomy above is the
# only source: it is filled in when absent and rejected when it disagrees.
class ToolError(ContractModel):
    schema_version: ClassVar[str] = "1.2.0"
    code: ToolErrorCode
    message: NonEmpty
    retryable: bool = False
    retry_after_seconds: Annotated[int, Field(gt=0)] | None = None

    @model_validator(mode="before")
    @classmethod
    def _fill_retryable(cls, data: object) -> object:
        if not isinstance(data, dict) or "retryable" in data:
            return data
        code = data.get("code")
        if isinstance(code, str) and code in ToolErrorCode:
            return {**data, "retryable": RETRYABLE_TOOL_ERRORS[ToolErrorCode(code)]}
        return data

    @model_validator(mode="after")
    def _retry_fields_match_code(self) -> Self:
        expected = RETRYABLE_TOOL_ERRORS[self.code]
        if self.retryable is not expected:
            raise ValueError(f"retryable must be {expected} for {self.code}")
        if self.code is ToolErrorCode.RATE_LIMITED and self.retry_after_seconds is None:
            raise ValueError("RATE_LIMITED needs retry_after_seconds")
        if self.retry_after_seconds is not None and not self.retryable:
            raise ValueError("retry_after_seconds is allowed only on retryable errors")
        return self


_KEY_SEGMENT = r"[A-Za-z0-9_=@+-][A-Za-z0-9_.=@+-]*"
ArtifactKey = Annotated[str, Field(pattern=rf"^{_KEY_SEGMENT}(?:/{_KEY_SEGMENT})*$")]


class ArtifactRef(ContractModel):
    schema_version: ClassVar[str] = "1.0.0"
    bucket: S3Bucket
    key: ArtifactKey
    sha256: Sha256Digest
    size_bytes: Annotated[int, Field(ge=0)]
    media_type: NonEmpty
    records: Annotated[int, Field(ge=0)] | None = None


# A result too large to return inline (doc 10, 2.8): the caller gets the artifact, the count,
# what each JSONL line is, and the first few items.
RESULT_SAMPLE = 5


class ArtifactHandle(ContractModel):
    schema_version: ClassVar[str] = "1.0.0"
    artifact: ArtifactRef
    count: Annotated[int, Field(ge=0)]
    item_schema: NonEmpty
    sample: Annotated[tuple[dict[str, JsonValue], ...], Field(max_length=RESULT_SAMPLE)] = ()

    @model_validator(mode="after")
    def _sample_and_artifact_match_count(self) -> Self:
        if self.artifact.records != self.count:
            raise ValueError("artifact.records must equal count")
        if len(self.sample) > self.count:
            raise ValueError("sample cannot be larger than count")
        return self


# A tool output that is a list. The gateway may move its items to an artifact, so a list output
# carries nothing but its items (ADR-018).
class ItemList[T: BaseModel](ContractModel):
    items: tuple[T, ...]


# Free text from the source (commit messages, PR and work item text, wiki pages, YAML comments)
# can carry prompt injection. Tools return it only in this wrapper, and None means the gateway
# withheld it from this caller (doc 10, 2.8 and 4.5). The origin is later quoted inside a
# delimiter, so it cannot hold quotes, angle brackets, ampersands or control characters.
UntrustedOrigin = Annotated[str, Field(pattern=r"^[^\x00-\x1f\x7f\"'`<>&]{1,200}$")]


class UntrustedText(ContractModel):
    schema_version: ClassVar[str] = "1.0.0"
    untrusted_text: str | None
    origin: UntrustedOrigin


class RateInfo(ContractModel):
    endpoint_class: ToolName
    remaining: Annotated[int, Field(ge=0)]
    limit: Annotated[int, Field(gt=0)] | None = None
    reset_at: AwareDatetime | None = None


class ToolResult[T: BaseModel](ContractModel):
    status: Literal["ok", "error"]
    data: T | None = None
    artifact: ArtifactHandle | None = None
    error: ToolError | None = None
    rate: RateInfo | None = None
    ledger_id: LedgerId
    # A write that made a new object (ADR-078): what a rollback may undo.
    created: bool = False

    @model_validator(mode="after")
    def _status_matches_payload(self) -> Self:
        if self.status == "ok":
            if self.error is not None:
                raise ValueError("ok results cannot carry an error")
            if (self.data is None) == (self.artifact is None):
                raise ValueError("ok results carry exactly one of data or artifact")
        if self.status == "error":
            if self.error is None:
                raise ValueError("error results need an error")
            if self.data is not None or self.artifact is not None:
                raise ValueError("error results cannot carry data or an artifact")
        return self


class LedgerEvidence(ContractModel):
    kind: Literal["ledger"]
    ledger_id: LedgerId


class SkillEvidence(ContractModel):
    kind: Literal["skill"]
    skill: SkillRef
    section: NonEmpty


EvidenceRef = Annotated[LedgerEvidence | SkillEvidence, Field(discriminator="kind")]


class AgentOutput[T: BaseModel](ContractModel):
    agent: AgentName
    prompt_version: PromptVersion
    model_alias: ModelAlias
    result: T
    evidence: list[EvidenceRef]
    confidence: Annotated[float, Field(ge=0, le=1)]
    status: Literal["proposed", "unverified", "needs_human_decision"]

    @model_validator(mode="after")
    def _proposal_has_evidence(self) -> Self:
        if self.status == "proposed" and not self.evidence:
            raise ValueError("proposed outputs need evidence")
        return self


# Dry-run of an execute tool (doc 10, 2.7; ADR-015): the exact request it would send and the
# target state it read, without writing.
class WouldAction(StrEnum):
    CREATE = "create"
    UPDATE = "update"
    DELETE = "delete"
    NOOP = "noop"
    CONFLICT = "conflict"
    BLOCKED_PRECONDITION = "blocked_precondition"


SENDING_ACTIONS = frozenset({WouldAction.CREATE, WouldAction.UPDATE, WouldAction.DELETE})
NEEDS_CURRENT = frozenset({WouldAction.UPDATE, WouldAction.NOOP, WouldAction.CONFLICT})


class PreconditionStatus(StrEnum):
    MET = "met"
    PENDING = "pending"
    FAILED = "failed"


class RequestPreview(ContractModel):
    method: Literal["POST", "PUT", "PATCH", "DELETE"]
    path: Annotated[str, Field(pattern=r"^/\S*$")]
    body_hash: Sha256Digest | None = None

    @model_validator(mode="after")
    def _body_matches_method(self) -> Self:
        if self.method == "DELETE" and self.body_hash is not None:
            raise ValueError("DELETE cannot have body_hash")
        if self.method != "DELETE" and self.body_hash is None:
            raise ValueError(f"{self.method} needs body_hash")
        return self


class Precondition(ContractModel):
    check: NonEmpty
    status: PreconditionStatus
    detail: NonEmpty | None = None


class FieldChange(ContractModel):
    path: NonEmpty
    current: JsonValue
    proposed: JsonValue


class WouldResult(ContractModel):
    schema_version: ClassVar[str] = "1.1.0"
    tool: ToolName
    dry_run: Literal[True] = True
    would: WouldAction
    request_preview: RequestPreview | None = None
    current: dict[str, JsonValue] | None = None
    diff: list[FieldChange] | None = None
    preconditions: list[Precondition] = Field(default_factory=list)

    @model_validator(mode="after")
    def _action_is_consistent(self) -> Self:
        action = self.would
        if action in SENDING_ACTIONS and self.request_preview is None:
            raise ValueError(f"{action} needs request_preview")
        if action in {WouldAction.NOOP, WouldAction.CONFLICT} and self.request_preview:
            raise ValueError(f"{action} cannot have request_preview")
        if action is WouldAction.CREATE and self.current is not None:
            raise ValueError("create cannot have current")
        if action in NEEDS_CURRENT and self.current is None:
            raise ValueError(f"{action} needs current")
        if action is WouldAction.UPDATE and not self.diff:
            raise ValueError("update needs a diff")
        if action is WouldAction.NOOP and self.diff:
            raise ValueError("noop cannot have a diff")
        failed = any(p.status is PreconditionStatus.FAILED for p in self.preconditions)
        if failed and action is not WouldAction.BLOCKED_PRECONDITION:
            raise ValueError("a failed precondition means would is blocked_precondition")
        if action is WouldAction.BLOCKED_PRECONDITION and not failed:
            raise ValueError("blocked_precondition needs a failed precondition")
        return self


def request_body_hash(body: JsonValue) -> str:
    return sha256_digest(canonical_json(body))
