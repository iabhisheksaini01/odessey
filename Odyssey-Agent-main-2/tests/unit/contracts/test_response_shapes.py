from typing import Any

import pytest
from pydantic import ValidationError
from urmp_contracts.base import ContractModel
from urmp_contracts.envelopes import (
    RESULT_SAMPLE,
    ArtifactHandle,
    ItemList,
    ToolResult,
    UntrustedText,
)

pytestmark = pytest.mark.unit

HASH_A = "sha256:" + "a" * 64


class Repo(ContractModel):
    name: str


class Repos(ItemList[Repo]):
    pass


def artifact(records: int | None = 9) -> dict[str, Any]:
    return {
        "bucket": "contoso-poc-artifacts",
        "key": "run_0007/ado.git.list_repositories/" + "a" * 64 + ".jsonl.gz",
        "sha256": HASH_A,
        "size_bytes": 812,
        "media_type": "application/x-ndjson+gzip",
        "records": records,
    }


def handle(**overrides: Any) -> dict[str, Any]:
    return {
        "artifact": artifact(),
        "count": 9,
        "item_schema": "ado.git.list_repositories#/output/items",
        "sample": [{"name": "cart"}],
        **overrides,
    }


class TestUntrustedText:
    def test_carries_text_and_origin(self) -> None:
        text = UntrustedText(untrusted_text="fix build", origin="ado:Payments/cart@1a2b#message")
        assert text.untrusted_text == "fix build"

    def test_withheld_text_keeps_its_origin(self) -> None:
        text = UntrustedText(untrusted_text=None, origin="ado:Payments/cart@1a2b#message")
        assert text.model_dump() == {
            "untrusted_text": None,
            "origin": "ado:Payments/cart@1a2b#message",
        }

    def test_text_must_be_given_explicitly(self) -> None:
        with pytest.raises(ValidationError, match="untrusted_text"):
            UntrustedText.model_validate({"origin": "ado:x"})

    @pytest.mark.parametrize(
        "origin", ["", 'a"b', "a<b", "a>b", "a&b", "a'b", "a\nb", "a`b", "x" * 201]
    )
    def test_origin_cannot_break_out_of_a_delimiter(self, origin: str) -> None:
        with pytest.raises(ValidationError, match="origin"):
            UntrustedText(untrusted_text="x", origin=origin)

    def test_origin_may_hold_spaces(self) -> None:
        text = UntrustedText(untrusted_text="x", origin="ado:Contoso Project/wiki#Home")
        assert text.origin == "ado:Contoso Project/wiki#Home"


class TestArtifactHandle:
    def test_valid_handle_round_trips_through_json(self) -> None:
        parsed = ArtifactHandle.model_validate(handle())
        assert ArtifactHandle.model_validate_json(parsed.model_dump_json()) == parsed

    def test_count_must_match_artifact_records(self) -> None:
        with pytest.raises(ValidationError, match=r"artifact\.records must equal count"):
            ArtifactHandle.model_validate(handle(count=10))

    def test_artifact_must_state_its_records(self) -> None:
        with pytest.raises(ValidationError, match=r"artifact\.records must equal count"):
            ArtifactHandle.model_validate(handle(artifact=artifact(records=None)))

    def test_sample_is_capped(self) -> None:
        sample = [{"name": str(i)} for i in range(RESULT_SAMPLE + 1)]
        with pytest.raises(ValidationError, match="sample"):
            ArtifactHandle.model_validate(handle(sample=sample))

    def test_sample_cannot_exceed_count(self) -> None:
        with pytest.raises(ValidationError, match="sample cannot be larger than count"):
            ArtifactHandle.model_validate(
                handle(artifact=artifact(records=1), count=1, sample=[{"a": 1}, {"a": 2}])
            )

    def test_sample_of_five(self) -> None:
        assert RESULT_SAMPLE == 5


class TestItemList:
    def test_items_are_typed(self) -> None:
        repos = Repos.model_validate({"items": [{"name": "cart"}]})
        assert repos.items == (Repo(name="cart"),)

    def test_is_an_item_list(self) -> None:
        assert isinstance(Repos(items=()), ItemList)


class TestToolResultArtifact:
    def test_large_data_travels_as_an_artifact_handle(self) -> None:
        result = ToolResult[Repos].model_validate(
            {"status": "ok", "artifact": handle(), "ledger_id": "9"}
        )
        assert result.artifact is not None
        assert result.artifact.count == 9

    def test_ok_result_cannot_carry_both_data_and_artifact(self) -> None:
        with pytest.raises(ValidationError, match="exactly one of data or artifact"):
            ToolResult[Repos].model_validate(
                {"status": "ok", "data": {"items": []}, "artifact": handle(), "ledger_id": "9"}
            )

    def test_ok_result_needs_data_or_artifact(self) -> None:
        with pytest.raises(ValidationError, match="exactly one of data or artifact"):
            ToolResult[Repos].model_validate({"status": "ok", "ledger_id": "9"})

    def test_error_result_cannot_carry_an_artifact(self) -> None:
        with pytest.raises(ValidationError, match="error results cannot carry data"):
            ToolResult[Repos].model_validate(
                {
                    "status": "error",
                    "artifact": handle(),
                    "error": {"code": "CONFLICT", "message": "x"},
                    "ledger_id": "9",
                }
            )
