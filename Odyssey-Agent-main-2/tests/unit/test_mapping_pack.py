import json
import re
from pathlib import Path
from typing import Any

import pytest
from ado_replay import FIXTURES_DIR, AdoReplay, call, fixture
from canonical_examples import eid
from mapping_harness import (
    MAP_FILES,
    MAPPINGS_DIR,
    MIN_REVIEWERS,
    PACK_VERSION,
    PLANS,
    PUSH_MAP,
    SKILLS_DIR,
    TARGET,
    Org,
    load,
    named_type_ids,
    source,
)
from urmp_contracts.canonical.access import Permission
from urmp_contracts.canonical.code import (
    PolicyIR,
    PushPolicyIR,
    Repository,
    RepositoryPurpose,
    RequiredApprovals,
)
from urmp_contracts.targets.github import PullRequestRule
from urmp_contracts.tools.ado import PolicyConfigurations, Repositories, Wikis
from urmp_control.engines.mapping.dsl import load_map_file
from urmp_control.engines.mapping.engine import (
    MapContext,
    Outcome,
    apply_mapping_rules,
    canonical_entity,
    github_fragment,
    run_rule_tests,
)
from urmp_gateway.toolboxes.ado import ADO_TOOLS

pytestmark = pytest.mark.unit

# Mapping packs are checked against everything recorded from the source org, whatever it holds.
# Nothing here names an org, project, repository or person: projects are read from the
# recordings, and each expectation is derived from the input it checks.


def recordings(prefix: str) -> list[str]:
    return sorted(p.stem for p in FIXTURES_DIR.glob(f"{prefix}*.json") if ".page" not in p.stem)


def project_of(name: str) -> str:
    project: str = fixture(name)["request"]["path"].split("/")[1]
    return project


async def items(prefix: str, tool: str) -> list[tuple[str, dict[str, Any]]]:
    found: list[tuple[str, dict[str, Any]]] = []
    for name in recordings(prefix):
        project = project_of(name)
        replay = AdoReplay({fixture(name)["request"]["path"]: name})
        result = await call(replay, tool, project=project)
        assert isinstance(result, Repositories | Wikis | PolicyConfigurations)
        found += [(project, item.model_dump(mode="json")) for item in result.items]
    return found


@pytest.fixture
async def org() -> Org:
    return Org(
        await items("list_repos", "ado.git.list_repos"),
        await items("list_wikis", "ado.wiki.list_wikis"),
        await items("list_policies", "ado.policy.list_configurations"),
    )


class TestMapFiles:
    @pytest.mark.parametrize(
        "path", MAP_FILES, ids=lambda p: p.relative_to(MAPPINGS_DIR).as_posix()
    )
    def test_inline_rule_tests_pass(self, path: Path) -> None:
        assert run_rule_tests(load_map_file(path), PACK_VERSION) == []

    @pytest.mark.parametrize(
        "path", MAP_FILES, ids=lambda p: p.relative_to(MAPPINGS_DIR).as_posix()
    )
    def test_every_rule_has_a_test(self, path: Path) -> None:
        untested = [rule.id for rule in load_map_file(path).rules if not rule.tests]
        assert untested == []

    @pytest.mark.parametrize(
        "path", MAP_FILES, ids=lambda p: p.relative_to(MAPPINGS_DIR).as_posix()
    )
    def test_folder_matches_direction(self, path: Path) -> None:
        source, target = path.parent.name.split("__")
        map_file = load_map_file(path)
        tools = {spec.name for spec in ADO_TOOLS}
        if source == "canonical":
            assert (map_file.from_, map_file.to) == ("canonical", target)
        else:
            assert (map_file.from_ in tools, map_file.to) == (True, "canonical")

    def test_there_are_maps_both_ways(self) -> None:
        assert {p.parent.name for p in MAP_FILES} == {"ado__canonical", "canonical__github"}


def policy_type_ids() -> set[str]:
    return named_type_ids(load("ado__canonical/policy.map.yaml")) | named_type_ids(load(PUSH_MAP))


class TestCoverage:
    # Every ADO policy type has a rule in the branch or the push policy map (ADR-047).
    def test_every_ado_policy_type_has_a_rule(self) -> None:
        catalog = {t["id"] for t in fixture("list_policy_types")["body"]["value"]}
        assert catalog - policy_type_ids() == set()

    def test_rules_name_only_real_ado_policy_types(self) -> None:
        catalog = {t["id"] for t in fixture("list_policy_types")["body"]["value"]}
        assert policy_type_ids() - catalog == set()

    def test_no_type_is_both_a_branch_and_a_push_policy(self) -> None:
        branch = named_type_ids(load("ado__canonical/policy.map.yaml"))
        assert branch & named_type_ids(load(PUSH_MAP)) == set()

    def test_an_unknown_policy_type_goes_to_the_mapping_agent(self) -> None:
        policy: dict[str, Any] = {
            "type_id": "00000000-0000-4000-8000-000000000001",
            "is_enabled": True,
            "is_blocking": True,
            "settings": {
                "scope": [{"repositoryId": None, "refName": "refs/heads/a", "matchKind": "Exact"}]
            },
        }
        tables: dict[str, Any] = {
            "repositories": {}, "wikis_by_repository": {}, "identities": {}, "pipelines": {},
        }  # fmt: skip
        [result] = apply_mapping_rules(
            load("ado__canonical/policy.map.yaml"),
            policy,
            MapContext(PACK_VERSION, tables=tables),
            {"project": "project-a"},
        )
        signature = "ado.policy:00000000-0000-4000-8000-000000000001"
        assert (result.outcome, result.source_signature) == (Outcome.UNMAPPED, signature)
        # Recorded all the same, with an unmapped rule and no lowering (ADR-047).
        entity = canonical_entity(result, entity_id=eid("p", "policy", "1"), source=source("1"))
        assert isinstance(entity, PolicyIR)
        assert entity.rule.model_dump() == {"kind": "unmapped", "source_signature": signature}
        assert (entity.enforcement, entity.lowering) == ("blocking", None)


# Every action of ADO's Git namespace, as recorded, becomes a canonical permission (ADR-048);
# an action ADO adds later must not be dropped by the map.
def test_the_acl_map_names_every_git_namespace_action() -> None:
    recorded = SKILLS_DIR / "providers/azure-devops/access/acl/fixtures/git_namespace.payments.json"
    [namespace] = json.loads(recorded.read_text("utf-8"))["body"]["value"]
    actions = {action["name"] for action in namespace["actions"]}
    entry = next(r for r in load("ado__canonical/acl.map.yaml").rules if r.id == "acl#entry")
    for side in ("allow", "deny"):
        named = set(re.findall(r"'(\w+):\w+'", str(entry.emit[side])))
        assert named == actions, side
        assert {n.split(":")[1] for n in re.findall(r"'(\w+:\w+)'", str(entry.emit[side]))} <= {
            p.value for p in Permission
        }


class TestRecordedRepositories:
    async def test_every_repository_maps(self, org: Org) -> None:
        for repo, result in org.repo_results():
            entity = canonical_entity(
                result, entity_id=eid("p", "repository", repo["id"]), source=source(repo["id"])
            )
            assert isinstance(entity, Repository)
            assert (entity.name, entity.size_bytes) == (repo["name"], repo["size"])

    async def test_purpose_comes_from_the_wiki_list(self, org: Org) -> None:
        project_wiki_repos = {
            w["repository_id"] for _, w in org.wikis if w["type"] == "projectWiki"
        }
        assert project_wiki_repos
        for repo, result in org.repo_results():
            expected = "project_wiki" if repo["id"] in project_wiki_repos else None
            assert result.emit.get("purpose") == expected

    async def test_code_wiki_repositories_stay_code(self, org: Org) -> None:
        code_wiki_repos = {w["repository_id"] for _, w in org.wikis if w["type"] == "codeWiki"}
        for repo, result in org.repo_results():
            if repo["id"] in code_wiki_repos:
                entity = canonical_entity(
                    result, entity_id=eid("p", "repository", repo["id"]), source=source(repo["id"])
                )
                assert isinstance(entity, Repository)
                assert entity.purpose is RepositoryPurpose.CODE


def expected_enforcement(policy: dict[str, Any]) -> str:
    if not policy["is_enabled"]:
        return "disabled"
    return "blocking" if policy["is_blocking"] else "advisory"


class TestRecordedPolicies:
    async def test_every_policy_and_scope_has_an_outcome_and_none_fail(self, org: Org) -> None:
        assert org.policies
        for policy, _, result in org.policy_results():
            assert result.outcome is not Outcome.FAILED, (policy["type_name"], result.reason)
            assert result.source_signature == f"ado.policy:{policy['type_id']}"

    async def test_mapped_policies_validate_and_keep_their_meaning(self, org: Org) -> None:
        wiki_repos = {w["repository_id"] for _, w in org.wikis if w["type"] == "projectWiki"}
        for policy, scope, result in org.policy_results():
            if result.outcome is not Outcome.MAPPED:
                continue
            entity = canonical_entity(
                result,
                entity_id=eid("p", "policy", str(policy["id"])),
                source=source(str(policy["id"])),
            )
            assert isinstance(entity, PolicyIR | PushPolicyIR)
            assert entity.enforcement == expected_enforcement(policy)
            assert entity.scope.kind == ("repository" if scope.get("repositoryId") else "project")
            on_wiki = scope.get("repositoryId") in wiki_repos
            assert (entity.lowering == "gap") is (on_wiki or policy["is_deleted"])
            if isinstance(entity, PolicyIR) and "refName" in scope:
                assert entity.ref_pattern == scope["refName"]
            if policy["type_id"] == MIN_REVIEWERS:
                assert isinstance(entity, PolicyIR)
                assert isinstance(entity.rule, RequiredApprovals)
                assert entity.rule.count == policy["settings"]["minimumApproverCount"]
                assert entity.rule.reset_on_push is policy["settings"]["resetOnSourcePush"]

    @pytest.mark.parametrize("plan", PLANS)
    async def test_every_canonical_policy_reaches_github_or_says_why_not(
        self, org: Org, plan: str
    ) -> None:
        github_map = load("canonical__github/policy.map.yaml")
        ctx = MapContext(
            PACK_VERSION,
            {"target": {"plan": plan, **TARGET}},
            {"github_handles": org.handles},
        )
        for policy, _, result in org.policy_results():
            if result.outcome is not Outcome.MAPPED:
                continue
            entity = canonical_entity(
                result,
                entity_id=eid("p", "policy", str(policy["id"])),
                source=source(str(policy["id"])),
            )
            [target] = apply_mapping_rules(github_map, entity.model_dump(mode="json"), ctx)
            assert target.outcome is not Outcome.FAILED, (policy["type_name"], target.reason)
            if target.outcome is Outcome.UNMAPPED or target.lowering == "gap":
                assert target.notes or target.requires, policy["type_name"]
                continue
            fragment = github_fragment(target)
            if isinstance(entity, PolicyIR) and isinstance(entity.rule, RequiredApprovals):
                [rule] = fragment.rules
                assert isinstance(rule, PullRequestRule)
                assert rule.parameters.required_approving_review_count == entity.rule.count


# The pack must hold no names from any organization it was tested against.
def recorded_names() -> set[str]:
    names: set[str] = set()
    for path in FIXTURES_DIR.glob("*.json"):
        text = path.read_text(encoding="utf-8")
        for key in ("name", "displayName", "uniqueName"):
            names |= set(re.findall(rf'"{key}": "([^"]+)"', text))
    # An org-level path starts with ADO's own _apis segment, not a project.
    names |= {project_of(name) for name in recordings("list_")} - {"_apis"}
    return {n for n in names if not n.startswith("Contoso ")}


# Recordings (fixtures/) and the eval datasets built from them (evals/, doc 10, 4.6) are data
# from the seeded org, so they hold its names; tests check them for real emails instead.
def pack_files() -> list[Path]:
    return sorted(
        p
        for p in SKILLS_DIR.rglob("*")
        if p.is_file()
        and not {"fixtures", "evals"} & set(p.parts)
        and p.suffix in {".md", ".yaml", ".json"}
    )


def test_pack_names_no_recorded_org_project_repo_or_person() -> None:
    names = recorded_names() - product_names()
    found = {
        (path.relative_to(SKILLS_DIR).as_posix(), name)
        for path in pack_files()
        for name in names
        if re.search(rf"(?<![\w.-]){re.escape(name)}(?![\w-])", path.read_text(encoding="utf-8"))
    }
    assert found == set()


# ADO's own product names (policy types, for example) are not organization data.
def product_names() -> set[str]:
    catalog = fixture("list_policy_types")["body"]["value"]
    return {t["displayName"] for t in catalog} | {t["description"] for t in catalog}


def test_recorded_names_are_found() -> None:
    names = recorded_names()
    repos = {r["name"] for name in recordings("list_repos") for r in fixture(name)["body"]["value"]}
    assert repos <= names
    assert json.dumps(sorted(names))
