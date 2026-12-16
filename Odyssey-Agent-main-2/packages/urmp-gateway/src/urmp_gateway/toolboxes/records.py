from collections.abc import Mapping

from pydantic import JsonValue, ValidationError
from urmp_contracts.base import ContractModel
from urmp_contracts.envelopes import ToolErrorCode
from urmp_contracts.errors import describe_validation_error

from urmp_gateway.errors import GatewayError

# Turning provider JSON into tool outputs (ADR-020). Each tool picks the fields it returns by
# name, so a field the provider adds is ignored, while a field it drops or retypes fails the
# call as UNREADABLE instead of passing on a half-filled record.


def unreadable(what: str, problem: str) -> GatewayError:
    return GatewayError(ToolErrorCode.UNREADABLE, f"{what}: {problem}")


def json_object(value: JsonValue, what: str) -> dict[str, JsonValue]:
    if not isinstance(value, dict):
        raise unreadable(what, "expected a json object")
    return value


def provider_record[M: ContractModel](
    model: type[M], fields: Mapping[str, JsonValue], what: str
) -> M:
    try:
        return model.model_validate(dict(fields))
    except ValidationError as error:
        # Field paths and rules only: the values are provider data.
        raise unreadable(what, describe_validation_error(error)) from None
