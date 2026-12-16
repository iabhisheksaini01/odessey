from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from urmp_contracts.errors import ConfigError
from urmp_contracts.skills import Similarity, Skill
from urmp_contracts.target_snapshot import SnapshotEntry, TargetCandidate

from urmp_control.engines.similarity import fingerprint, target_key

# What the target snapshot may read, and how it stores each object (doc 10, 9.1; ADR-055). Pure:
# the activities read the run's counts and the gateway.


# Every target skill of the target provider that carries a canonical type, with the run's count
# of each type it carries. One read tool per skill keeps the snapshot's reads uniform: each is
# called with the organization alone.
def target_candidates(
    skills: Iterable[Skill], counts: Mapping[str, int], provider: str
) -> list[TargetCandidate]:
    found = []
    for skill in sorted(skills, key=lambda s: s.ref):
        matter = skill.front_matter
        if matter.provider != provider or matter.similarity is None or not matter.carries:
            continue
        reads = skill.tools.read if skill.tools is not None else ()
        if len(reads) != 1:
            raise ConfigError(f"{skill.ref}: a target skill needs exactly one read tool")
        found.append(
            TargetCandidate(
                skill=skill.ref,
                entity=matter.entity,
                tool=reads[0].name,
                carries=matter.carries,
                desired=(desired := {kind: counts.get(kind, 0) for kind in matter.carries}),
                required=any(desired.values()),
            )
        )
    return found


# Each item's key and fingerprint, in key order; items that share a key get "#2", "#3" in
# fingerprint order. The snapshot and the desired state are keyed alike (ADR-055, ADR-056).
def keyed(items: Sequence[dict[str, Any]], similarity: Similarity) -> list[tuple[str, str, int]]:
    found = sorted(
        (target_key(item, similarity), fingerprint(item, similarity), n)
        for n, item in enumerate(items)
    )
    seen: Counter[str] = Counter()
    unique = []
    for key, digest, n in found:
        seen[key] += 1
        unique.append((key if seen[key] == 1 else f"{key}#{seen[key]}", digest, n))
    return unique


def snapshot_entries(
    skill: str, entity: str, items: Sequence[dict[str, Any]], similarity: Similarity
) -> list[SnapshotEntry]:
    return [
        SnapshotEntry(skill=skill, entity=entity, key=key, fingerprint=digest, item=items[n])
        for key, digest, n in keyed(items, similarity)
    ]
