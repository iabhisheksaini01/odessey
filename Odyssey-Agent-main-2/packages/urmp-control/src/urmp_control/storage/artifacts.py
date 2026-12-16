import asyncio
import gzip
import json
import zlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from pydantic import JsonValue
from urmp_contracts.bulk import JSONL_MEDIA_TYPE
from urmp_contracts.digest import canonical_json, sha256_hex
from urmp_contracts.envelopes import ArtifactRef
from urmp_contracts.errors import (
    ArtifactUnavailableError,
    ExtractionFailedError,
    GatewayRefusedError,
)
from urmp_contracts.settings import StorageSettings

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

# Reads a bulk job's rows from the artifact bucket (doc 10, 7.1; ADR-044), and writes the control
# plane's own artifacts. The gateway wrote
# them; the reader takes only the profile's bucket, checks the bytes against the ref's size and
# hash, and the line count against its records, before a row reaches the mapping.
Rows = list[dict[str, JsonValue]]


class Artifacts(Protocol):
    async def rows(self, ref: ArtifactRef) -> Rows: ...

    # The control plane's own artifacts, such as the access matrix (ADR-054).
    async def write_rows(self, key: str, rows: Rows) -> ArtifactRef: ...


def parse_rows(ref: ArtifactRef, body: bytes) -> Rows:
    if ref.media_type != JSONL_MEDIA_TYPE:
        raise ExtractionFailedError(
            f"artifact {ref.key} is {ref.media_type}, not {JSONL_MEDIA_TYPE}"
        )
    if len(body) != ref.size_bytes or f"sha256:{sha256_hex(body)}" != ref.sha256:
        raise GatewayRefusedError(f"artifact {ref.key} does not match its ref")
    try:
        lines = gzip.decompress(body).splitlines()
        rows = [json.loads(line) for line in lines if line.strip()]
    except (OSError, EOFError, zlib.error, ValueError):
        raise ExtractionFailedError(f"artifact {ref.key} is not gzipped JSON lines") from None
    if not all(isinstance(row, dict) for row in rows):
        raise ExtractionFailedError(f"artifact {ref.key} holds a line that is not an object")
    if ref.records is not None and len(rows) != ref.records:
        raise ExtractionFailedError(f"artifact {ref.key} has {len(rows)} rows, not {ref.records}")
    return rows


# Credentials come from the standard AWS chain, as in the gateway.
def s3_client(storage: StorageSettings) -> "S3Client":
    if storage.s3_endpoint_url is None:
        return boto3.client("s3")
    return boto3.client(
        "s3",
        endpoint_url=str(storage.s3_endpoint_url),
        config=Config(s3={"addressing_style": "path"}),
    )


def jsonl_body(rows: Rows) -> bytes:
    lines = b"".join(canonical_json(row) + b"\n" for row in rows)
    # mtime=0, so the same rows give the same bytes and the same hash.
    return gzip.compress(lines, mtime=0)


@dataclass(frozen=True, slots=True)
class S3Artifacts:
    client: "S3Client" = field(repr=False)
    bucket: str

    async def rows(self, ref: ArtifactRef) -> Rows:
        if ref.bucket != self.bucket:
            raise GatewayRefusedError(f"artifact {ref.key} is not in the artifact bucket")
        try:
            body = await asyncio.to_thread(self._get, ref.key)
        except (BotoCoreError, ClientError) as error:
            raise ArtifactUnavailableError(
                f"artifact {ref.key} could not be read ({type(error).__name__})"
            ) from None
        return parse_rows(ref, body)

    def _get(self, key: str) -> bytes:
        return self.client.get_object(Bucket=self.bucket, Key=key)["Body"].read()

    async def write_rows(self, key: str, rows: Rows) -> ArtifactRef:
        body = jsonl_body(rows)
        try:
            await asyncio.to_thread(
                self.client.put_object,
                Bucket=self.bucket,
                Key=key,
                Body=body,
                ContentType=JSONL_MEDIA_TYPE,
            )
        except (BotoCoreError, ClientError) as error:
            raise ArtifactUnavailableError(
                f"artifact {key} could not be written ({type(error).__name__})"
            ) from None
        return ArtifactRef(
            bucket=self.bucket,
            key=key,
            sha256=f"sha256:{sha256_hex(body)}",
            size_bytes=len(body),
            media_type=JSONL_MEDIA_TYPE,
            records=len(rows),
        )
