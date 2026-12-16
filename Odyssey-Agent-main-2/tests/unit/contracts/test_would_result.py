from typing import Any

import pytest
from pydantic import JsonValue, ValidationError
from urmp_contracts.digest import canonical_json, sha256_digest
from urmp_contracts.envelopes import (
    PreconditionStatus,
    WouldAction,
    WouldResult,
    request_body_hash,
)
from urmp_contracts.schemas import SCHEMAS

pytestmark = pytest.mark.unit

BODY_HASH = "sha256:" + "9" * 64
PREVIEW = {"method": "POST", "path": "/repos/contoso-target/payments-api/rulesets"}
CURRENT = {"name": "protect-main", "enforcement": "evaluate"}
CHANGE = {"path": "enforcement", "current": "evaluate", "proposed": "active"}


def would(**overrides: Any) -> dict[str, Any]:
    return {
        "tool": "github.rulesets.create",
        "dry_run": True,
        "would": "create",
        "request_preview": {**PREVIEW, "body_hash": BODY_HASH},
        "current": None,
        "diff": None,
        "preconditions": [],
        **overrides,
    }


def test_doc_10_example_validates() -> None:
    result = WouldResult.model_validate(
        would(
            preconditions=[
                {"check": "repo exists", "status": "pending", "detail": "created in L3"},
                {
                    "check": "team payments-leads id resolvable",
                    "status": "pending",
                    "detail": "created in L2",
                },
            ]
        )
    )
    assert result.would is WouldAction.CREATE
    assert result.preconditions[0].status is PreconditionStatus.PENDING


def test_round_trips_through_json() -> None:
    result = WouldResult.model_validate(would())
    assert WouldResult.model_validate_json(result.model_dump_json()) == result


def test_dry_run_is_always_true() -> None:
    with pytest.raises(ValidationError, match="dry_run"):
        WouldResult.model_validate(would(dry_run=False))


def test_unknown_action_is_refused() -> None:
    with pytest.raises(ValidationError, match="would"):
        WouldResult.model_validate(would(would="archive"))


# A human's replace deletes, then creates (doc 10, 10.3; ADR-059): a delete sends a request.
def test_a_delete_needs_its_request() -> None:
    with pytest.raises(ValidationError, match="delete needs request_preview"):
        WouldResult.model_validate(would(would="delete", request_preview=None))


class TestActions:
    def test_create_needs_a_request(self) -> None:
        with pytest.raises(ValidationError, match="create needs request_preview"):
            WouldResult.model_validate(would(request_preview=None))

    def test_create_has_no_current_state(self) -> None:
        with pytest.raises(ValidationError, match="create cannot have current"):
            WouldResult.model_validate(would(current=CURRENT))

    def test_update_needs_current_state_and_a_diff(self) -> None:
        ok = WouldResult.model_validate(would(would="update", current=CURRENT, diff=[CHANGE]))
        assert ok.diff is not None
        assert ok.diff[0].proposed == "active"
        with pytest.raises(ValidationError, match="update needs current"):
            WouldResult.model_validate(would(would="update", diff=[CHANGE]))
        with pytest.raises(ValidationError, match="update needs a diff"):
            WouldResult.model_validate(would(would="update", current=CURRENT, diff=[]))

    def test_noop_sends_nothing(self) -> None:
        ok = WouldResult.model_validate(would(would="noop", request_preview=None, current=CURRENT))
        assert ok.request_preview is None
        with pytest.raises(ValidationError, match="noop cannot have request_preview"):
            WouldResult.model_validate(would(would="noop", current=CURRENT))
        with pytest.raises(ValidationError, match="noop cannot have a diff"):
            WouldResult.model_validate(
                would(would="noop", request_preview=None, current=CURRENT, diff=[CHANGE])
            )

    def test_noop_and_conflict_need_current_state(self) -> None:
        for action in ("noop", "conflict"):
            with pytest.raises(ValidationError, match=f"{action} needs current"):
                WouldResult.model_validate(would(would=action, request_preview=None))

    def test_conflict_sends_nothing(self) -> None:
        with pytest.raises(ValidationError, match="conflict cannot have request_preview"):
            WouldResult.model_validate(would(would="conflict", current=CURRENT))

    def test_failed_precondition_means_blocked(self) -> None:
        failed = [{"check": "repo exists", "status": "failed"}]
        with pytest.raises(ValidationError, match="failed precondition"):
            WouldResult.model_validate(would(preconditions=failed))
        blocked = WouldResult.model_validate(
            would(would="blocked_precondition", preconditions=failed)
        )
        assert blocked.would is WouldAction.BLOCKED_PRECONDITION

    def test_blocked_needs_a_failed_precondition(self) -> None:
        pending = [{"check": "repo exists", "status": "pending"}]
        with pytest.raises(ValidationError, match="blocked_precondition needs a failed"):
            WouldResult.model_validate(would(would="blocked_precondition", preconditions=pending))


class TestRequestPreview:
    @pytest.mark.parametrize("method", ["POST", "PUT", "PATCH"])
    def test_body_methods_need_a_body_hash(self, method: str) -> None:
        with pytest.raises(ValidationError, match="needs body_hash"):
            WouldResult.model_validate(would(request_preview={**PREVIEW, "method": method}))

    def test_delete_has_no_body(self) -> None:
        preview = {**PREVIEW, "method": "DELETE", "body_hash": BODY_HASH}
        with pytest.raises(ValidationError, match="DELETE cannot have body_hash"):
            WouldResult.model_validate(would(request_preview=preview))
        ok = {**PREVIEW, "method": "DELETE"}
        assert WouldResult.model_validate(would(request_preview=ok)).request_preview

    @pytest.mark.parametrize("method", ["GET", "HEAD", "post"])
    def test_only_write_methods_are_previewed(self, method: str) -> None:
        preview = {**PREVIEW, "method": method, "body_hash": BODY_HASH}
        with pytest.raises(ValidationError, match="method"):
            WouldResult.model_validate(would(request_preview=preview))

    @pytest.mark.parametrize(
        "path", ["repos/x", "https://api.github.com/repos/x", "/repos/x y", "/repos/x\n"]
    )
    def test_path_is_an_absolute_api_path(self, path: str) -> None:
        preview = {**PREVIEW, "path": path, "body_hash": BODY_HASH}
        with pytest.raises(ValidationError, match="path"):
            WouldResult.model_validate(would(request_preview=preview))


def test_body_hash_is_the_canonical_json_digest() -> None:
    body: JsonValue = {
        "name": "protect-main",
        "rules": [{"type": "deletion"}],
        "enforcement": "active",
    }
    reordered: JsonValue = {
        "enforcement": "active",
        "rules": [{"type": "deletion"}],
        "name": "protect-main",
    }
    assert request_body_hash(body) == sha256_digest(canonical_json(body))
    assert request_body_hash(body) == request_body_hash(reordered)


def test_schema_is_exported() -> None:
    entry = SCHEMAS["envelope.would_result"]
    assert entry.model is WouldResult
