import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from botocore.exceptions import BotoCoreError, ClientError
from urmp_contracts.envelopes import ToolErrorCode

from urmp_gateway.errors import GatewayError

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client


# The artifact bucket for results moved out of tool responses (ADR-018). S3 in AWS, RustFS
# locally. boto3 blocks, so each put runs in a worker thread.
@dataclass(frozen=True, slots=True)
class S3ArtifactStore:
    client: "S3Client" = field(repr=False)
    bucket: str

    async def put(self, key: str, body: bytes, media_type: str) -> None:
        try:
            await asyncio.to_thread(
                self.client.put_object,
                Bucket=self.bucket,
                Key=key,
                Body=body,
                ContentType=media_type,
            )
        except (BotoCoreError, ClientError) as error:
            # Retryable: a retried read runs again, and a retried write replays its stored
            # output, so the put is tried again either way.
            raise GatewayError(
                ToolErrorCode.PROVIDER_5XX, f"artifact store unavailable ({type(error).__name__})"
            ) from None
