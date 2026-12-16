import re
from pathlib import Path
from typing import Any

import yaml
from repo_layout import REPO_ROOT

LOCAL_DEPLOY_DIR = REPO_ROOT / "deploy" / "local"
COMPOSE_FILE = LOCAL_DEPLOY_DIR / "docker-compose.yml"
ENV_EXAMPLE_FILE = LOCAL_DEPLOY_DIR / ".env.example"
ENV_FILE = LOCAL_DEPLOY_DIR / ".env"

COMPOSE_VARIABLE = re.compile(r"\$\{([A-Z0-9_]+)")


def load_compose() -> dict[str, Any]:
    with COMPOSE_FILE.open(encoding="utf-8") as handle:
        loaded: dict[str, Any] = yaml.safe_load(handle)
    return loaded


def services() -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = load_compose()["services"]
    return found


def compose_variables() -> set[str]:
    return set(COMPOSE_VARIABLE.findall(COMPOSE_FILE.read_text(encoding="utf-8")))


def read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, separator, value = stripped.partition("=")
        if not separator:
            raise ValueError(f"not a KEY=VALUE line in {path.name}: {key}")
        values[key.strip()] = value.strip()
    return values
