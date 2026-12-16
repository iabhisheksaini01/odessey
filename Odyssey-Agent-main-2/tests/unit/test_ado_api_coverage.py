import pytest
from refresh_ado_api_snapshot import render
from repo_layout import SKILLS_DIR
from urmp_contracts.api_coverage import (
    ApiCoverage,
    ApiSnapshot,
    Handling,
    coverage_problems,
    load_api_coverage,
    load_api_snapshot,
)
from urmp_contracts.canonical.catalog import CATALOG

pytestmark = pytest.mark.unit

PROVIDER_DIR = SKILLS_DIR / "providers" / "azure-devops"
SNAPSHOT_PATH = PROVIDER_DIR / "api-snapshot.json"


@pytest.fixture(scope="module")
def snapshot() -> ApiSnapshot:
    return load_api_snapshot(SNAPSHOT_PATH)


@pytest.fixture(scope="module")
def coverage() -> ApiCoverage:
    return load_api_coverage(PROVIDER_DIR / "api-coverage.yaml")


def test_every_published_group_is_classified_and_consistent(
    snapshot: ApiSnapshot, coverage: ApiCoverage
) -> None:
    problems = coverage_problems(snapshot, coverage, CATALOG)
    assert problems == [], "\n".join(problems)


def test_snapshot_file_keeps_the_refresh_script_format(snapshot: ApiSnapshot) -> None:
    assert SNAPSHOT_PATH.read_text(encoding="utf-8") == render(snapshot)


def test_snapshot_is_the_7_2_reference(snapshot: ApiSnapshot) -> None:
    assert (snapshot.provider, snapshot.api_version) == ("azure-devops", "7.2")


def test_every_handling_class_is_used(coverage: ApiCoverage) -> None:
    assert {entry.handling for entry in coverage.entries().values()} == set(Handling)
