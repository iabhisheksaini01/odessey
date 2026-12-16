import json
from collections.abc import Sequence

from pydantic import BaseModel, Field, ValidationError
from urmp_contracts.base import ContractModel
from urmp_contracts.canonical.entity import CanonicalEntity
from urmp_contracts.errors import (
    ConfigError,
    ExtractionFailedError,
    InvalidIdError,
    describe_validation_error,
)
from urmp_contracts.ids import NonEmpty, parse_entity_id
from urmp_contracts.skills import LocalName, Skill, SkillOutput

from urmp_control.agents.catalog import catalog_entry
from urmp_control.agents.template import AgentRun, AgentSpec
from urmp_control.engines.mapping.dsl import MapFile
from urmp_control.extraction import extract_with_skill
from urmp_control.llm.gateway import SUBMIT_TOOL
from urmp_control.llm.types import JsonObject, Message

# The entity sub-agent (doc 10, 4.3 and 7.1; ADR-031): extracts one skill's records in one
# scope with the skill's read tools. Its fallback is the skill's deterministic extractor; a
# skill without one ends in EXTRACTION_FAILED.
ENTITY_AGENT = "entity_agent"


class EntityTask(ContractModel):
    skill: NonEmpty
    scope: dict[LocalName, NonEmpty] = Field(default_factory=dict)


def _task(skill: Skill, raw: JsonObject) -> EntityTask:
    try:
        task = EntityTask.model_validate(raw)
    except ValidationError as error:
        raise ConfigError(f"entity task: {describe_validation_error(error)}") from None
    if task.skill != skill.ref:
        raise ConfigError(f"entity task names {task.skill}, not {skill.ref}")
    return task


# References only: the skill's own instructions are in the system prompt. The id rule is the
# skill's, so the agent's records get the ids the extractor would give them.
def _task_message(skill: Skill, tenant: str, raw: JsonObject) -> Message:
    task = _task(skill, raw)
    front = skill.front_matter
    scope = json.dumps(task.scope, sort_keys=True)
    lines = [
        f"Extract every {front.entity} record in this scope: {scope}.",
        f"Read with your tools, then call {SUBMIT_TOOL} once with all the records.",
    ]
    if front.ids is not None:
        lines.append(
            f"Each record's source is provider {front.provider}, ref <source id>, skill "
            f"{skill.ref}. Its id is ent:{tenant}:{front.provider}:<scope>:{front.canonical}:"
            f"<source id>, where <scope> is {front.ids.scope} and <source id> is "
            f"{front.ids.source_id} of the object as a tool returned it ($.name means its name "
            "field). Percent-encode both; letters, digits and -._~ stay as they are."
        )
    return Message.user("\n".join(lines))


# Ids and sources are checked against the skill and tenant: the model copies them from tool
# output and the skill's rules, and a wrong one would merge two entities later.
def _record_problems(record: CanonicalEntity, skill: Skill, tenant: str) -> list[str]:
    front = skill.front_matter
    where = f"record {record.id}"
    problems: list[str] = []
    if (record.source.provider, record.source.skill) != (front.provider, skill.ref):
        problems.append(f"{where}: source must name provider {front.provider} and {skill.ref}")
    try:
        parts = parse_entity_id(record.id)
    except InvalidIdError as error:
        return [*problems, f"{where}: {error}"]
    expected = (tenant, front.provider, front.canonical, record.source.ref)
    if (parts.tenant, parts.provider, parts.entity, parts.source_id) != expected:
        problems.append(
            f"{where}: id must carry tenant {tenant}, provider {front.provider}, entity "
            f"{front.canonical} and the source ref as its source id"
        )
    return problems


def entity_agent_spec(
    skill: Skill, map_file: MapFile | None, *, tenant: str, pack_version: str
) -> AgentSpec:
    if (skill.extractor is None) != (map_file is None):
        raise ConfigError(f"{skill.ref}: pass the records map exactly when the skill has one")

    def records_valid(result: BaseModel) -> Sequence[str]:
        records = result.records if isinstance(result, SkillOutput) else ()
        return [
            problem
            for record in records
            if isinstance(record, CanonicalEntity)
            for problem in _record_problems(record, skill, tenant)
        ]

    async def fallback(run: AgentRun, raw: JsonObject, reason: str) -> BaseModel:
        if map_file is None:
            raise ExtractionFailedError(f"{skill.ref}: {reason}; the skill has no extractor")
        task = _task(skill, raw)
        return await extract_with_skill(
            skill, map_file, task.scope, run.tools, tenant=tenant, pack_version=pack_version,
        )  # fmt: skip

    return AgentSpec(
        agent=ENTITY_AGENT,
        model_alias=catalog_entry(ENTITY_AGENT).model_alias,
        task_message=lambda raw: _task_message(skill, tenant, raw),
        fallback=fallback,
        validators=(records_valid,),
    )
