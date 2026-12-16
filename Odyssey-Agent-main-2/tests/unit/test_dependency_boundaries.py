import ast
from pathlib import Path

import pytest
from repo_layout import (
    PACKAGES_DIR,
    internal_dependencies,
    internal_imports,
    module_name,
    package_dirs,
    package_names,
)

pytestmark = pytest.mark.unit

# Deployables talk to each other over MCP, Temporal or HTTP, never by import (ADR-001, ADR-002).
# urmp-contracts is shared by all. urmp-secrets is shared only by the components allowed to
# resolve secrets: the gateway, the worker and the control plane's LLM gateway (ADR-007, ADR-022).
ALLOWED_INTERNAL_DEPENDENCIES: dict[str, set[str]] = {
    "urmp-contracts": set(),
    "urmp-secrets": {"urmp-contracts"},
    "urmp-gateway": {"urmp-contracts", "urmp-secrets"},
    "urmp-control": {"urmp-contracts", "urmp-secrets"},
    "urmp-worker": {"urmp-contracts", "urmp-secrets"},
    "urmp-cli": {"urmp-contracts"},
}


def test_every_package_has_a_dependency_rule() -> None:
    assert set(ALLOWED_INTERNAL_DEPENDENCIES) == set(package_names())


@pytest.mark.parametrize("package_dir", package_dirs(), ids=lambda p: p.name)
def test_declared_internal_dependencies_follow_layer_rule(package_dir: Path) -> None:
    allowed = ALLOWED_INTERNAL_DEPENDENCIES[package_dir.name]
    assert internal_dependencies(package_dir) <= allowed


@pytest.mark.parametrize("package_dir", package_dirs(), ids=lambda p: p.name)
def test_source_imports_only_own_and_declared_internal_modules(package_dir: Path) -> None:
    declared = internal_dependencies(package_dir) | {package_dir.name}
    allowed_modules = {module_name(name) for name in declared}
    for source_file in sorted((package_dir / "src").rglob("*.py")):
        imported = internal_imports(source_file.read_text(encoding="utf-8"))
        assert imported <= allowed_modules, f"{source_file}: {imported - allowed_modules}"


def test_import_scan_finds_plain_and_from_imports_of_internal_modules() -> None:
    source = "import urmp_gateway.server\nfrom urmp_control.llm import gateway\nimport json\n"
    assert internal_imports(source) == {"urmp_gateway", "urmp_control"}


def test_import_scan_ignores_relative_imports() -> None:
    assert internal_imports("from . import errors\nfrom .ids import RunId\n") == set()


# The control plane resolves secrets in two places: the LLM providers read their keys (ADR-022)
# and the worker's composition root reads its database and signing key (ADR-035).
def test_only_the_llm_providers_and_the_worker_root_resolve_secrets() -> None:
    src = PACKAGES_DIR / "urmp-control" / "src" / "urmp_control"
    readers = {
        path.relative_to(src).as_posix()
        for path in src.rglob("*.py")
        if "urmp_secrets" in internal_imports(path.read_text(encoding="utf-8"))
    }
    assert readers == {"llm/providers.py", "temporal/worker.py"}


def _control_files_importing(*modules: str) -> set[str]:
    src = PACKAGES_DIR / "urmp-control" / "src" / "urmp_control"
    return {
        path.relative_to(src).as_posix()
        for path in src.rglob("*.py")
        if top_level_imports(path.read_text(encoding="utf-8")) & set(modules)
    }


# No Bedrock client outside the LLM gateway's adapter (ADR-003, coding standards). The artifact
# reader only gets objects from the profile's bucket (ADR-044).
def test_only_the_bedrock_adapter_and_artifact_reader_in_control_use_the_aws_sdk() -> None:
    assert _control_files_importing("boto3", "botocore") == {
        "llm/bedrock.py",
        "storage/artifacts.py",
    }


def test_only_control_storage_talks_to_postgres() -> None:
    files = _control_files_importing("psycopg", "psycopg_pool")
    assert files == {
        "storage/migrations.py",
        "storage/llm_calls.py",
        "storage/checkpoints.py",
        "storage/entities.py",
        "storage/execution.py",
        "storage/notifications.py",
        "storage/pools.py",
        "storage/rules.py",
        "storage/runs.py",
    }


# The LangGraph Postgres saver is a database client too (ADR-030).
def test_only_control_storage_uses_the_postgres_checkpointer() -> None:
    src = PACKAGES_DIR / "urmp-control" / "src" / "urmp_control"
    users = {
        path.relative_to(src).as_posix()
        for path in src.rglob("*.py")
        if "langgraph.checkpoint.postgres" in path.read_text(encoding="utf-8")
    }
    assert users == {"storage/checkpoints.py"}


def top_level_imports(source: str) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.add(node.module.split(".")[0])
    return found


# Engines are pure domain logic: no I/O, no provider SDK, no Temporal or LangGraph, no secrets,
# no clock or randomness (coding standards; doc 10, 8.1).
ENGINE_IMPORTS = {
    "collections", "colorsys", "dataclasses", "enum", "functools", "itertools", "pathlib", "re",
    "typing",
    "pydantic", "yaml", "urmp_contracts", "urmp_control",
}  # fmt: skip


def test_engines_import_only_pure_modules() -> None:
    engines = PACKAGES_DIR / "urmp-control" / "src" / "urmp_control" / "engines"
    for source_file in sorted(engines.rglob("*.py")):
        imported = top_level_imports(source_file.read_text(encoding="utf-8"))
        assert imported <= ENGINE_IMPORTS, f"{source_file}: {imported - ENGINE_IMPORTS}"
    assert any(engines.rglob("*.py"))
