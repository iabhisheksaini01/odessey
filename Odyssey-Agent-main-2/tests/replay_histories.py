import json
from pathlib import Path
from typing import Any

from repo_layout import REPO_ROOT
from temporalio.client import Client, WorkflowHistory

# Recorded workflow histories (doc 10, 5.5; ADR-039): tests/replay/histories/{set}/{scenario}/
# {workflow id}.json. A set is recorded once from the code of its day and never edited, so the
# current code must still replay what runs started on that code did.
HISTORIES = REPO_ROOT / "tests" / "replay" / "histories"
# Temporal stores the worker's pid@host on events and in its sticky queue's name, and each
# failure's stack trace, with local paths. Replay reads none of them, and none belongs in the repo.
SCRUBBED = {"identity": "urmp-test", "stackTrace": ""}
STICKY = "TASK_QUEUE_KIND_STICKY"
STICKY_NAME = "urmp-test-sticky"


def recorded() -> list[Path]:
    return sorted(HISTORIES.rglob("*.json"))


def load(path: Path) -> WorkflowHistory:
    return WorkflowHistory.from_json(path.stem, path.read_text("utf-8"))


def workflow_type(history: WorkflowHistory) -> str:
    started = history.events[0].workflow_execution_started_event_attributes
    return started.workflow_type.name


# A run and the children it started, each in its own file.
async def save(client: Client, workflow_id: str, folder: Path) -> list[Path]:
    folder.mkdir(parents=True)
    pending = [workflow_id]
    written = []
    while pending:
        current = pending.pop(0)
        history = await client.get_workflow_handle(current).fetch_history()
        pending += [
            event.start_child_workflow_execution_initiated_event_attributes.workflow_id
            for event in history.events
            if event.HasField("start_child_workflow_execution_initiated_event_attributes")
        ]
        path = folder / f"{current}.json"
        path.write_text(json.dumps(scrub(history.to_json_dict()), indent=2) + "\n", "utf-8")
        written.append(path)
    return written


def scrub(value: Any) -> Any:
    if isinstance(value, dict):
        if value.get("kind") == STICKY:
            return {**value, "name": STICKY_NAME}
        return {k: SCRUBBED[k] if k in SCRUBBED else scrub(v) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub(v) for v in value]
    return value
