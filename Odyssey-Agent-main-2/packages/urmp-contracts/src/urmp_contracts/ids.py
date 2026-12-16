import re
import unicodedata
from dataclasses import dataclass
from typing import Annotated
from urllib.parse import quote, unquote

from pydantic import Field

from urmp_contracts.digest import canonical_json, sha256_hex
from urmp_contracts.errors import InvalidIdError

SLUG = r"[a-z0-9]+(?:-[a-z0-9]+)*"
# One percent-encoded part: RFC 3986 unreserved characters, or %XX with upper-case hex.
ESCAPED = r"(?:[A-Za-z0-9._~-]|%[0-9A-F]{2})+"
ENTITY_NAME = r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*"
RUN_ID = r"run_[0-9a-z]+"
ACTION = r"[a-z][a-z_]*"
# 16 hex characters (64 bits), not the 8 of doc 10: with 8, a run of 10,000 operations already has
# a 1% chance that two operations share an idempotency key (ADR-009).
OPERATION_HASH_LENGTH = 16

NonEmpty = Annotated[str, Field(min_length=1)]
Slug = Annotated[str, Field(pattern=rf"^{SLUG}$")]
Sha256Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
S3Bucket = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")]

ENTITY_ID_PATTERN = re.compile(
    rf"^ent:(?P<tenant>{SLUG}):(?P<provider>{SLUG}):(?P<scope>{ESCAPED}(?:/{ESCAPED})*)"
    rf":(?P<entity>{ENTITY_NAME}):(?P<source_id>{ESCAPED})$"
)
# JSON Schema patterns are ECMA-262, which has no (?P<name>...) groups.
EntityId = Annotated[str, Field(pattern=re.sub(r"\(\?P<\w+>", "(", ENTITY_ID_PATTERN.pattern))]
RunId = Annotated[str, Field(pattern=rf"^{RUN_ID}$")]
OperationId = Annotated[str, Field(pattern=rf"^op:{RUN_ID}:[0-9a-f]{{{OPERATION_HASH_LENGTH}}}$")]
LedgerId = NonEmpty

PrincipalId = Annotated[
    str, Field(pattern=r"^(agent|worker|sandbox|service|human):[a-z0-9][a-z0-9_.-]*$")
]
SkillRef = Annotated[
    str, Field(pattern=r"^[a-z0-9-]+/[a-z0-9_-]+(?:\.[a-z0-9_-]+)*@\d+\.\d+\.\d+$")
]
ToolName = Annotated[str, Field(pattern=r"^[a-z0-9_]+(?:\.[a-z0-9_]+)+$")]
AgentName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")]
PromptVersion = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*@\d+(?:\.\d+){0,2}$")]


@dataclass(frozen=True, slots=True)
class EntityIdParts:
    tenant: str
    provider: str
    scope: str
    entity: str
    source_id: str


# Errors name the part and the rule, never the value: ids carry names and descriptors.
def _require(name: str, value: str, pattern: str) -> None:
    if not re.fullmatch(pattern, value):
        raise InvalidIdError(f"{name} does not match {pattern}")


def _escape(name: str, value: str) -> str:
    if not value:
        raise InvalidIdError(f"{name} is empty")
    return quote(unicodedata.normalize("NFC", value), safe="")


def _unescape(value: str) -> str:
    try:
        return unquote(value, errors="strict")
    except UnicodeDecodeError:
        raise InvalidIdError("not a well-formed entity id: escape is not utf-8") from None


def make_entity_id(*, tenant: str, provider: str, scope: str, entity: str, source_id: str) -> str:
    _require("tenant", tenant, SLUG)
    _require("provider", provider, SLUG)
    _require("entity", entity, ENTITY_NAME)
    if not scope:
        raise InvalidIdError("scope is empty")
    segments = "/".join(_escape("scope segment", s) for s in scope.split("/"))
    return f"ent:{tenant}:{provider}:{segments}:{entity}:{_escape('source_id', source_id)}"


def parse_entity_id(value: str) -> EntityIdParts:
    match = ENTITY_ID_PATTERN.fullmatch(value)
    if match is None:
        raise InvalidIdError("not a well-formed entity id")
    return EntityIdParts(
        tenant=match["tenant"],
        provider=match["provider"],
        scope="/".join(_unescape(s) for s in match["scope"].split("/")),
        entity=match["entity"],
        source_id=_unescape(match["source_id"]),
    )


def make_operation_id(*, run_id: str, target_entity: str, action: str) -> str:
    _require("run_id", run_id, RUN_ID)
    _require("action", action, ACTION)
    if not target_entity:
        raise InvalidIdError("target_entity is empty")
    target = unicodedata.normalize("NFC", target_entity)
    digest = sha256_hex(canonical_json([run_id, target, action]))
    return f"op:{run_id}:{digest[:OPERATION_HASH_LENGTH]}"
