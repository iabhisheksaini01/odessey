import gzip
import io
from typing import TYPE_CHECKING, Any, cast

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from urmp_contracts.digest import sha256_hex
from urmp_contracts.envelopes import ArtifactRef
from urmp_contracts.errors import (
    ArtifactUnavailableError,
    ExtractionFailedError,
    GatewayRefusedError,
)
from urmp_control.storage.artifacts import S3Artifacts, parse_rows

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

pytestmark = pytest.mark.unit

# Reading a bulk job's rows back (doc 10, 7.1; ADR-044): only the artifact bucket, and only
# bytes that match the ref the gateway returned.
BUCKET = "contoso-poc-artifacts"
KEY = "run_0007/bulk.code.repos.snapshot/abc.jsonl.gz"
ROWS: list[dict[str, Any]] = [{"id": "r1", "name": "a"}, {"id": "r2", "name": "b"}]


def jsonl(lines: list[str]) -> bytes:
    return gzip.compress("".join(f"{line}\n" for line in lines).encode("utf-8"))


BODY = jsonl(['{"id": "r1", "name": "a"}', '{"id": "r2", "name": "b"}'])


def ref(body: bytes = BODY, **changes: Any) -> ArtifactRef:
    base: dict[str, Any] = {
        "bucket": BUCKET,
        "key": KEY,
        "sha256": f"sha256:{sha256_hex(body)}",
        "size_bytes": len(body),
        "media_type": "application/x-ndjson+gzip",
        "records": 2,
    }
    return ArtifactRef.model_validate({**base, **changes})


class TestParseRows:
    def test_matching_bytes_give_their_rows(self) -> None:
        assert parse_rows(ref(), BODY) == ROWS

    def test_another_media_type_is_refused(self) -> None:
        with pytest.raises(ExtractionFailedError, match="not application/x-ndjson"):
            parse_rows(ref(media_type="application/json"), BODY)

    def test_bytes_that_do_not_match_the_hash_are_refused(self) -> None:
        tampered = jsonl(['{"id": "r1", "name": "x"}', '{"id": "r2", "name": "b"}'])
        with pytest.raises(GatewayRefusedError, match="does not match its ref"):
            parse_rows(ref(size_bytes=len(tampered)), tampered)

    def test_bytes_of_another_size_are_refused(self) -> None:
        with pytest.raises(GatewayRefusedError, match="does not match its ref"):
            parse_rows(ref(size_bytes=len(BODY) + 1), BODY)

    def test_bytes_that_are_not_gzipped_json_lines_are_refused(self) -> None:
        plain = b'{"id": "r1"}\n'
        with pytest.raises(ExtractionFailedError, match="not gzipped JSON lines"):
            parse_rows(ref(plain), plain)

    def test_a_line_that_is_not_an_object_is_refused(self) -> None:
        body = jsonl(['{"id": "r1"}', "[1, 2]"])
        with pytest.raises(ExtractionFailedError, match="not an object"):
            parse_rows(ref(body), body)

    def test_a_row_count_other_than_the_refs_is_refused(self) -> None:
        with pytest.raises(ExtractionFailedError, match="has 2 rows, not 3"):
            parse_rows(ref(records=3), BODY)


class StubS3:
    def __init__(self, body: bytes = BODY, failure: Exception | None = None) -> None:
        self.body = body
        self.failure = failure
        self.gets: list[dict[str, Any]] = []

    def get_object(self, **kwargs: Any) -> dict[str, Any]:
        self.gets.append(kwargs)
        if self.failure is not None:
            raise self.failure
        return {"Body": io.BytesIO(self.body)}


def reader(stub: StubS3) -> S3Artifacts:
    return S3Artifacts(client=cast("S3Client", stub), bucket=BUCKET)


class TestS3Artifacts:
    async def test_rows_are_read_from_the_artifact_bucket(self) -> None:
        stub = StubS3()
        assert await reader(stub).rows(ref()) == ROWS
        assert stub.gets == [{"Bucket": BUCKET, "Key": KEY}]

    async def test_a_ref_to_another_bucket_is_refused_before_any_read(self) -> None:
        stub = StubS3()
        with pytest.raises(GatewayRefusedError, match="not in the artifact bucket"):
            await reader(stub).rows(ref(bucket="contoso-other"))
        assert stub.gets == []

    @pytest.mark.parametrize(
        "failure",
        [
            EndpointConnectionError(endpoint_url="http://127.0.0.1:9000"),
            ClientError({"Error": {"Code": "NoSuchKey", "Message": "gone"}}, "GetObject"),
        ],
    )
    async def test_a_store_failure_is_retryable(self, failure: Exception) -> None:
        with pytest.raises(ArtifactUnavailableError) as raised:
            await reader(StubS3(failure=failure)).rows(ref())
        assert raised.value.retryable


# The control plane's own artifacts (ADR-054): the same rows give the same bytes, and the reader's
# checks accept what the writer wrote.
def test_written_rows_read_back_and_are_deterministic() -> None:
    from urmp_contracts.bulk import JSONL_MEDIA_TYPE
    from urmp_contracts.digest import sha256_hex
    from urmp_contracts.envelopes import ArtifactRef
    from urmp_control.storage.artifacts import jsonl_body, parse_rows

    rows: list[dict[str, Any]] = [{"b": 1, "a": "x"}, {"identity": "i-1", "role": "write"}]
    body = jsonl_body(rows)
    assert body == jsonl_body(rows)
    ref = ArtifactRef(bucket="urmp-artifacts", key="run_0007/access/matrix.jsonl.gz",
                      sha256=f"sha256:{sha256_hex(body)}", size_bytes=len(body),
                      media_type=JSONL_MEDIA_TYPE, records=2)  # fmt: skip
    assert parse_rows(ref, body) == rows
