import gzip
import json
import secrets
from collections.abc import Iterator
from typing import TYPE_CHECKING

import pytest
from gateway_fakes import worker
from object_store_helpers import s3_client, scratch_bucket
from urmp_contracts.base import ContractModel
from urmp_contracts.digest import sha256_digest
from urmp_contracts.envelopes import ArtifactHandle, ItemList, ToolErrorCode
from urmp_gateway.errors import GatewayError
from urmp_gateway.pipeline.shape import MAX_INLINE_ITEMS, ResponseShaper
from urmp_gateway.storage.artifacts import S3ArtifactStore

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

pytestmark = pytest.mark.integration


class Repo(ContractModel):
    name: str


class Repos(ItemList[Repo]):
    pass


@pytest.fixture
def s3() -> "S3Client":
    return s3_client()


@pytest.fixture
def bucket(s3: "S3Client") -> Iterator[str]:
    with scratch_bucket(s3) as name:
        yield name


async def test_large_result_lands_in_the_bucket_and_matches_its_ref(
    s3: "S3Client", bucket: str
) -> None:
    shaper = ResponseShaper(artifacts=S3ArtifactStore(client=s3, bucket=bucket))
    repos = Repos(items=tuple(Repo(name=f"repo-{n}") for n in range(MAX_INLINE_ITEMS + 1)))
    handle = await shaper.shape(worker(), "ado.git.list_repositories", repos)
    assert isinstance(handle, ArtifactHandle)
    body = s3.get_object(Bucket=bucket, Key=handle.artifact.key)["Body"].read()
    assert sha256_digest(body) == handle.artifact.sha256
    lines = [json.loads(line) for line in gzip.decompress(body).splitlines()]
    assert lines == [{"name": f"repo-{n}"} for n in range(MAX_INLINE_ITEMS + 1)]


async def test_missing_bucket_is_a_retryable_error(s3: "S3Client") -> None:
    store = S3ArtifactStore(client=s3, bucket=f"urmp-missing-{secrets.token_hex(6)}")
    with pytest.raises(GatewayError) as caught:
        await store.put("k", b"b", "application/octet-stream")
    assert caught.value.code is ToolErrorCode.PROVIDER_5XX
