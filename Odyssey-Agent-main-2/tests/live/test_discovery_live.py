import asyncio
import json
import os
import secrets
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from extraction_rig import PACK
from gateway_fakes import SIGNING_KEY
from gateway_stack import (
    GITHUB_ENV_FILE,
    github_target,
    stack_environ,
    target_org,
    use_local_object_store,
    write_profile,
)
from mcp_helpers import asgi_transport
from object_store_helpers import s3_client, scratch_bucket
from postgres_helpers import scratch_database
from psycopg import AsyncConnection
from record_ado_fixtures import read_env
from urmp_contracts.human import AnswerDecision
from urmp_contracts.settings import load_settings
from urmp_control.temporal.worker import (
    connect_temporal,
    control_worker,
    discovery_run_input,
    start_discovery,
)
from urmp_control.temporal.workflows import (
    ACCEPT,
    DOMAIN_DECISION,
    EXCLUDE,
    FOUNDATION_DECISION,
    SKIP,
    TOPOLOGY_DECISION,
    DiscoverPlanOrg,
)
from urmp_gateway.app import gateway_from_settings

# WF1 discovery on the seeded org (ADR-035): the control worker and the whole gateway, both
# built from one profile, on the local stack and Temporal. Only GETs reach ADO and GitHub.
# Scopes are the golden inventory's projects, compared with what discovery stored; the golden
# file is read at run time and never copied. Provider resolution runs first (ADR-040): the POC
# accepts each hard stop it finds, through the decision, as an approver. The topology follows
# (ADR-041): the Topology Agent runs on the profile's Gemini model and the human takes every
# suggestion, as doc 10 6.2 does (topology A, the empty project excluded). A project the golden
# inventory shows empty (no branch, pipeline or work item) must be suggested for exclusion, and
# an excluded project is not discovered.
ENV_FILE = os.environ.get("URMP_LIVE_ADO_ENV", "")
GOLDEN_FILE = os.environ.get("URMP_LIVE_GOLDEN", "")
pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        not (ENV_FILE and GOLDEN_FILE and GITHUB_ENV_FILE and os.environ.get("GEMINI_API_KEY")),
        reason="set URMP_LIVE_ADO_ENV, URMP_LIVE_GOLDEN, URMP_LIVE_GITHUB_ENV and GEMINI_API_KEY",
    ),
]

APPROVER = "user:live-approver"
PRIVATE_PEM = SIGNING_KEY.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode(
    "ascii"
)


async def test_discovery_stores_every_seeded_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = read_env(Path(ENV_FILE))
    org = seed["ORG_NAME"]
    golden: dict[str, Any] = json.loads(Path(GOLDEN_FILE).read_text("utf-8"))["projects"]
    queue = f"urmp-live-{secrets.token_hex(6)}"
    github_org, github_env = github_target(Path(GITHUB_ENV_FILE))

    def seeded_org(raw: dict[str, Any]) -> None:
        raw["source"]["org_url"] = f"https://dev.azure.com/{org}"
        raw["gateway"]["allowed_scopes"]["ado_orgs"] = [org]
        raw["skills"]["path"] = str(PACK.root)
        raw["temporal"]["control_queue"] = queue
        raw["control"]["roles"]["approver"] = [APPROVER]
        target_org(raw, github_org)

    use_local_object_store(monkeypatch)
    with scratch_database() as dsn, scratch_bucket(s3_client()) as bucket:
        env = {
            **stack_environ(dsn),
            "URMP_ADO_PAT": seed["AZURE_DEVOPS_EXT_PAT"],
            "URMP_CALLER_TOKEN_PRIVATE_KEY": PRIVATE_PEM,
            "GEMINI_API_KEY": os.environ["GEMINI_API_KEY"],
            **github_env,
        }
        settings = load_settings(write_profile(tmp_path / "p.yaml", bucket, seeded_org), env)
        async with (
            gateway_from_settings(settings, env) as gw,
            asgi_transport(gw) as transport,
            control_worker(settings, env, gateway_transport=transport),
        ):
            client = await connect_temporal(settings)
            run_id = f"run_live{secrets.token_hex(4)}"
            run = discovery_run_input(settings, run_id, started_by="user:live-test")
            handle = await start_discovery(client, queue, run)
            accepted = await answer_until_discovery(handle, run.timeouts.attempt_seconds)
            result = await handle.result()
        async with await AsyncConnection.connect(dsn) as conn:
            cursor = await conn.execute("SELECT record FROM control.entities")
            records = [row[0] for row in await cursor.fetchall()]
            cursor = await conn.execute("SELECT source, status FROM control.runs")
            runs = await cursor.fetchall()
            cursor = await conn.execute(
                "SELECT output FROM control.agent_outputs WHERE agent = 'topology_agent'"
            )
            ((question,),) = await cursor.fetchall()
    empty = {name for name, data in golden.items() if is_empty(data)}
    suggested = {
        e["project"] for e in question["proposal"]["exceptions"] if e["suggest"] == EXCLUDE
    }
    assert empty <= suggested
    discovered = set(golden) - suggested
    assert (result.status, result.failures, result.domains[0].sets) == (
        "completed",
        0,
        len(discovered),
    )
    assert result.domains[0].by_source == {"extractor": len(discovered)}
    for project in discovered:
        names = {r["name"] for r in records if r["project"] == project}
        assert {r["name"] for r in golden[project]["repos"]} <= names, project
    assert not {r["project"] for r in records} & suggested
    assert result.records == len(records)
    assert runs == [(f"azure-devops:{org}", "completed")]
    assert result.providers is not None
    assert (result.providers.source.flavor, result.providers.target.flavor) == ("cloud", "ghec")
    hard_stops = {f"dec:constraint:{c.id}" for c in result.providers.hard_stops()}
    assert accepted == hard_stops
    assert {(a.key, a.choice, a.by) for a in result.answers if a.key in hard_stops} == {
        (key, ACCEPT, APPROVER) for key in hard_stops
    }
    # The real model proposed; the human took its topology and every suggestion.
    assert question["source"] == "agent", question["reason"]
    assert result.topology is not None
    assert result.topology.topology == question["proposal"]["recommended"]
    assert {p.name for p in result.topology.excluded} == suggested
    assert {p["name"] for p in question["projects"]} == set(golden)


def is_empty(project: dict[str, Any]) -> bool:
    has_branch = any(repo["branches"] for repo in project["repos"])
    return not (has_branch or project["pipelines"] or project["work_items"])


# Accepts each hard stop, takes every topology default (the recommendation, then each
# project's suggestion), skips the foundation and takes the org plan's defaults (the proposed
# hierarchy, every proposed skip kept), until the run starts discovering. Returns the hard
# stops accepted. A model call may wait out the provider's rate limit, so the wait is one
# activity attempt long.
async def answer_until_discovery(handle: Any, seconds: int) -> set[str]:
    accepted: set[str] = set()
    for _ in range(seconds * 10):
        progress = await handle.query(DiscoverPlanOrg.progress)
        if progress.domains:
            return accepted
        for decision in await handle.query(DiscoverPlanOrg.pending_decisions):
            org_plan = decision.id.startswith((TOPOLOGY_DECISION, DOMAIN_DECISION))
            if org_plan and decision.default is not None:
                choice = decision.default
            elif decision.id == FOUNDATION_DECISION:
                # Discovery writes nothing; test_foundation_live applies the foundation.
                choice = SKIP
            else:
                choice = ACCEPT
                accepted.add(decision.id)
            update = AnswerDecision(decision_id=decision.id, choice=choice, by=APPROVER)
            await handle.execute_update(DiscoverPlanOrg.answer_decision, update)
        await asyncio.sleep(0.1)
    raise AssertionError("the run did not get past provider resolution and topology")
