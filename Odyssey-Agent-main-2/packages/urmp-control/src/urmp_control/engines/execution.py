from collections.abc import Mapping

from pydantic import JsonValue
from urmp_contracts.errors import ConfigError, ManifestMismatchError
from urmp_contracts.execution import Compensation, ExecOperation
from urmp_contracts.manifests import Manifest, arguments_digest

# What execution runs of a sealed plan (doc 10, 12.1; ADR-067). Pure: the seal activity builds
# each operation's arguments again from the run's records, and this checks them against the
# approved hashes before anything is stored to run.


def exec_operations(
    manifest: Manifest,
    args: Mapping[str, dict[str, JsonValue]],
    compensations: Mapping[str, Compensation],
) -> tuple[ExecOperation, ...]:
    if manifest.kind != "plan":
        raise ConfigError("only a plan manifest's operations are executed this way")
    manifest_hash = manifest.manifest_hash()
    found = []
    for op in manifest.operations:
        built = args.get(op.operation_id)
        if built is None:
            raise ManifestMismatchError(f"{op.operation_id} has no arguments to run with")
        if arguments_digest(built) != op.args_sha256:
            raise ManifestMismatchError(
                f"{op.operation_id}: its arguments built again differ from the approved ones"
            )
        if op.level is None:
            raise ConfigError(f"{op.operation_id} has no level in a plan manifest")
        found.append(ExecOperation(
            tenant=manifest.tenant, run_id=manifest.run_id, operation_id=op.operation_id,
            manifest_hash=manifest_hash, level=op.level, tool=op.tool, args=built,
            args_sha256=op.args_sha256, body_sha256=op.body_sha256,
            depends_on=op.depends_on or (), compensation=compensations.get(op.operation_id),
        ))  # fmt: skip
    return tuple(found)
