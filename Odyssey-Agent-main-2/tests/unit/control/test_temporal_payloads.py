import pytest
from temporalio.api.common.v1 import Payload
from temporalio.exceptions import ApplicationError
from urmp_contracts.discovery import ActivityTimeouts, RunInput
from urmp_contracts.human import RoleGrants
from urmp_control.temporal.payloads import PayloadLimitCodec, data_converter

pytestmark = pytest.mark.unit

# Doc 10, 5.1: workflow inputs and outputs stay under ~100 KB. The codec is the one place every
# payload passes, client and worker side (ADR-035).
TIMEOUTS = ActivityTimeouts(attempt_seconds=600, total_seconds=3600)


def payload(size: int) -> Payload:
    return Payload(metadata={"encoding": b"json/plain"}, data=b"x" * size)


async def test_payloads_within_the_limit_pass_unchanged() -> None:
    small = payload(10)
    codec = PayloadLimitCodec(small.ByteSize())
    assert await codec.encode([small]) == [small]


async def test_payload_over_the_limit_fails_without_retry() -> None:
    big = payload(200)
    codec = PayloadLimitCodec(big.ByteSize() - 1)
    with pytest.raises(ApplicationError) as raised:
        await codec.encode([payload(1), big])
    assert (raised.value.type, raised.value.non_retryable) == ("PAYLOAD_TOO_LARGE", True)
    assert str(big.ByteSize()) in raised.value.message
    assert "xxxx" not in raised.value.message


async def test_decoding_leaves_payloads_as_they_are() -> None:
    big = payload(500)
    assert await PayloadLimitCodec(1).decode([big]) == [big]


async def test_converter_round_trips_contract_models_and_holds_the_limit() -> None:
    run = RunInput(
        tenant="contoso-poc",
        run_id="run_0007",
        scopes=({"project": "a"},),
        timeouts=TIMEOUTS,
        started_by="user:starter-1",
        roles=RoleGrants(approver=("user:approver-1",)),
        reminder_seconds=60,
    )
    converter = data_converter(10_000)
    (encoded,) = await converter.encode([run])
    assert await converter.decode([encoded], [RunInput]) == [run]
    many = run.model_copy(update={"scopes": tuple({"project": f"p{n}"} for n in range(1000))})
    with pytest.raises(ApplicationError, match="10000 byte limit"):
        await converter.encode([many])


def test_limit_must_be_positive() -> None:
    with pytest.raises(ValueError, match="max_bytes"):
        PayloadLimitCodec(0)
