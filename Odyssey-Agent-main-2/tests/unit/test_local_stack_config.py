import re
from pathlib import Path
from typing import Any

import pytest
from local_stack import (
    ENV_EXAMPLE_FILE,
    compose_variables,
    read_env_file,
    services,
)

pytestmark = pytest.mark.unit

PINNED_TAG = re.compile(r"^[^:@]+:(?!latest$)[^:]*\d[^:]*$")
SECRET_NAME = re.compile(r"PASSWORD|SECRET|_PWD$|ACCESS_KEY|TOKEN")
VARIABLE_ONLY = re.compile(r"^\$\{[A-Z0-9_]+(:\?[^}]*)?\}$")

# Distroless image: no shell or HTTP client inside, so compose cannot probe it. The integration
# suite checks its health endpoint from the host instead.
NO_HEALTHCHECK_REASON = {"otel-collector": "distroless image"}


def is_one_shot(service: dict[str, Any]) -> bool:
    return service.get("restart") == "no"


def long_running() -> list[str]:
    return sorted(name for name, svc in services().items() if not is_one_shot(svc))


def environment_of(service: dict[str, Any]) -> dict[str, str]:
    env = service.get("environment", {})
    if isinstance(env, list):
        return dict(item.split("=", 1) for item in env)
    return {key: str(value) for key, value in env.items()}


@pytest.mark.parametrize("name", sorted(services()))
def test_image_is_pinned_to_an_explicit_version(name: str) -> None:
    assert PINNED_TAG.match(services()[name]["image"]), services()[name]["image"]


@pytest.mark.parametrize("name", sorted(services()))
def test_published_ports_bind_to_localhost_only(name: str) -> None:
    for port in services()[name].get("ports", []):
        assert str(port).startswith("127.0.0.1:"), f"{name}: {port}"


@pytest.mark.parametrize("name", long_running())
def test_long_running_service_has_healthcheck_or_stated_reason(name: str) -> None:
    has_check = "healthcheck" in services()[name]
    assert has_check != (name in NO_HEALTHCHECK_REASON)


@pytest.mark.parametrize("name", sorted(services()))
def test_secret_values_come_from_required_variables(name: str) -> None:
    for key, value in environment_of(services()[name]).items():
        if SECRET_NAME.search(key):
            assert VARIABLE_ONLY.match(value), f"{name}.{key} must be a ${{VAR:?...}} reference"
            assert ":?" in value, f"{name}.{key} must fail when the variable is unset"


@pytest.mark.parametrize("name", sorted(services()))
def test_dependencies_point_to_defined_services(name: str) -> None:
    depends_on = services()[name].get("depends_on", {})
    assert set(depends_on) <= set(services())


def test_one_shot_services_are_waited_on_by_completion() -> None:
    one_shots = {name for name, svc in services().items() if is_one_shot(svc)}
    for name, svc in services().items():
        for dependency, rule in svc.get("depends_on", {}).items():
            if dependency in one_shots:
                assert rule["condition"] == "service_completed_successfully", name


def test_env_example_declares_exactly_the_variables_compose_uses() -> None:
    assert set(read_env_file(ENV_EXAMPLE_FILE)) == compose_variables()


def test_env_example_holds_no_real_looking_secrets() -> None:
    for key, value in read_env_file(ENV_EXAMPLE_FILE).items():
        if SECRET_NAME.search(key):
            assert value.startswith("change-me-"), key


def test_env_parser_rejects_lines_without_assignment(tmp_path: Path) -> None:
    bad = tmp_path / "bad.env"
    bad.write_text("NOT_AN_ASSIGNMENT\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not a KEY=VALUE line"):
        read_env_file(bad)
