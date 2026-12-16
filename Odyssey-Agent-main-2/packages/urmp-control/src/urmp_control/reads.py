from pydantic import ValidationError
from urmp_contracts.base import ContractModel
from urmp_contracts.envelopes import ToolError
from urmp_contracts.errors import GatewayRefusedError

from urmp_control.extraction import ToolRefusedError
from urmp_control.gateway_client import ToolCaller, raise_if_retryable
from urmp_control.llm.types import JsonObject


# One gateway read whose inline data is the tool's output model. A refusal keeps the gateway's
# code (ADR-036); a retryable error is raised for the activity's retry.
async def read_data[M: ContractModel](
    tools: ToolCaller, name: str, arguments: JsonObject, model: type[M]
) -> M:
    body = await tools.call(name, arguments)
    raise_if_retryable(name, body)
    if body.get("status") == "error":
        raise ToolRefusedError(name, ToolError.model_validate(body.get("error")))
    data = body.get("data")
    if data is None:
        raise GatewayRefusedError(f"{name} returned no inline data")
    try:
        return model.model_validate(data)
    except ValidationError:
        raise GatewayRefusedError(f"{name} returned data that breaks its contract") from None
