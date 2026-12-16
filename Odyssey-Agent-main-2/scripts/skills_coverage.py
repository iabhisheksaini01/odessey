import argparse
import json
import sys
from pathlib import Path

import yaml
from pydantic import JsonValue, TypeAdapter, ValidationError
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.errors import UrmpError
from urmp_contracts.settings import load_settings
from urmp_contracts.skill_pack import load_skill_pack
from urmp_contracts.skills import EntityName
from urmp_control.engines.mapping.coverage import Coverage, Requirement, check_coverage

# Checks the skill pack against a golden inventory (doc 10, 3.5; ADR-028). The inventory is read
# where it lies and never copied: it holds real names. Only key names and counts are printed.
REPO_ROOT = Path(__file__).resolve().parents[1]
REQUIREMENTS = REPO_ROOT / "scripts" / "golden_coverage.yaml"
ENTITY = TypeAdapter(EntityName)


def _count(value: JsonValue) -> int | None:
    if isinstance(value, list):
        return len(value)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


# Lists and numbers are entity types with a count; text is metadata. A mapping of scopes (each a
# mapping) is an entity type counted by its scopes, and the scopes' own keys are entity types too.
def inventory_counts(golden: JsonValue) -> dict[str, int]:
    counts: dict[str, int] = {}
    if not isinstance(golden, dict):
        return counts
    for key, value in golden.items():
        if isinstance(value, dict) and all(isinstance(v, dict) for v in value.values()):
            counts[key] = counts.get(key, 0) + len(value)
            for scope in value.values():
                for inner, number in inventory_counts(scope).items():
                    counts[inner] = counts.get(inner, 0) + number
        elif (count := _count(value)) is not None:
            counts[key] = counts.get(key, 0) + count
    return counts


def _entity(label: str, side: str, value: object) -> str:
    try:
        entity = ENTITY.validate_python(value)
    except ValidationError:
        raise ValueError(f"{label}: {side} must be domain.name, got {value!r}") from None
    if entity.partition(".")[0] not in set(Domain):
        raise ValueError(f"{label}: {side} names an unknown domain in {entity}")
    return entity


def load_requirements(path: Path) -> dict[str, Requirement]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"{path.name} must map inventory keys to source and target")
    return {
        str(label): Requirement(
            label=str(label),
            source=_entity(str(label), "source", entry.get("source")),
            target=_entity(str(label), "target", entry.get("target")),
        )
        for label, entry in raw.items()
        if isinstance(entry, dict)
    }


def _missing(row: Coverage) -> str:
    gaps = [
        name
        for name, ok in (
            ("source skill", row.source_skill),
            ("source map", bool(row.source_maps)),
            ("target skill or gap rule", row.target_skill or bool(row.gap_rules)),
            ("target map or gap rule", bool(row.target_maps) or bool(row.gap_rules)),
        )
        if not ok
    ]
    return "covered" if row.covered else "missing: " + ", ".join(gaps)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Check skill pack coverage of a golden inventory.")
    parser.add_argument("--golden", type=Path, required=True)
    parser.add_argument("--requirements", type=Path, default=REQUIREMENTS)
    parser.add_argument("--skills", type=Path, default=REPO_ROOT / "skills")
    parser.add_argument(
        "--profile", type=Path, default=REPO_ROOT / "config" / "profiles" / "example.yaml"
    )
    args = parser.parse_args(argv)
    try:
        settings = load_settings(args.profile, {})
        pack = load_skill_pack(args.skills)
        requirements = load_requirements(args.requirements)
        counts = inventory_counts(json.loads(args.golden.read_text(encoding="utf-8")))
    except (UrmpError, ValueError, OSError) as error:
        print(f"skills coverage: {error}", file=sys.stderr)
        return 2
    unlisted = sorted(set(counts) - set(requirements))
    if unlisted:
        print(f"skills coverage: no requirement for {', '.join(unlisted)}", file=sys.stderr)
        return 2
    present = [requirements[key] for key in sorted(counts) if counts[key] > 0]
    rows = check_coverage(
        pack,
        present,
        source_provider=settings.source.provider,
        target_provider=settings.target.provider,
    )
    for row in rows:
        print(f"{row.label}: {row.source} -> {row.target}: {_missing(row)}")
    covered = sum(row.covered for row in rows)
    print(f"{pack.ref} {pack.digest}: {covered} of {len(rows)} entity types covered")
    return 0 if covered == len(rows) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
