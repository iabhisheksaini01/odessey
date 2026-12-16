import ast
import re
import tomllib
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
PACKAGES_DIR = REPO_ROOT / "packages"
ADR_DIR = REPO_ROOT / "docs" / "adr"
SKILLS_DIR = REPO_ROOT / "skills"

INTERNAL_PREFIX = "urmp"


def package_dirs() -> list[Path]:
    return sorted(p for p in PACKAGES_DIR.iterdir() if (p / "pyproject.toml").is_file())


def package_names() -> list[str]:
    return [p.name for p in package_dirs()]


def module_name(package_name: str) -> str:
    return package_name.replace("-", "_")


def load_pyproject(path: Path) -> dict[str, Any]:
    with path.open("rb") as handle:
        return tomllib.load(handle)


def requirement_name(requirement: str) -> str:
    return re.split(r"[\s<>=!~;\[@]", requirement, maxsplit=1)[0]


def internal_dependencies(package_dir: Path) -> set[str]:
    project = load_pyproject(package_dir / "pyproject.toml")["project"]
    names = {requirement_name(r) for r in project.get("dependencies", [])}
    return {n for n in names if n.startswith(f"{INTERNAL_PREFIX}-")}


def internal_imports(source: str) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.add(node.module.split(".")[0])
    return {name for name in found if name.startswith(f"{INTERNAL_PREFIX}_")}
