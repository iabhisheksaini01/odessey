import logging
from collections.abc import Sequence

from pydantic import JsonValue
from urmp_contracts.envelopes import CallerContext, Role

from urmp_control.discovery import Candidate
from urmp_control.engines.extraction_modes import artifact_count, probe_count
from urmp_control.engines.mapping.engine import render
from urmp_control.gateway_client import ToolCaller, raise_if_retryable

# The volume probes of doc 10, 7.1 (ADR-044): one read per candidate whose skill declares a
# probe, as a service caller, so the domain supervisor and the volume rule see a count. A probe
# the gateway refuses leaves the count unknown, and the extraction reports the refusal itself;
# a retryable error is the activity's to retry.
MODE_PROBE = "service:mode-probe"

logger = logging.getLogger(__name__)


def probe_caller(tenant: str, run_id: str) -> CallerContext:
    return CallerContext(run_id=run_id, tenant=tenant, principal=MODE_PROBE, role=Role.READ)


async def _count(tools: ToolCaller, candidate: Candidate) -> int | None:
    volume = candidate.skill.front_matter.volume
    if volume is None:
        return None
    task: dict[str, JsonValue] = dict(candidate.scope)
    args = {name: render(value, task, {}) for name, value in volume.probe.args.items()}
    body = await tools.call(volume.probe.tool, args)
    raise_if_retryable(volume.probe.tool, body)
    if body.get("status") == "error":
        logger.warning(
            "volume probe refused invocation_id=%s tool=%s",
            candidate.invocation_id,
            volume.probe.tool,
        )
        return None
    data = body.get("data")
    if data is not None:
        return probe_count(volume, data)
    return artifact_count(volume, body.get("artifact"))


async def probe_counts(tools: ToolCaller, candidates: Sequence[Candidate]) -> dict[str, int | None]:
    return {c.invocation_id: await _count(tools, c) for c in candidates}
