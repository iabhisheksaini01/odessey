import dataclasses
from collections.abc import Sequence

from temporalio.api.common.v1 import Payload
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.converter import DataConverter, PayloadCodec
from urmp_contracts.errors import PayloadTooLargeError

from urmp_control.temporal.errors import control_error

# The payload rule (doc 10, 5.1; ADR-035). Every workflow and activity input and output, on the
# client and on the worker, passes this codec. An oversized activity result fails the activity
# without retry; an oversized workflow input is refused before it is sent; an oversized result
# of workflow code fails its workflow task, which Temporal retries until the code is fixed.


class PayloadLimitCodec(PayloadCodec):
    def __init__(self, max_bytes: int) -> None:
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        self.max_bytes = max_bytes

    async def encode(self, payloads: Sequence[Payload]) -> list[Payload]:
        for payload in payloads:
            size = payload.ByteSize()
            if size > self.max_bytes:
                # Sizes only: the payload itself may hold source data. The error is final, so
                # the attempt does not matter.
                error = PayloadTooLargeError(
                    f"payload of {size} bytes is over the {self.max_bytes} byte limit"
                )
                raise control_error(error, attempt=1)
        return list(payloads)

    async def decode(self, payloads: Sequence[Payload]) -> list[Payload]:
        return list(payloads)


def data_converter(max_bytes: int) -> DataConverter:
    return dataclasses.replace(pydantic_data_converter, payload_codec=PayloadLimitCodec(max_bytes))
