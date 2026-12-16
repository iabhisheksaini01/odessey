from pydantic import JsonValue, ValidationError
from urmp_contracts.envelopes import ArtifactHandle, CallerContext, Role, ToolError
from urmp_contracts.errors import GatewayRefusedError

from urmp_control.extraction import ToolRefusedError
from urmp_control.gateway_client import ToolCaller, raise_if_retryable
from urmp_control.storage.artifacts import Artifacts

# The target snapshot's reads (doc 10, 9.1; ADR-055), made by a service principal: no model sees
# what they return. Each read tool takes the organization alone and returns every object of one
# kind, inline or, past the gateway's limits, in an artifact.
SNAPSHOT_READER = "service:target-snapshot"


def snapshot_reader(tenant: str, run_id: str) -> CallerContext:
    return CallerContext(
        run_id=run_id, tenant=tenant, principal=SNAPSHOT_READER, role=Role.READ, skill=None,
        tool_allowlist_hash=None,
    )  # fmt: skip


# A refusal fails the snapshot: an organization that could not be read is not an empty one.
async def read_items(
    tools: ToolCaller, artifacts: Artifacts, tool: str, org: str
) -> list[dict[str, JsonValue]]:
    body = await tools.call(tool, {"org": org})
    raise_if_retryable(tool, body)
    if body.get("status") == "error":
        raise ToolRefusedError(tool, ToolError.model_validate(body.get("error")))
    data = body.get("data")
    if isinstance(data, dict):
        items = data.get("items")
        if isinstance(items, list) and all(isinstance(item, dict) for item in items):
            return [item for item in items if isinstance(item, dict)]
        raise GatewayRefusedError(f"{tool} returned no list of items")
    try:
        handle = ArtifactHandle.model_validate(body.get("artifact"))
    except ValidationError:
        raise GatewayRefusedError(f"{tool} returned neither items nor an artifact") from None
    return list(await artifacts.rows(handle.artifact))
