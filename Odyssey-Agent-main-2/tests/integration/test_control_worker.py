import secrets
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from discovery_fakes import expected_by_domain
from discovery_rig import ACCEPTED, decide_topology, discovery_gateway, settle
from extraction_rig import PACK, REPO_SKILL
from gateway_fakes import SIGNING_KEY
from gateway_stack import EXAMPLE, use_local_object_store
from mcp_helpers import asgi_transport
from object_store_helpers import s3_client, scratch_bucket
from postgres_helpers import scratch_database
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool
from urmp_contracts.errors import ConfigError, SecretNotFoundError
from urmp_contracts.settings import load_settings
from urmp_control.storage.runs import PostgresRunStore
from urmp_control.temporal.worker import (
    connect_temporal,
    control_worker,
    discovery_run_input,
    start_discovery,
)

# The control worker built from a profile, as `urmp-control worker` builds it (ADR-035): its
# secrets from the environment, its migrations and checkpoint tables, Temporal from the
# profile. Only the gateway is served in process, on the seeded org's recordings.
pytestmark = pytest.mark.integration

PRIVATE_PEM = SIGNING_KEY.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode(
    "ascii"
)
assert REPO_SKILL.evals is not None
CASES = REPO_SKILL.evals.cases


# The profile routes the Topology Agent to Gemini, which this test does not reach: the provider
# refuses the request, so the run goes on with the catalog fallback (doc 10, 6.2; ADR-041).
def refusing_gemini(request: httpx.Request) -> httpx.Response:
    assert request.url.host == "generativelanguage.googleapis.com"
    error = {"code": 400, "status": "INVALID_ARGUMENT", "message": "refused by the test"}
    return httpx.Response(400, json={"error": error})


# A run that never asks fails the test instead of hanging it.
RESULT_SECONDS = 180


def profile(tmp_path: Path, queue: str, bucket: str | None = None) -> Path:
    raw: dict[str, Any] = yaml.safe_load(EXAMPLE.read_text("utf-8"))
    if bucket is not None:
        raw["storage"]["s3_bucket"] = bucket
    raw["skills"]["path"] = str(PACK.root)
    raw["temporal"]["control_queue"] = queue
    raw["control"]["accepted_constraints"] = list(ACCEPTED)
    path = tmp_path / "profile.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return path


# The worker writes the access matrix (ADR-054) with the standard AWS credential chain.
async def test_worker_from_the_profile_runs_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = f"urmp-test-{secrets.token_hex(6)}"
    use_local_object_store(monkeypatch)
    s3 = s3_client()
    with scratch_database() as dsn, scratch_bucket(s3) as bucket:
        env = {
            "URMP_PG_DSN": dsn,
            "URMP_CALLER_TOKEN_PRIVATE_KEY": PRIVATE_PEM,
            "GEMINI_API_KEY": "fixture-key",
        }
        settings = load_settings(profile(tmp_path, queue, bucket), env)
        async with (
            asgi_transport(discovery_gateway(PACK)) as transport,
            control_worker(
                settings,
                env,
                gateway_transport=transport,
                llm_transport=httpx.MockTransport(refusing_gemini),
            ),
        ):
            client = await connect_temporal(settings)
            run_id = f"run_{secrets.token_hex(6)}"
            run = discovery_run_input(settings, run_id, started_by="user:starter-1")
            handle = await start_discovery(client, queue, run)
            async with AsyncConnectionPool(dsn, min_size=1, max_size=1) as pool:
                approver = settings.control.roles.approver[0]
                question = await decide_topology(handle, PostgresRunStore(pool), run, by=approver)
            # The seeded status policy is an unknown (ADR-050); with Gemini refused, the
            # investigator falls back to unclear, whose default is reject.
            result, asked = await settle(handle, by=approver, seconds=RESULT_SECONDS)
            (unknown,) = [d for d in asked if d.id.startswith("dec:unknown:")]
        assert question.source == "fallback"
        assert question.reason is not None
        assert "INVALID_ARGUMENT" in question.reason
        # The worker loads the whole pack from the profile, so every domain with a skill runs.
        assert result.tenant == settings.tenant
        assert {d.domain: (d.sets, d.records) for d in result.domains} == expected_by_domain()
        assert all(d.failures == () for d in result.domains)
        assert run.timeouts.attempt_seconds == settings.temporal.activity_attempt_seconds
        assert (run.roles, run.reminder_seconds, run.accepted_constraints) == (
            settings.control.roles,
            settings.control.reminder_seconds,
            ACCEPTED,
        )
        (investigated,) = result.unknowns
        assert (investigated.source, investigated.finding.classification) == ("fallback", "unclear")
        assert unknown.default == "reject"
        assert result.access is not None
        assert result.access.matrix is not None
        assert result.access.matrix.bucket == bucket
        s3.head_object(Bucket=bucket, Key=result.access.matrix.key)
        assert result.providers is not None
        assert result.providers.target.emu is settings.target.emu
        async with await AsyncConnection.connect(dsn) as conn:
            cursor = await conn.execute(
                "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'control'"
                " AND table_name IN ('entities', 'entity_sets', 'llm_calls', 'checkpoints',"
                " 'notifications', 'runs', 'agent_outputs')"
            )
            assert await cursor.fetchone() == (7,)
            cursor = await conn.execute("SELECT source, target FROM control.runs")
            assert await cursor.fetchall() == [
                (
                    f"{settings.source.provider}:{settings.source.org}",
                    f"{settings.target.provider}:{settings.target.org}",
                )
            ]


async def test_missing_signing_key_stops_startup(tmp_path: Path) -> None:
    with scratch_database() as dsn:
        env = {"URMP_PG_DSN": dsn}
        settings = load_settings(profile(tmp_path, "unused"), env)
        with pytest.raises(SecretNotFoundError, match="URMP_CALLER_TOKEN_PRIVATE_KEY"):
            async with control_worker(settings, env):
                pass


async def test_signing_key_that_is_not_a_key_stops_startup(tmp_path: Path) -> None:
    with scratch_database() as dsn:
        env = {"URMP_PG_DSN": dsn, "URMP_CALLER_TOKEN_PRIVATE_KEY": "not-a-key"}
        settings = load_settings(profile(tmp_path, "unused"), env)
        with pytest.raises(ConfigError, match="PEM private key"):
            async with control_worker(settings, env):
                pass
