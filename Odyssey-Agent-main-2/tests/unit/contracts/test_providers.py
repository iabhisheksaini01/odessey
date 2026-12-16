from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from pydantic import ValidationError
from repo_layout import SKILLS_DIR
from urmp_contracts.errors import ConfigError
from urmp_contracts.providers import (
    REGIONS_FILE,
    AdoRegion,
    Constraint,
    ProviderResolution,
    SourceProvider,
    TargetProvider,
    load_ado_regions,
)

pytestmark = pytest.mark.unit

SOURCE: dict[str, Any] = {
    "endpoint": "azure-devops:contoso-source",
    "flavor": "cloud",
    "deployment_type": "hosted",
    "scale_unit": "tfsprodcin2",
    "region": "Central India",
    "geography": "India",
    "tenant_id": UUID(int=1),
}
TARGET: dict[str, Any] = {
    "endpoint": "github:contoso-target",
    "flavor": "ghec",
    "org_id": 1000001,
    "plan": "enterprise",
    "emu": False,
    "geography": "United States",
}


def resolution(*constraints: Constraint) -> ProviderResolution:
    return ProviderResolution(
        tenant="contoso-poc",
        run_id="run_0001",
        source=SourceProvider.model_validate(SOURCE),
        target=TargetProvider.model_validate(TARGET),
        constraints=constraints,
    )


def test_hard_stops_are_the_constraints_that_stop_a_run() -> None:
    info = Constraint(id="identity-strategy", hard_stop=False, message="invite and link")
    stop = Constraint(id="residency-mismatch", hard_stop=True, message="India to United States")
    assert resolution(info, stop).hard_stops() == (stop,)


def test_a_constraint_is_listed_once() -> None:
    stop = Constraint(id="residency-mismatch", hard_stop=True, message="India to United States")
    with pytest.raises(ValidationError, match="more than once"):
        resolution(stop, stop)


def test_constraint_ids_are_kebab_case() -> None:
    with pytest.raises(ValidationError):
        Constraint(id="Residency Mismatch", hard_stop=True, message="x")


def test_the_repository_table_maps_the_seeded_scale_unit_code() -> None:
    regions = load_ado_regions(SKILLS_DIR / REGIONS_FILE)
    assert regions.scale_unit_codes["cin"] == AdoRegion(region="Central India", geography="India")


def test_table_codes_are_lower_case_letters(tmp_path: Path) -> None:
    path = tmp_path / "regions.yaml"
    path.write_text("scale_unit_codes:\n  CIN2: {region: x, geography: y}\n", encoding="utf-8")
    with pytest.raises(ConfigError, match=r"regions\.yaml"):
        load_ado_regions(path)


def test_a_missing_table_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_ado_regions(tmp_path / "regions.yaml")
