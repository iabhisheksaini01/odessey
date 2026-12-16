import pytest
from pydantic import ValidationError
from urmp_contracts.ids import make_operation_id
from urmp_contracts.manifests import Manifest, ManifestOperation, args_digest
from urmp_contracts.tools.github import OrgBaseline

pytestmark = pytest.mark.unit

# A manifest seals the writes a human approved (doc 10, 10.3; ADR-043).
BASELINE = OrgBaseline(
    org="contoso-target",
    default_repository_permission="none",
    members_can_create_repositories=False,
)
OP = make_operation_id(run_id="run_0007", target_entity="github:contoso-target", action="baseline")


def manifest(args: OrgBaseline = BASELINE) -> Manifest:
    operation = ManifestOperation(
        operation_id=OP, tool="github.orgs.update_baseline", args_sha256=args_digest(args)
    )
    return Manifest(
        tenant="contoso-poc", run_id="run_0007", kind="foundation", operations=(operation,)
    )


def test_the_hash_is_the_same_for_the_same_manifest() -> None:
    assert manifest().manifest_hash() == manifest().manifest_hash()


def test_other_arguments_give_another_hash() -> None:
    other = BASELINE.model_copy(update={"default_repository_permission": "read"})
    assert manifest(other).manifest_hash() != manifest().manifest_hash()


def test_an_operation_listed_twice_is_refused() -> None:
    (operation,) = manifest().operations
    with pytest.raises(ValidationError, match="twice"):
        Manifest(
            tenant="contoso-poc",
            run_id="run_0007",
            kind="foundation",
            operations=(operation, operation),
        )


def test_a_manifest_without_operations_is_refused() -> None:
    with pytest.raises(ValidationError):
        Manifest(tenant="contoso-poc", run_id="run_0007", kind="foundation", operations=())


def test_a_snapshot_manifest_seals_bulk_jobs() -> None:
    (operation,) = manifest().operations
    snapshot = Manifest(
        tenant="contoso-poc", run_id="run_0007", kind="snapshot", operations=(operation,)
    )
    assert snapshot.manifest_hash() != manifest().manifest_hash()
