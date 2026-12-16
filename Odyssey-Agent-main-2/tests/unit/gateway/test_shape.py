import gzip
import json
from typing import Annotated, Any

import pytest
from gateway_fakes import SKILL, caller, worker
from pydantic import Field
from urmp_contracts.base import ContractModel
from urmp_contracts.digest import sha256_digest
from urmp_contracts.envelopes import (
    RESULT_SAMPLE,
    ArtifactHandle,
    ItemList,
    ToolErrorCode,
    UntrustedText,
)
from urmp_gateway.errors import GatewayError
from urmp_gateway.pipeline.shape import (
    ARTIFACT_MEDIA_TYPE,
    MAX_INLINE_BYTES,
    MAX_INLINE_ITEMS,
    InMemoryArtifactStore,
    ResponseShaper,
)

pytestmark = pytest.mark.unit

TOOL = "ado.git.list_commits"
BUCKET = "contoso-poc-artifacts"
TOKEN = "ghp_" + "A1b2" * 9
ADO_PAT = "abcdefghijklmnopqrstuvwxyz234567" + "abcdefghijklmnopqrst"
ORIGIN = "ado:Payments/payments-api@1a2b#message"


class Commit(ContractModel):
    sha: str
    message: UntrustedText


class Commits(ItemList[Commit]):
    pass


class Blob(ContractModel):
    path: str
    content: str


class Aliased(ContractModel):
    id: str = Field(alias="$id")


class Named(ContractModel):
    name: Annotated[str, Field(pattern=r"^[a-z0-9]+$")]


def commit(n: int, text: str = "fix build") -> Commit:
    return Commit(sha=f"{n:040x}", message=UntrustedText(untrusted_text=text, origin=ORIGIN))


def commits(count: int, text: str = "fix build") -> Commits:
    return Commits(items=tuple(commit(n, text) for n in range(count)))


def shaper(**overrides: frozenset[str]) -> ResponseShaper:
    return ResponseShaper(artifacts=InMemoryArtifactStore(BUCKET), **overrides)


def stored_lines(store: InMemoryArtifactStore, handle: ArtifactHandle) -> list[Any]:
    body = store.objects[handle.artifact.key]
    return [json.loads(line) for line in gzip.decompress(body).splitlines()]


def store_of(shp: ResponseShaper) -> InMemoryArtifactStore:
    assert isinstance(shp.artifacts, InMemoryArtifactStore)
    return shp.artifacts


class TestUntrustedText:
    async def test_agent_gets_untrusted_text_withheld(self) -> None:
        shaped = await shaper().shape(caller(), TOOL, commits(1))
        assert isinstance(shaped, Commits)
        assert shaped.items[0].message == UntrustedText(untrusted_text=None, origin=ORIGIN)

    async def test_worker_gets_untrusted_text(self) -> None:
        shaped = await shaper().shape(worker(), TOOL, commits(1))
        assert isinstance(shaped, Commits)
        assert shaped.items[0].message.untrusted_text == "fix build"

    async def test_agent_skill_that_needs_text_gets_it(self) -> None:
        shaped = await shaper(untrusted_skills=frozenset({SKILL})).shape(caller(), TOOL, commits(1))
        assert isinstance(shaped, Commits)
        assert shaped.items[0].message.untrusted_text == "fix build"

    async def test_withheld_text_keeps_a_redacted_origin(self) -> None:
        leaky = Commit(sha="1", message=UntrustedText(untrusted_text="x", origin=f"ado:{TOKEN}"))
        shaped = await shaper().shape(caller(), TOOL, Commits(items=(leaky,)))
        assert isinstance(shaped, Commits)
        assert shaped.items[0].message.origin == "ado:[redacted:github-token]"

    async def test_other_fields_reach_the_agent(self) -> None:
        shaped = await shaper().shape(caller(), TOOL, commits(1))
        assert isinstance(shaped, Commits)
        assert shaped.items[0].sha == f"{0:040x}"


class TestRedaction:
    async def test_secrets_are_masked_in_untrusted_text(self) -> None:
        shaped = await shaper().shape(worker(), TOOL, commits(1, f"rotate {TOKEN}"))
        assert isinstance(shaped, Commits)
        assert shaped.items[0].message.untrusted_text == "rotate [redacted:github-token]"

    async def test_secrets_are_masked_in_plain_fields(self) -> None:
        blob = Blob(path="app.config", content="Password=hunter2;")
        shaped = await shaper().shape(caller(), TOOL, blob)
        assert shaped == Blob(path="app.config", content="Password=[redacted:secret];")

    async def test_aliased_fields_survive_redaction(self) -> None:
        shaped = await shaper().shape(caller(), TOOL, Aliased.model_validate({"$id": TOKEN}))
        assert shaped == Aliased.model_validate({"$id": "[redacted:github-token]"})

    async def test_clean_output_is_returned_as_is(self) -> None:
        blob = Blob(path="README.md", content="hello")
        assert await shaper().shape(caller(), TOOL, blob) is blob

    async def test_output_invalid_after_redaction_is_unreadable(self) -> None:
        with pytest.raises(GatewayError) as caught:
            await shaper().shape(caller(), TOOL, Named(name=ADO_PAT))
        assert caught.value.code is ToolErrorCode.UNREADABLE
        assert ADO_PAT not in caught.value.message


class TestDataByReference:
    async def test_list_at_the_item_limit_stays_inline(self) -> None:
        shaped = await shaper().shape(worker(), TOOL, commits(MAX_INLINE_ITEMS))
        assert isinstance(shaped, Commits)
        assert len(shaped.items) == MAX_INLINE_ITEMS

    async def test_list_over_the_item_limit_becomes_an_artifact(self) -> None:
        shaped = await shaper().shape(worker(), TOOL, commits(MAX_INLINE_ITEMS + 1))
        assert isinstance(shaped, ArtifactHandle)
        assert shaped.count == MAX_INLINE_ITEMS + 1
        assert shaped.artifact.records == MAX_INLINE_ITEMS + 1
        assert shaped.item_schema == f"{TOOL}#/output/items"

    async def test_sample_is_the_first_items(self) -> None:
        shaped = await shaper().shape(worker(), TOOL, commits(MAX_INLINE_ITEMS + 1))
        assert isinstance(shaped, ArtifactHandle)
        assert len(shaped.sample) == RESULT_SAMPLE
        assert [s["sha"] for s in shaped.sample] == [f"{n:040x}" for n in range(RESULT_SAMPLE)]

    async def test_short_list_over_the_byte_limit_becomes_an_artifact(self) -> None:
        big = "x" * (MAX_INLINE_BYTES // 3)
        shaped = await shaper().shape(worker(), TOOL, commits(4, big))
        assert isinstance(shaped, ArtifactHandle)
        assert shaped.count == 4

    async def test_sample_stays_under_the_byte_limit(self) -> None:
        big = "x" * (MAX_INLINE_BYTES * 2 // 5)
        shaped = await shaper().shape(worker(), TOOL, commits(4, big))
        assert isinstance(shaped, ArtifactHandle)
        assert len(shaped.sample) == 2

    async def test_large_single_object_is_one_record(self) -> None:
        blob = Blob(path="big.bin", content="x" * (MAX_INLINE_BYTES + 1))
        shp = shaper()
        shaped = await shp.shape(worker(), TOOL, blob)
        assert isinstance(shaped, ArtifactHandle)
        assert (shaped.count, shaped.sample) == (1, ())
        assert shaped.item_schema == f"{TOOL}#/output"
        assert stored_lines(store_of(shp), shaped) == [blob.model_dump(mode="json")]

    async def test_object_at_the_byte_limit_stays_inline(self) -> None:
        overhead = len('{"content":"","path":"p"}')
        blob = Blob(path="p", content="x" * (MAX_INLINE_BYTES - overhead))
        assert await shaper().shape(worker(), TOOL, blob) is blob

    async def test_dry_run_part_names_the_schema(self) -> None:
        blob = Blob(path="big.bin", content="x" * (MAX_INLINE_BYTES + 1))
        shaped = await shaper().shape(worker(), TOOL, blob, part="dry_run")
        assert isinstance(shaped, ArtifactHandle)
        assert shaped.item_schema == f"{TOOL}#/dry_run"

    async def test_artifact_holds_one_json_line_per_item(self) -> None:
        shp = shaper()
        shaped = await shp.shape(worker(), TOOL, commits(MAX_INLINE_ITEMS + 1))
        assert isinstance(shaped, ArtifactHandle)
        lines = stored_lines(store_of(shp), shaped)
        assert lines == [c.model_dump(mode="json") for c in commits(MAX_INLINE_ITEMS + 1).items]

    async def test_artifact_is_content_addressed_under_the_run_and_tool(self) -> None:
        shp = shaper()
        shaped = await shp.shape(worker(), TOOL, commits(MAX_INLINE_ITEMS + 1))
        assert isinstance(shaped, ArtifactHandle)
        body = store_of(shp).objects[shaped.artifact.key]
        digest = sha256_digest(body)
        assert shaped.artifact.sha256 == digest
        assert shaped.artifact.key == f"run_0007/{TOOL}/{digest.removeprefix('sha256:')}.jsonl.gz"
        assert shaped.artifact.bucket == BUCKET
        assert shaped.artifact.size_bytes == len(body)
        assert shaped.artifact.media_type == ARTIFACT_MEDIA_TYPE

    async def test_artifact_bytes_carry_no_timestamp(self) -> None:
        shp = shaper()
        shaped = await shp.shape(worker(), TOOL, commits(MAX_INLINE_ITEMS + 1))
        assert isinstance(shaped, ArtifactHandle)
        assert store_of(shp).objects[shaped.artifact.key][4:8] == bytes(4)

    async def test_same_result_gives_the_same_artifact(self) -> None:
        first = await shaper().shape(worker(), TOOL, commits(MAX_INLINE_ITEMS + 1))
        second = await shaper().shape(worker(), TOOL, commits(MAX_INLINE_ITEMS + 1))
        assert first == second

    async def test_agent_artifact_has_untrusted_text_withheld(self) -> None:
        shp = shaper()
        shaped = await shp.shape(caller(), TOOL, commits(MAX_INLINE_ITEMS + 1))
        assert isinstance(shaped, ArtifactHandle)
        lines = stored_lines(store_of(shp), shaped)
        withheld = {"untrusted_text": None, "origin": ORIGIN}
        assert all(line["message"] == withheld for line in lines)
        assert all(s["message"] == withheld for s in shaped.sample)

    async def test_artifact_content_is_redacted(self) -> None:
        shp = shaper()
        shaped = await shp.shape(worker(), TOOL, commits(MAX_INLINE_ITEMS + 1, TOKEN))
        assert isinstance(shaped, ArtifactHandle)
        assert TOKEN.encode() not in gzip.decompress(store_of(shp).objects[shaped.artifact.key])
