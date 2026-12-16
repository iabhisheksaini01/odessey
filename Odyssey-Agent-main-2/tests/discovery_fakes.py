import asyncio
import json
import shutil
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType
from typing import Any

import httpx
import yaml
from eval_rig import SkillRecordings, expected_output
from extraction_rig import PACK, REPO_SKILL
from llm_fakes import said, submit
from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.checklist import asked_item
from urmp_contracts.discovery import DiscoveryResult, DomainResult, ExtractionMode
from urmp_contracts.domains import OrgEvidence, load_domain_catalog
from urmp_contracts.envelopes import ArtifactRef
from urmp_contracts.foundation import FoundationSpec
from urmp_contracts.modes import ModeEvidence
from urmp_contracts.plan_review import PlanEvidence
from urmp_contracts.providers import REGIONS_FILE, load_ado_regions
from urmp_contracts.settings import TargetBaseline, TargetProperty
from urmp_contracts.skill_pack import SkillPack, load_skill_pack
from urmp_contracts.skills import EvalCase, Skill
from urmp_contracts.target_snapshot import TargetEvidence
from urmp_contracts.topology import TopologyEvidence
from urmp_control.agents.domain_supervisor import EVIDENCE_ORIGIN as MODE_ORIGIN
from urmp_control.agents.investigator import RECORD_ORIGIN
from urmp_control.agents.mapping import ITEM_ORIGIN
from urmp_control.agents.org_supervisor import EVIDENCE_ORIGIN as ORG_ORIGIN
from urmp_control.agents.plan_reviewer import EVIDENCE_ORIGIN as REVIEW_ORIGIN
from urmp_control.agents.target_supervisor import EVIDENCE_ORIGIN as TARGET_ORIGIN
from urmp_control.agents.topology import EVIDENCE_ORIGIN
from urmp_control.evals import EVAL_TENANT
from urmp_control.llm.gateway import ChatProvider
from urmp_control.llm.types import (
    ChatRequest,
    ChatResponse,
    JsonObject,
    Text,
    ToolCall,
    ToolReply,
)
from urmp_control.org_plan import source_skills
from urmp_control.storage.artifacts import Rows

# The scripted model for WF1 runs (doc 10, 5.1): shared by the in-process rig and the worker
# process that the kill tests start, so both see the same model. Scopes are the repo skill's
# eval cases, read from the pack.

TENANT = "contoso-poc"
assert REPO_SKILL.evals is not None
CASES: tuple[EvalCase, ...] = REPO_SKILL.evals.cases
SCOPES = tuple(dict(case.scope) for case in CASES)
REGIONS = load_ado_regions(PACK.root / REGIONS_FILE)
DOMAINS = load_domain_catalog(PACK.root, REPO_SKILL.front_matter.provider)
# The target foundation the runs check (doc 10, 6.3; ADR-043). The sandbox org is in the test
# gateway's allow-list; the target fake decides whether it exists.
FOUNDATION = FoundationSpec(
    org="contoso-target",
    baseline=TargetBaseline(),
    custom_properties=(
        TargetProperty(
            name="ado_project",
            value_type="single_select",
            description="Azure DevOps project the repository came from",
            values_from="projects",
        ),
        TargetProperty(
            name="urmp_managed", value_type="true_false", description="Managed by the platform"
        ),
    ),
    sandbox_org="contoso-sandbox",
)


# The artifact reader for runs that start no bulk job: any read fails the test.
class NoArtifacts:
    async def rows(self, ref: ArtifactRef) -> Rows:
        raise AssertionError(f"read {ref.key}, but no bulk job was started")

    async def write_rows(self, key: str, rows: Rows) -> ArtifactRef:
        raise AssertionError(f"wrote {key}, but this test writes no artifact")


# The workflow-mechanics tests (decision rounds, retries, kills) run on the repo skill alone, as
# they did before the pack had other source skills; the coverage tests run the whole pack.
def without_other_sources(pack: SkillPack) -> SkillPack:
    provider = REPO_SKILL.front_matter.provider
    others = {s.ref for s in source_skills(pack, provider).values() if s.ref != REPO_SKILL.ref}
    return replace(pack, skills=MappingProxyType(
        {ref: skill for ref, skill in pack.skills.items() if ref not in others}
    ))  # fmt: skip


REPO_PACK = without_other_sources(PACK)


# A copy of the pack on disk with no source skill but the repo skill, for a worker that loads its
# pack from a path.
def repo_pack_on_disk(tmp_path: Path) -> Path:
    root = shutil.copytree(PACK.root, tmp_path / "skills")
    provider = REPO_SKILL.front_matter.provider
    for skill in source_skills(PACK, provider).values():
        if skill.ref != REPO_SKILL.ref:
            shutil.rmtree(root / skill.folder.relative_to(PACK.root))
    return root


def agentic_pack(tmp_path: Path) -> SkillPack:
    root = repo_pack_on_disk(tmp_path)
    skill_md = root / REPO_SKILL.folder.relative_to(PACK.root) / "SKILL.md"
    text = skill_md.read_text("utf-8")
    skill_md.write_text(text.replace("extract_mode: deterministic", "extract_mode: agentic"))
    return load_skill_pack(root)


# The repo pack with a first rule that leaves disabled repositories unmapped under topology A,
# so a run has an item for the mapping queue and the rule reads the run's saved context (doc 10,
# 8.1; ADR-051). The seeded org has one disabled repository; the rig's runs choose A.
def unmapping_pack(tmp_path: Path) -> SkillPack:
    root = repo_pack_on_disk(tmp_path)
    repo_map = root / "mappings" / "ado__canonical" / "repo.map.yaml"
    text = repo_map.read_text("utf-8")
    rule = """rules:
  - id: repo#disabled_unmapped
    match: { $.is_disabled: true }
    when: { topology.topology: A }
    emit: {}
    lowering: unmapped
    tests:
      - input: { is_disabled: true }
        context: { topology: { topology: A } }
        emit: {}
"""
    repo_map.write_text(text.replace("rules:\n", rule, 1))
    return load_skill_pack(root)


# The whole pack without one map rule, on disk: the doc's "no rule in the pack" case for the
# Mapping Agent (doc 10, 8.2; ADR-052).
def pack_without_rule(tmp_path: Path, map_name: str, rule_id: str) -> SkillPack:
    root = shutil.copytree(PACK.root, tmp_path / "skills")
    path = root / "mappings" / "ado__canonical" / map_name
    loaded = yaml.safe_load(path.read_text("utf-8"))
    kept = [rule for rule in loaded["rules"] if rule["id"] != rule_id]
    assert len(kept) == len(loaded["rules"]) - 1, f"{map_name} has no rule {rule_id}"
    path.write_text(yaml.safe_dump({**loaded, "rules": kept}, sort_keys=False), "utf-8")
    return load_skill_pack(root)


RESERVED: list[JsonValue] = [
    "**/CON", "**/CON.*", "**/PRN", "**/AUX", "**/NUL", "**/COM[1-9]", "**/LPT[1-9]",
]  # fmt: skip


def unmapped_quoted(request: ChatRequest) -> dict[str, Any] | None:
    quoted = quoted_evidence(request, ITEM_ORIGIN)
    return None if quoted is None else dict(json.loads(quoted))


# The scripted Mapping Agent: the doc's reserved-names proposal, built on what the rules emitted.
def mapping_proposal(request: ChatRequest, quoted: dict[str, Any]) -> ChatResponse:
    text = request.messages[0].blocks[0]
    assert isinstance(text, Text)
    signature = text.text.split("(signature ", 1)[1].split(")", 1)[0]
    project = quoted["call"].get("project", "the project")
    proposal: JsonObject = {
        "source_signature": signature,
        "proposed_ir": {**quoted["emitted"], "blocked_paths": RESERVED},
        "github_lowering": {"ruleset_rule": "file_path_restriction", "level": "organization",
                            "target": f"repositories with ado_project={project}"},
        "lowering": "emulated",
        "caveats": ["names with trailing spaces and some Unicode forms are not covered"],
        "confidence": 0.78,
        "evidence": ["github/code.ruleset: Gotchas, reserved names"],
        "reason": "GitHub has no reserved-names rule; path restriction globs emulate it.",
    }  # fmt: skip
    return said(submit(proposal, call_id="map-1"))


def tenant_output(case: EvalCase, skill: Skill = REPO_SKILL) -> dict[str, Any]:
    expected = expected_output(skill, case)
    assert isinstance(expected, dict)
    # Ids carry the tenant; the eval set is recorded for EVAL_TENANT.
    text = json.dumps(expected).replace(f'"ent:{EVAL_TENANT}:', f'"ent:{TENANT}:')
    records: list[dict[str, Any]] = json.loads(text)["records"]
    return {"records": records}


# What a run over the eval scopes extracts with every source skill of the pack (ADR-046): a
# project skill runs in every scope, an org-level skill once; a scope's records are its eval
# case's, or none when the skill has no case for it (a project with no such entity).
SOURCE_SKILLS = source_skills(PACK, REPO_SKILL.front_matter.provider)


def skill_cases(skill: Skill) -> tuple[EvalCase, ...]:
    assert skill.evals is not None
    return skill.evals.cases


def _run_records(skill: Skill) -> list[list[dict[str, Any]]]:
    # A skill of checklist questions alone extracts nothing (ADR-049).
    if skill.front_matter.asks_only():
        return []
    assert skill.extractor is not None
    if not skill.extractor.inputs:
        return [tenant_output(c, skill)["records"] for c in skill_cases(skill)]
    by_scope = {json.dumps(dict(c.scope), sort_keys=True): c for c in skill_cases(skill)}
    found = []
    for scope in SCOPES:
        case = by_scope.get(json.dumps(scope, sort_keys=True))
        found.append(tenant_output(case, skill)["records"] if case else [])
    return found


def expected_records() -> list[dict[str, Any]]:
    found = [r for s in SOURCE_SKILLS.values() for records in _run_records(s) for r in records]
    return sorted(found, key=lambda record: str(record["id"]))


def expected_by_domain() -> dict[str, tuple[int, int]]:
    counts: dict[str, tuple[int, int]] = {}
    for skill in SOURCE_SKILLS.values():
        sets, records = counts.get(skill.front_matter.domain, (0, 0))
        found = _run_records(skill)
        counts[skill.front_matter.domain] = (sets + len(found), records + sum(map(len, found)))
    return counts


# The items a clean run raises: each always question of the pack's source skills (ADR-049).
def expected_checklist() -> list[str]:
    return sorted(
        asked_item(skill.ref, question).id
        for skill in SOURCE_SKILLS.values()
        for question in skill.front_matter.checklist
        if question.when == "always"
    )


# The planned domains in the catalog's order, as the run discovers them.
def expected_domains() -> list[str]:
    planned = {s.front_matter.domain for s in SOURCE_SKILLS.values()}
    return sorted(planned, key=lambda d: (DOMAINS.domains[Domain(d)].order, str(d)))


def domain_result(result: DiscoveryResult, name: str) -> DomainResult:
    return next(d for d in result.domains if d.domain == name)


def reads(scope: dict[str, str]) -> ChatResponse:
    return said(
        ToolCall(name="ado-git-list_repos", arguments=dict(scope), id="t1"),
        ToolCall(name="ado-wiki-list_wikis", arguments=dict(scope), id="t2"),
    )


# Invocations run in parallel, so each reply is chosen by the scope the task message names: the
# model reads with both tools, then submits the expected records of that scope. delay stands in
# for the time a real model takes.
class ByScope:
    def __init__(self, delay: float = 0.0) -> None:
        self.calls: list[tuple[str, ChatRequest]] = []
        self.delay = delay

    async def chat(self, model: str, request: ChatRequest) -> ChatResponse:
        self.calls.append((model, request))
        if self.delay:
            await asyncio.sleep(self.delay)
        task = request.messages[0].blocks[0]
        assert isinstance(task, Text)
        case = next(c for c in CASES if json.dumps(dict(c.scope), sort_keys=True) in task.text)
        if len(request.messages) == 1:
            return reads(dict(case.scope))
        return said(submit(tenant_output(case)))


CLOSING = "\n</untrusted_source>"
NO_COMMITS = "no repository in it holds a commit"


# The evidence an agent quotes after its task, when it came from origin.
def quoted_evidence(request: ChatRequest, origin: str) -> str | None:
    opening = f'<untrusted_source origin="{origin}">\n'
    blocks = request.messages[0].blocks if request.messages else ()
    quoted = blocks[1] if len(blocks) > 1 else None
    if not isinstance(quoted, Text) or not quoted.text.startswith(opening):
        return None
    return quoted.text.removeprefix(opening).removesuffix(CLOSING)


# Quoted data from origin anywhere in the task, such as rule examples after the item.
def quoted_block(request: ChatRequest, origin: str) -> str | None:
    opening = f'<untrusted_source origin="{origin}">\n'
    blocks = request.messages[0].blocks if request.messages else ()
    for block in blocks:
        if isinstance(block, Text) and block.text.startswith(opening):
            return block.text.removeprefix(opening).removesuffix(CLOSING)
    return None


def topology_evidence(request: ChatRequest) -> TopologyEvidence | None:
    quoted = quoted_evidence(request, EVIDENCE_ORIGIN)
    return None if quoted is None else TopologyEvidence.model_validate_json(quoted)


def mode_evidence(request: ChatRequest) -> ModeEvidence | None:
    quoted = quoted_evidence(request, MODE_ORIGIN)
    return None if quoted is None else ModeEvidence.model_validate_json(quoted)


def org_evidence(request: ChatRequest) -> OrgEvidence | None:
    quoted = quoted_evidence(request, ORG_ORIGIN)
    return None if quoted is None else OrgEvidence.model_validate_json(quoted)


def target_evidence(request: ChatRequest) -> TargetEvidence | None:
    quoted = quoted_evidence(request, TARGET_ORIGIN)
    return None if quoted is None else TargetEvidence.model_validate_json(quoted)


# The scripted Target Supervisor (ADR-055): reads what the run needs, skips the rest.
def target_plan(evidence: TargetEvidence) -> dict[str, Any]:
    picks = [
        {"skill": c.skill, "read": c.required, "reason": f"scripted: desired {c.desired}"}
        for c in evidence.candidates
    ]
    return {"picks": picks, "summary": "scripted: read what the run plans"}


def unknown_record(request: ChatRequest) -> dict[str, Any] | None:
    quoted = quoted_evidence(request, RECORD_ORIGIN)
    return None if quoted is None else dict(json.loads(quoted))


def _listed_items(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, dict):
        items = content.get("items")
        if isinstance(items, list):
            return [i for i in items if isinstance(i, dict)]
        return [i for value in content.values() for i in _listed_items(value)]
    return []


# The scripted Unknown Investigator (ADR-050): it reads the installed extensions through the
# real gateway tool, then names the one whose publisher or id is the status genre, or answers
# unclear.
def investigation(request: ChatRequest, record: dict[str, Any]) -> ChatResponse:
    replies = [b for m in request.messages for b in m.blocks if isinstance(b, ToolReply)]
    if not replies:
        return said(ToolCall(name="ado-extensions-list_installed", arguments={}, id="inv-1"))
    genre = str(record.get("rule", {}).get("genre") or "").lower()
    match = next(
        (i for i in _listed_items(replies[-1].content)
         if genre and genre in (str(i.get("publisher_id", "")).lower(),
                                str(i.get("extension_id", "")).lower())),
        None,
    )  # fmt: skip
    finding: JsonObject
    if match is None:
        finding = {"classification": "unclear", "reason": "No installed extension matches."}
    else:
        producer = f"{match['publisher_id']}.{match['extension_id']}"
        finding = {
            "classification": "extension",
            "producer": producer,
            "evidence": [f"ado.extensions.list_installed: {producer} is installed"],
            "reason": "The status genre names an installed extension.",
        }
    return said(submit(finding, call_id="inv-2"))


# The scripted Org Supervisor: the catalog's order, or order for every domain, and a skip of
# each target in skips, citing the run's first evidence ref.
def org_proposal(
    evidence: OrgEvidence, skips: tuple[str, ...], order: int | None = None
) -> dict[str, Any]:
    cited = sorted(evidence.refs())[:1]
    return {
        "orders": [
            {"domain": d.domain, "order": order or d.order, "reason": "catalog order"}
            for d in evidence.planned()
        ],
        "skips": [{"target": t, "reason": "scripted", "evidence": cited} for t in skips],
        "summary": "scripted: the catalog's order",
    }


# The scripted domain supervisor: each candidate in mode when its skill supports it, else in its
# declared mode. The volume rule still judges the picks.
def mode_proposal(evidence: ModeEvidence, mode: ExtractionMode | None) -> dict[str, Any]:
    picks = []
    for c in evidence.candidates:
        pick = mode if mode in c.supported else c.declared
        picks.append({"invocation_id": c.invocation_id, "mode": pick, "reason": "scripted"})
    return {"picks": picks}


# The scripted Topology Agent: option A, with every project in which no repository holds a
# commit (or none could be read) suggested for exclusion, citing that project's reads.
def topology_proposal(evidence: TopologyEvidence) -> dict[str, Any]:
    left_out = [f for f in evidence.projects if not f.repositories_with_commits]
    cited = sorted({ref for f in left_out for ref in f.evidence}) or list(evidence.evidence)
    return {
        "recommended": "A",
        "reason": f"{len(evidence.links)} links join the projects; one org keeps them together.",
        "evidence": cited,
        "exceptions": [
            {"project": f.project.name, "suggest": "exclude", "reason": NO_COMMITS}
            for f in left_out
        ],
        "status": "needs_human_decision",
    }


# The Topology Agent's requests are answered here, or fail with failure, and so are the Org
# Supervisor's, with org_skips proposed, and the domain supervisor's, with mode where the skill
# supports it; every other request goes to the model the test scripted.
# The Plan Reviewer's evidence pack, when a request quotes one (ADR-061).
def plan_evidence(request: ChatRequest) -> PlanEvidence | None:
    quoted = quoted_evidence(request, REVIEW_ORIGIN)
    return None if quoted is None else PlanEvidence.model_validate_json(quoted)


# A reviewer that adds one finding when there is evidence, citing its first item.
def plan_review(evidence: PlanEvidence) -> dict[str, Any]:
    if not evidence.items:
        return {"summary": "nothing to add", "findings": []}
    first = evidence.items[0]
    finding = {"severity": "low", "domain": "planning", "evidence": [first.id],
               "issue": f"Look at {first.summary} first in the approval meeting.",
               "suggestion": "Agree an owner for it before wave 1."}  # fmt: skip
    return {"summary": "one finding added", "findings": [finding]}


class WithTopology:
    def __init__(
        self,
        model: ChatProvider,
        failure: Exception | None = None,
        mode: ExtractionMode | None = None,
        org_skips: tuple[str, ...] = (),
        org_order: int | None = None,
    ) -> None:
        self.model = model
        self.failure = failure
        self.mode = mode
        self.org_skips = org_skips
        self.org_order = org_order
        self.calls: list[ChatRequest] = []
        self.supervisor_calls: list[ChatRequest] = []
        self.org_calls: list[ChatRequest] = []
        self.investigator_calls: list[ChatRequest] = []
        self.mapping_calls: list[ChatRequest] = []
        self.target_calls: list[ChatRequest] = []
        self.review_calls: list[ChatRequest] = []

    async def chat(self, model: str, request: ChatRequest) -> ChatResponse:
        unmapped = unmapped_quoted(request)
        if unmapped is not None:
            self.mapping_calls.append(request)
            return mapping_proposal(request, unmapped)
        record = unknown_record(request)
        if record is not None:
            self.investigator_calls.append(request)
            return investigation(request, record)
        review = plan_evidence(request)
        if review is not None:
            self.review_calls.append(request)
            return said(submit(plan_review(review)))
        target = target_evidence(request)
        if target is not None:
            self.target_calls.append(request)
            return said(submit(target_plan(target)))
        org = org_evidence(request)
        if org is not None:
            self.org_calls.append(request)
            return said(submit(org_proposal(org, self.org_skips, self.org_order)))
        modes = mode_evidence(request)
        if modes is not None:
            self.supervisor_calls.append(request)
            return said(submit(mode_proposal(modes, self.mode)))
        evidence = topology_evidence(request)
        if evidence is None:
            return await self.model.chat(model, request)
        self.calls.append(request)
        if self.failure is not None:
            raise self.failure
        return said(submit(topology_proposal(evidence)))


# One project's wiki list answers a body that is not json: its read is UNREADABLE (ADR-049).
class UnreadableWikis(SkillRecordings):
    def __init__(self, project: str) -> None:
        super().__init__(REPO_SKILL)
        self.project = project

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/_apis/wiki/wikis") and f"/{self.project}/" in path:
            return httpx.Response(
                200, content=b"<not json>", headers={"content-type": "application/json"}
            )
        return super().__call__(request)
