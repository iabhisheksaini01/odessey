import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

import boto3
from botocore.config import Config
from local_stack import ENV_FILE, read_env_file

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client


def s3_client() -> "S3Client":
    env = read_env_file(ENV_FILE)
    return boto3.client(
        "s3",
        endpoint_url="http://127.0.0.1:9000",
        aws_access_key_id=env["OBJECT_STORE_ACCESS_KEY"],
        aws_secret_access_key=env["OBJECT_STORE_SECRET_KEY"],
        region_name="us-east-1",
        config=Config(s3={"addressing_style": "path"}, retries={"max_attempts": 1}),
    )


# A bucket per test. Locked buckets are only used with GOVERNANCE retention, which the cleanup
# can bypass; COMPLIANCE objects could not be removed until they expire.
@contextmanager
def scratch_bucket(s3: "S3Client", *, object_lock: bool = False) -> Iterator[str]:
    name = f"urmp-test-{secrets.token_hex(6)}"
    s3.create_bucket(Bucket=name, ObjectLockEnabledForBucket=object_lock)
    try:
        yield name
    finally:
        listed = s3.list_object_versions(Bucket=name)
        for item in [*listed.get("Versions", []), *listed.get("DeleteMarkers", [])]:
            s3.delete_object(
                Bucket=name,
                Key=item["Key"],
                VersionId=item["VersionId"],
                BypassGovernanceRetention=True,
            )
        s3.delete_bucket(Bucket=name)
