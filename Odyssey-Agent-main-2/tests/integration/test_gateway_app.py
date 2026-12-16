import asyncio
import os
import signal
import socket
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx2
import pytest
from gateway_fakes import caller, token
from gateway_stack import SERVICE, stack_environ, use_local_object_store, write_profile
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp_helpers import connected
from object_store_helpers import s3_client, scratch_bucket
from postgres_helpers import scratch_database
from psycopg_pool import AsyncConnectionPool, PoolTimeout
from redis.exceptions import ConnectionError as RedisConnectionError
from urmp_contracts.envelopes import Role, tool_allowlist_hash
from urmp_contracts.errors import ConfigError
from urmp_contracts.settings import load_settings
from urmp_contracts.skill_pack import load_skill_pack
from urmp_gateway.app import gateway_from_settings
from urmp_gateway.storage.ledger import PostgresLedger
from urmp_gateway.toolboxes import GATEWAY_TOOLS

pytestmark = pytest.mark.integration
# A service caller holds the read role, so it is listed the read tools only.
# A service sees every read tool but the rule sandbox's, which only a sandbox principal may call.
READ_TOOLS = {s.name for s in GATEWAY_TOOLS if s.role is Role.READ and not s.sandbox_only}


@pytest.fixture
def dsn() -> Iterator[str]:
    with scratch_database() as conninfo:
        yield conninfo


@pytest.fixture
def bucket(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    use_local_object_store(monkeypatch)
    with scratch_bucket(s3_client()) as name:
        yield name


async def test_gateway_from_the_profile_serves_its_tools(
    tmp_path: Path, dsn: str, bucket: str
) -> None:
    env = stack_environ(dsn)
    settings = load_settings(write_profile(tmp_path / "profile.yaml", bucket), env)
    async with (
        gateway_from_settings(settings, env) as gw,
        connected(gw, token(SERVICE)) as session,
    ):
        listed = await session.list_tools()
    assert {t.name for t in listed.tools} == READ_TOOLS


# Before 3.3 the gateway started with no skills and refused every agent (ADR-024).
async def test_agents_see_the_read_tools_of_their_skill_in_the_pack(
    tmp_path: Path, dsn: str, bucket: str
) -> None:
    env = stack_environ(dsn)
    settings = load_settings(write_profile(tmp_path / "profile.yaml", bucket), env)
    pack = load_skill_pack(settings.skills.path)
    assert pack.skills
    for ref, skill in pack.skills.items():
        grants = skill.tools.read_grants() if skill.tools is not None else {}
        agent = caller(skill=ref, tool_allowlist_hash=tool_allowlist_hash(grants))
        async with (
            gateway_from_settings(settings, env) as gw,
            connected(gw, token(agent)) as session,
        ):
            listed = await session.list_tools()
        assert {t.name for t in listed.tools} == set(grants), ref


async def test_calls_are_recorded_in_the_postgres_ledger(
    tmp_path: Path, dsn: str, bucket: str
) -> None:
    env = stack_environ(dsn)
    settings = load_settings(write_profile(tmp_path / "profile.yaml", bucket), env)
    async with (
        gateway_from_settings(settings, env) as gw,
        connected(gw, token(SERVICE)) as session,
    ):
        result = await session.call_tool("ado.git.list_repos", {"project": "a/b"})
    assert result.structured_content["error"]["code"] == "SCHEMA_INVALID"
    async with AsyncConnectionPool(dsn) as pool:
        (row,) = await PostgresLedger(pool).read()
    assert (row.entry.tool, row.entry.outcome) == ("ado.git.list_repos", "error:SCHEMA_INVALID")
    assert str(row.ledger_id) == result.structured_content["ledger_id"]


async def test_missing_artifact_bucket_stops_startup(tmp_path: Path, dsn: str, bucket: str) -> None:
    env = stack_environ(dsn)
    settings = load_settings(write_profile(tmp_path / "profile.yaml", f"{bucket}-missing"), env)
    with pytest.raises(ConfigError, match="artifact bucket"):
        async with gateway_from_settings(settings, env):
            pass


async def test_unreachable_postgres_stops_startup(tmp_path: Path, dsn: str, bucket: str) -> None:
    env = {**stack_environ(dsn), "URMP_PG_DSN": "host=127.0.0.1 port=1 dbname=x connect_timeout=1"}
    settings = load_settings(write_profile(tmp_path / "profile.yaml", bucket), env)
    with pytest.raises(PoolTimeout):
        async with gateway_from_settings(settings, env):
            pass


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        return port


async def wait_for(port: int, process: subprocess.Popen[bytes]) -> None:
    for _ in range(100):
        if process.poll() is not None:
            raise AssertionError(f"gateway exited with {process.returncode}")
        with socket.socket() as probe:
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                return
        await asyncio.sleep(0.1)
    raise AssertionError("gateway did not start listening")


async def test_serve_command_answers_mcp_over_tcp(tmp_path: Path, dsn: str, bucket: str) -> None:
    port = free_port()

    def listen_on_port(raw: dict[str, Any]) -> None:
        raw["gateway"]["url"] = f"http://127.0.0.1:{port}/mcp"

    path = write_profile(tmp_path / "serve.yaml", bucket, listen_on_port)
    command = [sys.executable, "-m", "urmp_gateway.cli", "serve", "--profile", str(path)]
    env = {**os.environ, **stack_environ(dsn)}
    process = subprocess.Popen(command, env=env, stderr=subprocess.PIPE)  # noqa: S603
    try:
        await wait_for(port, process)
        url = f"http://127.0.0.1:{port}/mcp"
        headers = {"Authorization": f"Bearer {token(SERVICE)}"}
        async with (
            httpx2.AsyncClient(headers=headers) as http,
            Client(streamable_http_client(url, http_client=http)) as session,
        ):
            listed = await session.list_tools()
        async with httpx2.AsyncClient() as anonymous:
            unauthenticated = await anonymous.post(url, json={})
    finally:
        process.send_signal(signal.SIGTERM)
        _, log = process.communicate(timeout=20)
    assert {t.name for t in listed.tools} == READ_TOOLS
    assert unauthenticated.status_code == 401
    # uvicorn shuts down, then re-raises SIGTERM so supervisors see why it stopped.
    assert process.returncode == -signal.SIGTERM
    assert b"Application shutdown complete" in log


async def test_unreachable_redis_stops_startup(tmp_path: Path, dsn: str, bucket: str) -> None:
    env = {**stack_environ(dsn), "URMP_REDIS_URL": "redis://127.0.0.1:1/0"}
    settings = load_settings(write_profile(tmp_path / "profile.yaml", bucket), env)
    with pytest.raises(RedisConnectionError):
        async with gateway_from_settings(settings, env):
            pass
