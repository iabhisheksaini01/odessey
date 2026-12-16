import pytest
import yaml
from mapping_harness import SKILLS_DIR
from urmp_contracts.api_coverage import ApiCoverage
from urmp_contracts.domains import catalog_problems, load_domain_catalog
from urmp_contracts.skill_pack import load_skill_pack
from urmp_control.org_plan import catalog_skill_problems

pytestmark = pytest.mark.unit

# The pack's Azure DevOps domain catalog (doc 10, 7.2; ADR-045) reads every API group that
# api-coverage.yaml classifies as an entity, so nothing worth migrating is left out of the plan,
# and every source skill is for an entity the catalog lists.
PROVIDER = "azure-devops"
CATALOG = load_domain_catalog(SKILLS_DIR, PROVIDER)


def test_the_catalog_agrees_with_the_api_classification() -> None:
    raw = yaml.safe_load((SKILLS_DIR / "providers" / PROVIDER / "api-coverage.yaml").read_text())
    assert catalog_problems(CATALOG, ApiCoverage.model_validate(raw)) == []


def test_every_source_skill_is_for_a_catalog_entity() -> None:
    assert catalog_skill_problems(CATALOG, load_skill_pack(SKILLS_DIR), PROVIDER) == []


def test_the_catalog_lists_every_domain_of_doc_10() -> None:
    assert {str(d) for d in CATALOG.domains} == {
        "identity", "governance", "access", "project", "code", "cicd", "work-tracking",
        "packages", "knowledge", "quality", "integrations", "user-settings",
    }  # fmt: skip
