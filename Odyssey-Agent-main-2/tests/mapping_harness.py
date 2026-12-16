from collections.abc import Iterator
from typing import Any

from canonical_examples import eid
from repo_layout import REPO_ROOT
from urmp_contracts.canonical.entity import SourceRef
from urmp_control.engines.mapping.dsl import MapFile, load_map_file
from urmp_control.engines.mapping.engine import (
    MapContext,
    MapResult,
    apply_mapping_rules,
    index_rows,
)

# Runs the mapping pack over one organization's tool output, recorded or live. Nothing here
# names an org, project, repository or person.

SKILLS_DIR = REPO_ROOT / "skills"
MAPPINGS_DIR = SKILLS_DIR / "mappings"
MAP_FILES = sorted(MAPPINGS_DIR.rglob("*.map.yaml"))
PACK_VERSION = (SKILLS_DIR / "VERSION").read_text(encoding="utf-8").strip()
SKILL = "azure-devops/code.repo@0.2.0"
PLANS = ("free", "team", "enterprise")
TARGET = {"project_property": "source-project", "work_item_check": "work-item-check"}
MIN_REVIEWERS = "fa4e907d-c16b-4a4c-9dfa-4906e5d171dd"


PUSH_MAP = "ado__canonical/push-policy.map.yaml"


def load(relative: str) -> MapFile:
    return load_map_file(MAPPINGS_DIR / relative)


# The policy type ids a map's rules name.
def named_type_ids(map_file: MapFile) -> set[str]:
    named: set[str] = set()
    for rule in map_file.rules:
        spec = rule.match.get("type_id")
        if isinstance(spec, str):
            named.add(spec)
        elif isinstance(spec, dict) and isinstance(listed := spec.get("in"), list):
            named |= {str(value) for value in listed}
    return named


def source(ref: str) -> SourceRef:
    return SourceRef(provider="ado", ref=ref, skill=SKILL)


class Org:
    def __init__(
        self,
        repos: list[tuple[str, dict[str, Any]]],
        wikis: list[tuple[str, dict[str, Any]]],
        policies: list[tuple[str, dict[str, Any]]],
    ) -> None:
        self.repos, self.wikis, self.policies = repos, wikis, policies
        reviewers = sorted(
            {i for _, p in policies for i in p["settings"].get("requiredReviewerIds", [])}
        )
        self.identities = {
            i: {"kind": "identity", "id": eid("org", "identity", i)} for i in reviewers
        }
        self.handles = {
            principal["id"]: f"@handle-{n}" for n, principal in enumerate(self.identities.values())
        }

    def repo_context(self) -> MapContext:
        wikis = index_rows([w for _, w in self.wikis], "$.repository_id")
        # LFS use is a separate read (ADR-070); no answer leaves the join empty.
        return MapContext(PACK_VERSION, tables={"wikis_by_repository": wikis,
                                                "lfs_by_repository": {}})  # fmt: skip

    def repo_results(self) -> list[tuple[dict[str, Any], MapResult]]:
        repo_map, ctx = load("ado__canonical/repo.map.yaml"), self.repo_context()
        results: list[tuple[dict[str, Any], MapResult]] = []
        for _, repo in self.repos:
            [result] = apply_mapping_rules(repo_map, repo, ctx)
            results.append((repo, result))
        return results

    # The tables the repo-policy and push-policy skills' extractors build (ADR-047).
    def policy_context(self) -> MapContext:
        tables: dict[str, Any] = {
            "repositories": {r["id"]: r for _, r in self.repos},
            "wikis_by_repository": index_rows([w for _, w in self.wikis], "$.repository_id"),
            "identities": self.identities,
            "pipelines": {},
        }
        return MapContext(PACK_VERSION, tables=tables)

    # Branch policies go through policy.map.yaml, push policies through push-policy.map.yaml.
    def policy_results(self) -> Iterator[tuple[dict[str, Any], dict[str, Any], MapResult]]:
        policy_map, push_map = load("ado__canonical/policy.map.yaml"), load(PUSH_MAP)
        push_types, ctx = named_type_ids(push_map), self.policy_context()
        for project, policy in self.policies:
            chosen = push_map if policy["type_id"] in push_types else policy_map
            results = apply_mapping_rules(chosen, policy, ctx, {"project": project})
            assert len(results) == len(policy["settings"]["scope"])
            for scope, result in zip(policy["settings"]["scope"], results, strict=True):
                yield policy, scope, result
