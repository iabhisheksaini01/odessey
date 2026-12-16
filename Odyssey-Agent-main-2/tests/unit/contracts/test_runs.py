from typing import Any

import pytest
from pydantic import ValidationError
from urmp_contracts.runs import RunRecord, RunStatusChange, endpoint, endpoint_org, pinned_pack

pytestmark = pytest.mark.unit

# The run record (doc 10, 5.4 and Storage 1; ADR-038).
DIGEST = "sha256:" + "0" * 64


def record(**overrides: Any) -> RunRecord:
    base: dict[str, Any] = {
        "tenant": "contoso-poc",
        "run_id": "run_0007",
        "source": "azure-devops:contoso-source",
        "target": "github:contoso-target",
        "skill_pack": f"urmp-skills@0.4.0#{DIGEST}",
        "started_by": "user:starter-1",
        "workflow_id": "contoso-poc.run_0007.discover",
    }
    return RunRecord.model_validate({**base, **overrides})


def test_topology_is_unknown_until_it_is_decided() -> None:
    assert record().topology is None
    assert record(topology="A").topology == "A"
    with pytest.raises(ValidationError, match="topology"):
        record(topology="D")


def test_skill_pack_is_pinned_by_version_and_digest() -> None:
    assert pinned_pack("urmp-skills@0.4.0", DIGEST) == f"urmp-skills@0.4.0#{DIGEST}"
    for pack in ("urmp-skills@0.4.0", f"urmp-skills#{DIGEST}", "urmp-skills@0.4.0#sha256:x"):
        with pytest.raises(ValidationError, match="skill_pack"):
            record(skill_pack=pack)


def test_source_and_target_name_provider_and_org() -> None:
    assert endpoint("github", "contoso-target") == "github:contoso-target"
    with pytest.raises(ValidationError, match="source"):
        record(source="contoso-source")
    with pytest.raises(ValidationError, match="target"):
        record(target="github:")


def test_starter_is_a_principal() -> None:
    with pytest.raises(ValidationError, match="started_by"):
        record(started_by="someone")


def test_status_change_names_a_run_status() -> None:
    change = RunStatusChange(tenant="contoso-poc", run_id="run_0007", status="awaiting_decisions")
    assert change.status == "awaiting_decisions"
    with pytest.raises(ValidationError, match="status"):
        RunStatusChange.model_validate(
            {"tenant": "contoso-poc", "run_id": "run_0007", "status": "planning"}
        )


def test_the_org_is_read_back_from_an_endpoint() -> None:
    assert endpoint_org(endpoint("github", "contoso-target")) == "contoso-target"
