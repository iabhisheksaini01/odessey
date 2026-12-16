from typing import TYPE_CHECKING, Any, cast

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from urmp_contracts.envelopes import ToolErrorCode
from urmp_gateway.errors import GatewayError
from urmp_gateway.storage.artifacts import S3ArtifactStore

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

pytestmark = pytest.mark.unit

BUCKET = "contoso-poc-artifacts"


class StubS3:
    def __init__(self, failure: Exception | None = None) -> None:
        self.failure = failure
        self.puts: list[dict[str, Any]] = []

    def put_object(self, **kwargs: Any) -> dict[str, Any]:
        if self.failure is not None:
            raise self.failure
        self.puts.append(kwargs)
        return {}


def store(stub: StubS3) -> S3ArtifactStore:
    return S3ArtifactStore(client=cast("S3Client", stub), bucket=BUCKET)


async def test_put_writes_the_object_to_the_bucket() -> None:
    stub = StubS3()
    await store(stub).put("run_0007/t.x/abc.jsonl.gz", b"body", "application/x-ndjson+gzip")
    assert stub.puts == [
        {
            "Bucket": BUCKET,
            "Key": "run_0007/t.x/abc.jsonl.gz",
            "Body": b"body",
            "ContentType": "application/x-ndjson+gzip",
        }
    ]


def test_bucket_is_exposed_for_artifact_refs() -> None:
    assert store(StubS3()).bucket == BUCKET


@pytest.mark.parametrize(
    "failure",
    [
        ClientError({"Error": {"Code": "SlowDown", "Message": "x"}}, "PutObject"),
        EndpointConnectionError(endpoint_url="http://127.0.0.1:9000"),
    ],
)
async def test_store_failure_is_retryable(failure: Exception) -> None:
    with pytest.raises(GatewayError) as caught:
        await store(StubS3(failure)).put("k", b"b", "m")
    assert caught.value.code is ToolErrorCode.PROVIDER_5XX
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__


def test_client_is_not_in_the_repr() -> None:
    assert "StubS3" not in repr(store(StubS3()))
