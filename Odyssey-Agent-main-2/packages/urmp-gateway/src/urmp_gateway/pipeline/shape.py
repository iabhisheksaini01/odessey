import gzip
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol

from pydantic import JsonValue, ValidationError
from urmp_contracts.base import ContractModel
from urmp_contracts.bulk import JSONL_MEDIA_TYPE
from urmp_contracts.digest import canonical_json, sha256_hex
from urmp_contracts.envelopes import (
    RESULT_SAMPLE,
    ArtifactHandle,
    ArtifactRef,
    CallerContext,
    ItemList,
    ToolErrorCode,
    UntrustedText,
)

from urmp_gateway.errors import GatewayError
from urmp_gateway.pipeline.redact import redact_json

# Doc 10, 2.8: a result over either limit goes to the artifact bucket instead of the response.
MAX_INLINE_ITEMS = 200
MAX_INLINE_BYTES = 64 * 1024
ARTIFACT_MEDIA_TYPE = JSONL_MEDIA_TYPE
_UNTRUSTED_KEYS = frozenset(UntrustedText.model_fields)

Part = Literal["output", "dry_run"]


class ArtifactStore(Protocol):
    @property
    def bucket(self) -> str: ...

    # Keys are content-addressed, so writing the same key twice writes the same bytes.
    async def put(self, key: str, body: bytes, media_type: str) -> None: ...


class InMemoryArtifactStore:
    def __init__(self, bucket: str) -> None:
        self._bucket = bucket
        self.objects: dict[str, bytes] = {}

    @property
    def bucket(self) -> str:
        return self._bucket

    async def put(self, key: str, body: bytes, media_type: str) -> None:
        self.objects[key] = body


# Withholds source free text unless the caller may have it, and masks secrets everywhere.
def _clean(value: JsonValue, keep_untrusted: bool) -> JsonValue:
    if isinstance(value, dict):
        if not keep_untrusted and value.keys() == _UNTRUSTED_KEYS:
            return {"untrusted_text": None, "origin": redact_json(value["origin"])}
        return {key: _clean(item, keep_untrusted) for key, item in value.items()}
    if isinstance(value, list):
        return [_clean(item, keep_untrusted) for item in value]
    return redact_json(value)


def _sample(items: Sequence[JsonValue]) -> tuple[dict[str, JsonValue], ...]:
    sample: list[dict[str, JsonValue]] = []
    size = 0
    for item in items[:RESULT_SAMPLE]:
        size += len(canonical_json(item))
        if not isinstance(item, dict) or size > MAX_INLINE_BYTES:
            break
        sample.append(item)
    return tuple(sample)


# shape_response (doc 10, 2.8; ADR-018). Runs on everything a tool call returns: redaction and
# untrusted-text withholding first, then the size limits.
@dataclass(frozen=True, slots=True)
class ResponseShaper:
    artifacts: ArtifactStore
    # Agent skills that need source free text, such as pipeline translation reading YAML.
    untrusted_skills: frozenset[str] = field(default_factory=frozenset)

    def receives_untrusted(self, caller: CallerContext) -> bool:
        return caller.principal_kind != "agent" or caller.skill in self.untrusted_skills

    def _cleaned(
        self, caller: CallerContext, tool: str, output: ContractModel
    ) -> tuple[ContractModel, JsonValue]:
        dumped = output.model_dump(mode="json", by_alias=True)
        cleaned = _clean(dumped, self.receives_untrusted(caller))
        model = output if cleaned == dumped else self._revalidate(tool, output, cleaned)
        return model, cleaned

    async def shape(
        self, caller: CallerContext, tool: str, output: ContractModel, part: Part = "output"
    ) -> ContractModel | ArtifactHandle:
        model, cleaned = self._cleaned(caller, tool, output)
        size = len(canonical_json(cleaned))
        schema = f"{tool}#/{part}"
        items = cleaned.get("items") if isinstance(cleaned, dict) else None
        if isinstance(model, ItemList) and isinstance(items, list):
            if len(items) > MAX_INLINE_ITEMS or size > MAX_INLINE_BYTES:
                return await self._offload(caller, tool, f"{schema}/items", items, _sample(items))
        elif size > MAX_INLINE_BYTES:
            return await self._offload(caller, tool, schema, [cleaned], ())
        return model

    # A bulk job's rows (ADR-044): every item goes to the artifact, whatever the size, cleaned
    # as any response is.
    async def snapshot(
        self, caller: CallerContext, tool: str, output: ItemList[ContractModel]
    ) -> ArtifactRef:
        _, cleaned = self._cleaned(caller, tool, output)
        items = cleaned.get("items") if isinstance(cleaned, dict) else None
        if not isinstance(items, list):
            raise TypeError(f"{tool}: a snapshot needs a list of items")
        return await self._write(caller, tool, items)

    # Rows a job keeps beside its result, such as a migration log (ADR-070), cleaned as any
    # response is, under the tool's name and the part's.
    async def write_rows(
        self, caller: CallerContext, tool: str, part: str, rows: Sequence[JsonValue]
    ) -> ArtifactRef:
        keep = self.receives_untrusted(caller)
        return await self._write(caller, f"{tool}/{part}", [_clean(row, keep) for row in rows])

    @staticmethod
    def _revalidate(tool: str, output: ContractModel, cleaned: JsonValue) -> ContractModel:
        try:
            return type(output).model_validate(cleaned)
        except ValidationError:
            # The message names no field values: they may be what was redacted.
            raise GatewayError(
                ToolErrorCode.UNREADABLE, f"{tool}: result does not validate after redaction"
            ) from None

    async def _offload(
        self,
        caller: CallerContext,
        tool: str,
        schema: str,
        records: Sequence[JsonValue],
        sample: tuple[dict[str, JsonValue], ...],
    ) -> ArtifactHandle:
        ref = await self._write(caller, tool, records)
        return ArtifactHandle(artifact=ref, count=len(records), item_schema=schema, sample=sample)

    async def _write(
        self, caller: CallerContext, tool: str, records: Sequence[JsonValue]
    ) -> ArtifactRef:
        lines = b"".join(canonical_json(record) + b"\n" for record in records)
        # mtime=0 keeps the bytes, and so the key, the same for the same content.
        body = gzip.compress(lines, mtime=0)
        digest = sha256_hex(body)
        key = f"{caller.run_id}/{tool}/{digest}.jsonl.gz"
        await self.artifacts.put(key, body, ARTIFACT_MEDIA_TYPE)
        return ArtifactRef(
            bucket=self.artifacts.bucket,
            key=key,
            sha256=f"sha256:{digest}",
            size_bytes=len(body),
            media_type=ARTIFACT_MEDIA_TYPE,
            records=len(records),
        )
