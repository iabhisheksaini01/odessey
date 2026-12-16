from pathlib import Path

import pytest
from repo_layout import REPO_ROOT, load_pyproject, module_name, package_dirs, package_names

pytestmark = pytest.mark.unit

PLANNED_PACKAGES = {
    "urmp-contracts",
    "urmp-secrets",
    "urmp-gateway",
    "urmp-control",
    "urmp-worker",
    "urmp-cli",
}


def test_workspace_has_exactly_the_planned_packages() -> None:
    assert set(package_names()) == PLANNED_PACKAGES


def test_workspace_root_includes_every_package_dir() -> None:
    root = load_pyproject(REPO_ROOT / "pyproject.toml")
    assert root["tool"]["uv"]["workspace"]["members"] == ["packages/*"]


@pytest.mark.parametrize("package_dir", package_dirs(), ids=lambda p: p.name)
def test_project_name_matches_folder(package_dir: Path) -> None:
    project = load_pyproject(package_dir / "pyproject.toml")["project"]
    assert project["name"] == package_dir.name


@pytest.mark.parametrize("package_dir", package_dirs(), ids=lambda p: p.name)
def test_package_uses_src_layout_and_ships_type_marker(package_dir: Path) -> None:
    module_dir = package_dir / "src" / module_name(package_dir.name)
    assert (module_dir / "__init__.py").is_file()
    assert (module_dir / "py.typed").is_file()


@pytest.mark.parametrize("package_dir", package_dirs(), ids=lambda p: p.name)
def test_package_requires_python_312(package_dir: Path) -> None:
    project = load_pyproject(package_dir / "pyproject.toml")["project"]
    assert project["requires-python"] == ">=3.12"
