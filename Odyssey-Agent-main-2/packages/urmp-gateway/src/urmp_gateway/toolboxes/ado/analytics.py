from collections import Counter
from datetime import UTC, date, datetime

from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import Role
from urmp_contracts.tools.ado import PipelineRunHours, PipelineRunsArgs, RunHour

from urmp_gateway.pipeline.scope import Scope
from urmp_gateway.registry import ToolContext, tool
from urmp_gateway.toolboxes.ado.base import segment
from urmp_gateway.toolboxes.ado.wit import ANALYTICS
from urmp_gateway.toolboxes.records import json_object, unreadable

# Pipeline runs through Analytics OData (doc 10, 10.2; ADR-058). Analytics cannot group by hour
# of day, so the tool reads each run's start and counts them; only the counts leave the gateway.
SELECT = "PipelineRunId,StartedDate,CompletedDate"


def runs_scope(args: PipelineRunsArgs) -> Scope:
    return Scope(provider="ado", project=args.project)


def _hour(run: dict[str, JsonValue], path: str) -> tuple[int, int]:
    stamp = run.get("StartedDate") or run.get("CompletedDate")
    if not isinstance(stamp, str):
        raise unreadable(path, "a run has neither StartedDate nor CompletedDate")
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        raise unreadable(path, "a run date is not ISO 8601") from None
    return moment.weekday(), moment.hour


def runs_params(since: date) -> dict[str, str]:
    return {"$select": SELECT, "$filter": f"CompletedDate ge {since.isoformat()}T00:00:00Z"}


async def pipeline_runs_fn(ctx: ToolContext, args: PipelineRunsArgs) -> PipelineRunHours:
    path = f"/{segment(args.project)}/_odata/v4.0-preview/PipelineRuns"
    params = runs_params(args.since)
    counts: Counter[tuple[int, int]] = Counter()
    async for page in ctx.ado.pages(path, host=ANALYTICS, params=params):
        value = json_object(page.json(), path).get("value")
        if not isinstance(value, list):
            raise unreadable(path, "expected a value array")
        counts.update(_hour(json_object(run, path), path) for run in value)
    hours = tuple(RunHour(weekday=w, hour=h, runs=n) for (w, h), n in sorted(counts.items()))
    return PipelineRunHours(
        project=args.project, since=args.since, runs=sum(counts.values()), hours=hours
    )


pipeline_runs = tool(
    name="ado.analytics.pipeline_runs",
    description="Counts a project's pipeline runs completed since a date, per weekday and hour "
    "in UTC, through Analytics.",
    domain=Domain.CICD,
    role=Role.READ,
    input_model=PipelineRunsArgs,
    output_model=PipelineRunHours,
    endpoint_class="ado.analytics",
    scope=runs_scope,
)(pipeline_runs_fn)
