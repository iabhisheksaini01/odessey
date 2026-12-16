import gzip
from typing import Any

import pytest
from urmp_contracts.digest import canonical_json, sha256_hex
from urmp_contracts.envelopes import ArtifactRef
from urmp_contracts.errors import ExtractionFailedError
from urmp_control.snapshot import read_items
from urmp_control.storage.artifacts import Rows, parse_rows

pytestmark = pytest.mark.unit

# A snapshot read takes every item of one tool, inline or from the artifact the gateway wrote
# when the list was over its limits (doc 10, 2.8 and 9.1; ADR-055).
ITEMS = [{"name": "common-lib"}, {"name": "drift-test"}]


class Tools:
    def __init__(self, body: dict[str, Any]) -> None:
        self.body = body
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((name, arguments))
        return self.body


def offloaded(rows: list[dict[str, Any]]) -> tuple[ArtifactRef, bytes]:
    body = gzip.compress(b"".join(canonical_json(r) + b"\n" for r in rows), mtime=0)
    ref = ArtifactRef(bucket="urmp-artifacts", key="run_0007/github.repos.list/x.jsonl.gz",
                      sha256=f"sha256:{sha256_hex(body)}", size_bytes=len(body),
                      media_type="application/x-ndjson+gzip", records=len(rows))  # fmt: skip
    return ref, body


class Stored:
    def __init__(self, ref: ArtifactRef, body: bytes) -> None:
        self.ref, self.body = ref, body

    async def rows(self, ref: ArtifactRef) -> Rows:
        assert ref == self.ref
        return parse_rows(ref, self.body)

    async def write_rows(self, key: str, rows: Rows) -> ArtifactRef:
        raise AssertionError("a read writes nothing")


async def test_inline_items_are_read_with_the_org_alone() -> None:
    tools = Tools({"status": "ok", "data": {"items": ITEMS}})
    ref, body = offloaded([])
    assert (
        await read_items(tools, Stored(ref, body), "github.repos.list", "contoso-target") == ITEMS
    )
    assert tools.calls == [("github.repos.list", {"org": "contoso-target"})]


async def test_items_over_the_inline_limits_come_from_the_artifact() -> None:
    ref, body = offloaded(ITEMS)
    handle = {"artifact": ref.model_dump(mode="json"), "count": 2, "item_schema": "x/items"}
    tools = Tools({"status": "ok", "artifact": handle})
    assert await read_items(tools, Stored(ref, body), "github.repos.list", "org") == ITEMS


async def test_a_refused_read_fails_rather_than_look_empty() -> None:
    error = {"code": "AUTHZ_DENIED", "message": "no", "retryable": False}
    tools = Tools({"status": "error", "error": error})
    ref, body = offloaded([])
    with pytest.raises(ExtractionFailedError, match="AUTHZ_DENIED"):
        await read_items(tools, Stored(ref, body), "github.teams.list", "org")
