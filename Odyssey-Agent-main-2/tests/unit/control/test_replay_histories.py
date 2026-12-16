import base64
import json
import re
from pathlib import Path
from typing import Any

import pytest
from replay_histories import (
    HISTORIES,
    SCRUBBED,
    STICKY,
    STICKY_NAME,
    load,
    recorded,
    scrub,
    workflow_type,
)
from temporalio.worker import Replayer
from urmp_contracts.settings import TemporalSettings
from urmp_control.temporal.payloads import data_converter
from urmp_control.temporal.worker import WORKFLOWS

# Doc 10, 5.5 (ADR-039): the current workflow code replays every recorded history, so a
# refactor cannot break a run that is in flight. A change that would not replay goes behind
# workflow.patched. No server is needed: the replayer runs the workflow code alone.
pytestmark = pytest.mark.unit

PATHS = recorded()
LIMIT = TemporalSettings.model_fields["max_payload_bytes"].default


@pytest.mark.parametrize("path", PATHS, ids=[str(p.relative_to(HISTORIES)) for p in PATHS])
async def test_recorded_history_replays_on_the_current_code(path: Path) -> None:
    replayer = Replayer(workflows=WORKFLOWS, data_converter=data_converter(LIMIT))
    await replayer.replay_workflow(load(path))


# The replayer refuses a history whose type it does not know; this is the other way round.
def test_every_workflow_type_has_a_recorded_history() -> None:
    assert len({workflow_type(load(p)) for p in PATHS}) == len(WORKFLOWS)


LOCAL_PATH = re.compile(r"/Users/|/home/|[A-Za-z]:\\")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[A-Za-z]{2,}")
PID_AT_HOST = re.compile(r"\b\d+@[\w.-]+")


def texts(value: Any, key: str = "") -> list[tuple[str, str]]:
    if isinstance(value, dict):
        return [t for k, v in value.items() for t in texts(v, k)]
    if isinstance(value, list):
        return [t for v in value for t in texts(v, key)]
    if isinstance(value, str):
        decoded = base64.b64decode(value).decode("utf-8", "replace") if key == "data" else value
        return [(key, decoded)]
    return []


# Histories are committed: no host, local path, stack trace or address of anyone in them.
@pytest.mark.parametrize("path", PATHS, ids=[str(p.relative_to(HISTORIES)) for p in PATHS])
def test_recorded_history_holds_no_host_path_or_address(path: Path) -> None:
    found = texts(json.loads(path.read_text("utf-8")))
    assert {(k, v) for k, v in found if k in SCRUBBED} <= set(SCRUBBED.items())
    leaks = (LOCAL_PATH, EMAIL, PID_AT_HOST)
    assert [v for _, v in found if any(p.search(v) for p in leaks)] == []


def test_scrub_blanks_identity_stack_traces_and_sticky_queue_names() -> None:
    event = {
        "identity": "4242@laptop",
        "failure": {"message": "boom", "stackTrace": "File /home/x/a.py"},
        "queues": [
            {"name": "4242@laptop-abc", "kind": STICKY, "normalName": "urmp-test-q"},
            {"name": "urmp-test-q", "kind": "TASK_QUEUE_KIND_NORMAL"},
        ],
    }
    assert scrub(event) == {
        "identity": SCRUBBED["identity"],
        "failure": {"message": "boom", "stackTrace": ""},
        "queues": [
            {"name": STICKY_NAME, "kind": STICKY, "normalName": "urmp-test-q"},
            {"name": "urmp-test-q", "kind": "TASK_QUEUE_KIND_NORMAL"},
        ],
    }
