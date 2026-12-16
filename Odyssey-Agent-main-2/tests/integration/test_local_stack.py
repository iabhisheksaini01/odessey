import json
import secrets
import shutil
import socket
import subprocess
import time
from http.client import HTTPConnection

import pytest
from local_stack import COMPOSE_FILE, ENV_FILE, read_env_file

pytestmark = pytest.mark.integration

HOST = "127.0.0.1"
TEMPORAL_NAMESPACE = "urmp"
TRACE_WAIT_SECONDS = 20.0


def http_get(port: int, path: str) -> tuple[int, bytes]:
    connection = HTTPConnection(HOST, port, timeout=5)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def http_post_json(port: int, path: str, body: object) -> int:
    connection = HTTPConnection(HOST, port, timeout=5)
    try:
        payload = json.dumps(body)
        connection.request("POST", path, payload, {"Content-Type": "application/json"})
        response = connection.getresponse()
        response.read()
        return response.status
    finally:
        connection.close()


def redis_command(password: str, *parts: str) -> bytes:
    def encode(args: tuple[str, ...]) -> bytes:
        chunks = [f"*{len(args)}\r\n".encode()]
        for arg in args:
            raw = arg.encode()
            chunks.append(f"${len(raw)}\r\n".encode() + raw + b"\r\n")
        return b"".join(chunks)

    with socket.create_connection((HOST, 6379), timeout=5) as sock:
        sock.sendall(encode(("AUTH", password)))
        sock.recv(64)
        sock.sendall(encode(parts))
        return sock.recv(64)


def psql(database: str, user: str, sql: str) -> str:
    docker = shutil.which("docker")
    assert docker, "docker CLI not found on PATH"
    result = subprocess.run(  # noqa: S603  fixed argument list, no shell
        [
            docker,
            "compose",
            "-f",
            str(COMPOSE_FILE),
            "exec",
            "-T",
            "postgres",
            "psql",
            "-U",
            user,
            "-d",
            database,
            "-tAc",
            sql,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def otlp_span(service_name: str) -> dict[str, object]:
    now_ns = time.time_ns()
    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [
                        {"key": "service.name", "value": {"stringValue": service_name}},
                    ]
                },
                "scopeSpans": [
                    {
                        "spans": [
                            {
                                "traceId": secrets.token_hex(16),
                                "spanId": secrets.token_hex(8),
                                "name": "stack-check",
                                "kind": 1,
                                "startTimeUnixNano": str(now_ns),
                                "endTimeUnixNano": str(now_ns + 1_000_000),
                            }
                        ]
                    }
                ],
            }
        ],
    }


@pytest.fixture(scope="module")
def env() -> dict[str, str]:
    assert ENV_FILE.is_file(), "copy deploy/local/.env.example to deploy/local/.env first"
    return read_env_file(ENV_FILE)


def test_app_database_has_pgvector_extension() -> None:
    assert psql("urmp", "urmp", "select extname from pg_extension where extname = 'vector'") == (
        "vector"
    )


def test_temporal_databases_belong_to_temporal_role() -> None:
    owners = psql(
        "postgres",
        "postgres",
        "select string_agg(datname || '=' || pg_get_userbyid(datdba), ',' order by datname) "
        "from pg_database where datname like 'temporal%'",
    )
    assert owners == "temporal=temporal,temporal_visibility=temporal"


def test_redis_rejects_commands_without_auth() -> None:
    with socket.create_connection((HOST, 6379), timeout=5) as sock:
        sock.sendall(b"*1\r\n$4\r\nPING\r\n")
        assert sock.recv(64).startswith(b"-NOAUTH")


def test_redis_answers_ping_after_auth(env: dict[str, str]) -> None:
    assert redis_command(env["REDIS_PASSWORD"], "PING") == b"+PONG\r\n"


def test_temporal_namespace_is_registered_and_visible_through_ui() -> None:
    status, body = http_get(8233, f"/api/v1/namespaces/{TEMPORAL_NAMESPACE}")
    assert status == 200
    assert json.loads(body)["namespaceInfo"]["name"] == TEMPORAL_NAMESPACE


def test_object_store_reports_healthy() -> None:
    status, _ = http_get(9000, "/health")
    assert status == 200


def test_otel_collector_reports_healthy() -> None:
    status, _ = http_get(13133, "/")
    assert status == 200


def test_span_sent_to_collector_reaches_jaeger() -> None:
    service_name = f"urmp-stack-check-{secrets.token_hex(4)}"
    assert http_post_json(4318, "/v1/traces", otlp_span(service_name)) == 200

    deadline = time.monotonic() + TRACE_WAIT_SECONDS
    while time.monotonic() < deadline:
        status, body = http_get(16686, "/api/v3/services")
        assert status == 200, body
        if service_name in json.loads(body)["services"]:
            return
        time.sleep(1)
    pytest.fail(f"span for {service_name} did not reach jaeger in {TRACE_WAIT_SECONDS}s")
