from dataclasses import replace
from typing import Any

import pytest
from ado_replay import AdoReplay, replayed
from extraction_rig import (
    PACK,
    REPO_RECORDINGS,
    REPO_SKILL,
    TENANT,
    gateway_tools,
    recorded_items,
    recorded_project,
    records_map,
    routes,
)
from gateway_fakes import SCOPES
from pydantic import BaseModel, JsonValue, ValidationError
from urmp_contracts.canonical.code import Repository, RepositoryPurpose
from urmp_contracts.errors import ConfigError, ExtractionFailedError
from urmp_contracts.ids import make_entity_id, parse_entity_id
from urmp_contracts.skills import ExtractorTable, PrincipalRef, SkillOutput
from urmp_control.engines.mapping.dsl import MapFile, MappingError, MapRule
from urmp_control.extraction import (
    Extraction,
    ToolRefusedError,
    build_table,
    extract_mapped,
    extract_with_skill,
    item_key,
)
from urmp_control.gateway_client import GatewayToolFailedError, GatewayTools
from urmp_control.llm.types import JsonObject

pytestmark = pytest.mark.unit

PROJECT = recorded_project("list_repos")
SCOPE = {"project": PROJECT}


def replay() -> AdoReplay:
    return AdoReplay(routes(*REPO_RECORDINGS))


async def extract(
    handler: AdoReplay,
    scope: dict[str, str] = SCOPE,
    map_file: MapFile | None = None,
    prefetched: dict[str, list[dict[str, Any]]] | None = None,
    **changes: Any,
) -> list[Repository]:
    skill = replace(REPO_SKILL, **changes) if changes else REPO_SKILL
    failure: Exception | None = None
    # Raised outside the in-process app, whose task group would wrap the error in a group.
    async with gateway_tools(handler) as tools:
        try:
            output = await extract_with_skill(
                skill,
                map_file or records_map(REPO_SKILL),
                scope,
                tools,
                tenant=TENANT,
                pack_version=PACK.version,
                prefetched=prefetched,
            )
        except Exception as error:
            failure = error
    if failure is not None:
        raise failure
    assert isinstance(output, SkillOutput)
    records = [r for r in output.records if isinstance(r, Repository)]
    assert len(records) == len(output.records)
    return records


class TestRepoSkill:
    async def test_every_listed_repository_becomes_a_record(self) -> None:
        records = await extract(replay())
        assert sorted(r.name for r in records) == sorted(
            i["name"] for i in recorded_items("list_repos")
        )

    async def test_records_carry_ids_and_sources_from_the_skill(self) -> None:
        listed = {i["id"]: i for i in recorded_items("list_repos")}
        for record in await extract(replay()):
            parts = parse_entity_id(record.id)
            assert parts.source_id in listed
            assert record.id == make_entity_id(
                tenant=TENANT,
                provider=REPO_SKILL.front_matter.provider,
                scope=listed[parts.source_id]["project"]["id"],
                entity="repository",
                source_id=parts.source_id,
            )
            assert (record.source.provider, record.source.ref, record.source.skill) == (
                REPO_SKILL.front_matter.provider,
                parts.source_id,
                REPO_SKILL.ref,
            )

    async def test_wiki_table_sets_the_purpose(self) -> None:
        wiki_repos = {
            w["repositoryId"] for w in recorded_items("list_wikis") if w["type"] == "projectWiki"
        }
        assert wiki_repos
        for record in await extract(replay()):
            expected = (
                RepositoryPurpose.PROJECT_WIKI
                if parse_entity_id(record.id).source_id in wiki_repos
                else RepositoryPurpose.CODE
            )
            assert record.purpose is expected

    async def test_map_sees_the_arguments_of_the_call_it_maps(self) -> None:
        emit = {
            "entity": "repository",
            "name": "$.name",
            "project": "$.call.project",
            "size_bytes": "$.size",
        }
        records = await extract(replay(), map_file=one_rule_map(emit))
        assert records
        assert {r.project for r in records} == {PROJECT}

    async def test_calls_go_through_the_gateway_with_the_task_scope(self) -> None:
        handler = replay()
        await extract(handler)
        paths = [r.url.path for r in handler.requests]
        # The list, the wikis, then the LFS read: the list again and each readable repository's
        # .gitattributes (ADR-070).
        assert len(paths) == 6
        assert all(f"/{PROJECT}/" in path for path in paths)


def one_rule_map(emit: dict[str, Any]) -> MapFile:
    rule = MapRule.model_validate({"id": "repo#only", "emit": emit, "lowering": "native"})
    return records_map(REPO_SKILL).model_copy(update={"rules": (rule,)})


# A bulk job's rows stand in for their call's response (ADR-044); the other calls are made.
class Recorded:
    def __init__(self, tools: GatewayTools) -> None:
        self.tools = tools
        self.names: list[str] = []

    async def call(self, name: str, arguments: JsonObject) -> JsonObject:
        self.names.append(name)
        return await self.tools.call(name, arguments)


async def extract_prefetched(prefetched: dict[str, Any]) -> tuple[list[str], BaseModel]:
    async with gateway_tools(replay()) as tools:
        recorded = Recorded(tools)
        output = await extract_with_skill(
            REPO_SKILL, records_map(REPO_SKILL), SCOPE, recorded,
            tenant=TENANT, pack_version=PACK.version, prefetched=prefetched,
        )  # fmt: skip
    return recorded.names, output


# Two entities may read one API (branch and push policies): each skill's extractor keeps the
# rows its `where` selects (ADR-047).
class TestWhere:
    async def test_only_the_rows_the_skill_selects_are_mapped(self) -> None:
        assert REPO_SKILL.extractor is not None
        records = REPO_SKILL.extractor.records.model_copy(
            update={"where": {"$.is_disabled": False}}
        )
        extractor = REPO_SKILL.extractor.model_copy(update={"records": records})
        kept = await extract(replay(), extractor=extractor)
        everything = await extract(replay())
        assert {r.name for r in kept} == {r.name for r in everything if not r.is_disabled}
        assert len(kept) < len(everything)


# A table of principal references: each row becomes the {kind, id} of the identity or group
# record its own skill extracts, so a policy can name its reviewers (ADR-047).
class TestPrincipalTables:
    def test_rows_become_principal_references(self) -> None:
        ref = PrincipalRef(kind="$.kind", scope="$.scope", source_id="$.origin_id")
        table = ExtractorTable.model_validate(
            {"from": "reviewers", "key": "$.id", "unique": True, "principal": ref}
        )
        rows: dict[str, list[dict[str, JsonValue]]] = {
            "reviewers": [
                {"id": "v-1", "kind": "identity", "scope": "aad", "origin_id": "o-1"},
                {"id": "v-2", "kind": "group", "scope": "p-1", "origin_id": "o-2"},
            ]
        }
        built = build_table(table, rows, tenant=TENANT, provider="azure-devops")
        assert built == {
            "v-1": {"kind": "identity", "id": make_entity_id(
                tenant=TENANT, provider="azure-devops", scope="aad", entity="identity",
                source_id="o-1")},
            "v-2": {"kind": "group", "id": make_entity_id(
                tenant=TENANT, provider="azure-devops", scope="p-1", entity="group",
                source_id="o-2")},
        }  # fmt: skip

    def test_a_row_that_is_not_a_user_or_group_is_refused(self) -> None:
        ref = PrincipalRef(kind="$.kind", scope="$.scope", source_id="$.origin_id")
        table = ExtractorTable.model_validate(
            {"from": "reviewers", "key": "$.id", "unique": True, "principal": ref}
        )
        rows: dict[str, list[dict[str, JsonValue]]] = {
            "reviewers": [{"id": "v-1", "kind": "other", "scope": "other", "origin_id": "x"}]
        }
        with pytest.raises(MappingError, match="not identity or group"):
            build_table(table, rows, tenant=TENANT, provider="azure-devops")

    def test_a_principal_table_is_keyed_uniquely(self) -> None:
        ref = {"kind": "$.kind", "scope": "$.scope", "source_id": "$.origin_id"}
        with pytest.raises(ValidationError, match="unique"):
            ExtractorTable.model_validate({"from": "reviewers", "key": "$.id", "principal": ref})


# One row may map to several records (a policy with several scopes): each gets its position in
# its source id, so no two records share an id (ADR-047).
async def test_records_from_one_row_get_distinct_ids() -> None:
    twice = MapFile.model_validate(
        {
            "from": "ado.git.list_repos",
            "to": "canonical",
            "each": {"path": "$.copies", "as": "copy"},
            "signature": "repo",
            "rules": [
                {
                    "id": "repo#copy",
                    "emit": {"entity": "repository", "name": "$.name", "project": "$.project_name",
                             "size_bytes": 1},
                    "lowering": "native",
                }
            ],
        }
    )  # fmt: skip
    repo: JsonObject = {
        "id": "11111111-1111-1111-1111-111111111111",
        "name": "repo-a",
        "project_id": "22222222-2222-2222-2222-222222222222",
        "project_name": "project-a",
        "copies": [1, 2],
    }
    body: JsonObject = {"status": "ok", "data": {"items": [repo]}, "ledger_id": "1"}
    wikis: JsonObject = {"status": "ok", "data": {"items": []}, "ledger_id": "2"}
    output = await extract_with_skill(
        REPO_SKILL,
        twice,
        SCOPE,
        Answers(body, wikis, NO_LFS),
        tenant=TENANT,
        pack_version=PACK.version,
    )
    assert isinstance(output, SkillOutput)
    ids = [r.id for r in output.records]
    assert len(ids) == len(set(ids)) == 2
    assert [r.source.ref for r in output.records] == [f"{repo['id']}:0", f"{repo['id']}:1"]


class TestPrefetched:
    async def test_prefetched_rows_replace_their_call(self) -> None:
        async with gateway_tools(replay()) as tools:
            listed = await tools.call("ado.git.list_repos", dict(SCOPE))
        data = listed["data"]
        assert isinstance(data, dict)
        names, output = await extract_prefetched({"repos": data["items"]})
        assert names == ["ado.wiki.list_wikis", "ado.git.list_lfs_usage"]
        assert output == (await extract_prefetched({}))[1]

    async def test_a_call_without_prefetched_rows_is_made(self) -> None:
        names, _ = await extract_prefetched({"wikis": []})
        assert names == ["ado.git.list_repos", "ado.git.list_lfs_usage"]


class TestFailures:
    async def test_missing_input_is_a_caller_error(self) -> None:
        with pytest.raises(ConfigError, match="needs project"):
            await extract(replay(), scope={})

    async def test_skill_without_an_extractor_fails_extraction(self) -> None:
        with pytest.raises(ExtractionFailedError, match="declares no extractor"):
            await extract(replay(), extractor=None)

    # The gateway's code goes with it, so the run escalates SCOPE_DENIED as SCOPE_DENIED
    # (doc 10, 5.2; ADR-036).
    async def test_refused_call_fails_extraction_with_its_code(self) -> None:
        denied = {"project": str(SCOPES.denied[0].project)}
        with pytest.raises(ToolRefusedError, match=r"ado\.git\.list_repos: SCOPE_DENIED") as caught:
            await extract(replay(), scope=denied)
        assert isinstance(caught.value, ExtractionFailedError)
        assert caught.value.tool_error.code == "SCOPE_DENIED"

    async def test_retryable_tool_error_is_raised_for_the_activity(self) -> None:
        throttled = replayed("list_repos")
        throttled.status_code = 429
        throttled.headers["Retry-After"] = "7"
        handler = AdoReplay(
            {**routes(*REPO_RECORDINGS), **{path: throttled for path in routes("list_repos")}}
        )
        with pytest.raises(GatewayToolFailedError) as caught:
            await extract(handler)
        assert caught.value.tool_error.code == "RATE_LIMITED"

    async def test_item_that_does_not_map_fails_extraction(self) -> None:
        partial = one_rule_map({"entity": "repository", "name": "$.name"})
        with pytest.raises(ExtractionFailedError, match=r"did not map: ado\.git\.repository"):
            await extract(replay(), map_file=partial)

    async def test_map_for_another_entity_fails_extraction(self) -> None:
        other = one_rule_map({"entity": "team", "name": "$.name"})
        with pytest.raises(ExtractionFailedError):
            await extract(replay(), map_file=other)


# The LFS read's answer when no repository uses LFS (ADR-070).
NO_LFS: JsonObject = {"status": "ok", "data": {"items": []}, "ledger_id": "3"}


class Answers:
    def __init__(self, *bodies: JsonObject) -> None:
        self.bodies = list(bodies)

    async def call(self, name: str, arguments: JsonObject) -> JsonObject:
        return self.bodies.pop(0)


async def extract_from(*bodies: JsonObject) -> None:
    await extract_with_skill(
        REPO_SKILL,
        records_map(REPO_SKILL),
        SCOPE,
        Answers(*bodies),
        tenant=TENANT,
        pack_version=PACK.version,
    )


class TestResponses:
    async def test_artifact_response_fails_extraction(self) -> None:
        artifact: JsonObject = {
            "status": "ok",
            "artifact": {"uri": "s3://bucket/key", "count": 5000},
            "ledger_id": "1",
        }
        with pytest.raises(ExtractionFailedError, match="no inline data"):
            await extract_from(artifact)

    async def test_rows_that_are_not_a_list_of_objects_fail_extraction(self) -> None:
        body: JsonObject = {"status": "ok", "data": {"items": ["a"]}, "ledger_id": "1"}
        with pytest.raises(ExtractionFailedError, match=r"\$\.items is not a list of objects"):
            await extract_from(body)


def repo_row(n: int, **extra: JsonValue) -> JsonObject:
    return {
        "id": f"11111111-1111-1111-1111-{n:012d}",
        "name": f"repo-{n}",
        "project_id": "22222222-2222-2222-2222-222222222222",
        "project_name": "project-a",
        "size": n,
        **extra,
    }


def two_repos(*rows: JsonObject) -> Answers:
    body: JsonObject = {"status": "ok", "data": {"items": list(rows)}, "ledger_id": "1"}
    wikis: JsonObject = {"status": "ok", "data": {"items": []}, "ledger_id": "2"}
    return Answers(body, wikis, NO_LFS)


def map_of(*rules: dict[str, Any]) -> MapFile:
    return MapFile.model_validate(
        {"from": "ado.git.list_repos", "to": "canonical", "signature": "repo", "rules": list(rules)}
    )


REPO_EMIT = {"entity": "repository", "name": "$.name", "project": "$.project_name",
             "size_bytes": "$.size"}  # fmt: skip


async def mapped(
    map_file: MapFile, *rows: JsonObject, context: dict[str, JsonValue] | None = None
) -> Extraction:
    return await extract_mapped(
        REPO_SKILL, map_file, SCOPE, two_repos(*rows), tenant=TENANT,
        pack_version=PACK.version, context=context,
    )  # fmt: skip


# Doc 10, 8.1 (ADR-051): an item the maps cannot record is queued, never dropped, and the
# skill's other records are kept.
class TestMapped:
    async def test_each_record_keeps_the_rules_it_came_from(self) -> None:
        rules = {"id": "repo#all", "emit": REPO_EMIT, "lowering": "native"}
        extraction = await mapped(map_of(rules), repo_row(1))
        (record,) = extraction.output.records  # type: ignore[attr-defined]
        assert extraction.rules == {record.id: (f"repo#all@{PACK.version}",)}
        assert extraction.issues == ()

    async def test_an_item_no_rule_maps_is_queued_unmapped_and_the_rest_kept(self) -> None:
        only_big = {"id": "repo#big", "match": {"$.size": {"gt": 1}}, "emit": REPO_EMIT,
                    "lowering": "native"}  # fmt: skip
        extraction = await mapped(map_of(only_big), repo_row(1), repo_row(2))
        assert [r.name for r in extraction.output.records] == ["repo-2"]  # type: ignore[attr-defined]
        (issue,) = extraction.issues
        assert (issue.kind, issue.source_signature, issue.item) == ("unmapped", "repo", repo_row(1))
        assert issue.item_key == item_key(repo_row(1), dict(SCOPE), 0)

    async def test_an_invalid_record_is_mapping_failed_and_the_rest_kept(self) -> None:
        sized = {"id": "repo#sized", "emit": {**REPO_EMIT, "size_bytes": "$.size"},
                 "lowering": "native"}  # fmt: skip
        extraction = await mapped(map_of(sized), repo_row(1), repo_row(2, size="big"))
        assert [r.name for r in extraction.output.records] == ["repo-1"]  # type: ignore[attr-defined]
        (issue,) = extraction.issues
        assert (issue.kind, issue.item["name"]) == ("mapping_failed", "repo-2")
        assert issue.detail is not None
        assert "size_bytes" in issue.detail

    async def test_a_rule_that_cannot_render_is_mapping_failed(self) -> None:
        broken = {"id": "repo#broken", "emit": {**REPO_EMIT, "name": "lookup('nosuch', $.id)"},
                  "lowering": "native"}  # fmt: skip
        (issue,) = (await mapped(map_of(broken), repo_row(1))).issues
        assert issue.kind == "mapping_failed"
        assert issue.detail is not None
        assert issue.detail.startswith("repo#broken")

    # ADR-052: the Mapping Agent gets what the matching rules built and the call's arguments.
    async def test_a_queued_item_carries_its_call_and_what_the_rules_built(self) -> None:
        sized = {"id": "repo#sized", "emit": {"size_bytes": "$.size"}, "lowering": "native",
                 "continue": True}  # fmt: skip
        (issue,) = (await mapped(map_of(sized), repo_row(3))).issues
        assert (issue.kind, issue.call, issue.emitted) == (
            "unmapped",
            dict(SCOPE),
            {"size_bytes": 3},
        )
        assert issue.record_id is None

    async def test_an_item_the_unmapped_form_records_is_queued_with_its_record(self) -> None:
        form = map_of({"id": "repo#big", "match": {"$.size": {"gt": 5}}, "emit": REPO_EMIT,
                       "lowering": "native"}).model_copy(
            update={"unmapped": {**REPO_EMIT, "name": "unmapped-$.name"}}
        )  # fmt: skip
        extraction = await mapped(form, repo_row(1))
        (record,) = extraction.output.records  # type: ignore[attr-defined]
        (issue,) = extraction.issues
        assert (issue.kind, issue.record_id, record.name) == (
            "unmapped",
            record.id,
            "unmapped-repo-1",
        )

    async def test_the_agents_fallback_keeps_an_item_its_unmapped_form_recorded(self) -> None:
        big = {"id": "repo#big", "match": {"$.size": {"gt": 5}}, "emit": REPO_EMIT,
               "lowering": "native"}  # fmt: skip
        form = map_of(big).model_copy(update={"unmapped": REPO_EMIT})
        output = await extract_with_skill(
            REPO_SKILL, form, SCOPE, two_repos(repo_row(1)), tenant=TENANT,
            pack_version=PACK.version,
        )  # fmt: skip
        assert len(output.records) == 1  # type: ignore[attr-defined]

    async def test_when_reads_the_runs_context(self) -> None:
        emu = {"id": "repo#emu", "when": {"target.emu": True},
               "emit": {**REPO_EMIT, "name": "emu-$.name"}, "lowering": "native"}  # fmt: skip
        other = {"id": "repo#other", "emit": REPO_EMIT, "lowering": "native"}
        on = await mapped(map_of(emu, other), repo_row(1), context={"target": {"emu": True}})
        off = await mapped(map_of(emu, other), repo_row(1), context={"target": {"emu": False}})
        assert [r.name for r in on.output.records] == ["emu-repo-1"]  # type: ignore[attr-defined]
        assert [r.name for r in off.output.records] == ["repo-1"]  # type: ignore[attr-defined]


# One row may yield several items (a policy with several scopes): each keeps its own queue key.
def test_an_item_key_is_distinct_per_position_and_call() -> None:
    row = repo_row(1)
    keys = {item_key(row, {"project": "a"}, 0), item_key(row, {"project": "a"}, 1),
            item_key(row, {"project": "b"}, 0)}  # fmt: skip
    assert len(keys) == 3
    assert item_key(row, {"project": "a"}, 0) == item_key(dict(row), {"project": "a"}, 0)
