import re
from typing import cast

import pytest
from extraction_rig import PACK
from repo_layout import REPO_ROOT
from temporalio.client import Client
from urmp_contracts.catalog import load_catalog
from urmp_contracts.human import Decision
from urmp_contracts.settings import load_settings
from urmp_control.cli import target_skills
from urmp_control.runs import Runs

pytestmark = pytest.mark.unit

EXAMPLE = REPO_ROOT / "config" / "profiles" / "example.yaml"
CATALOG = load_catalog(PACK.root)
WORKFLOWS = REPO_ROOT / "packages" / "urmp-control" / "src" / "urmp_control" / "temporal"


def _runs() -> Runs:
    settings = load_settings(EXAMPLE, {})
    return Runs(settings, cast(Client, None), catalog=CATALOG,
                skills=target_skills(PACK, settings))  # fmt: skip


def _ask(decision_id: str, *options: str) -> Decision:
    return Decision(id=decision_id, run_id="run_1", question="Which?", options=options,
                    default=options[0])  # fmt: skip


# Every decision id the workflows build has a kind in the catalog, so none reaches a person
# without what its options do.
def test_every_decision_the_workflows_raise_has_a_kind() -> None:
    ids = set()
    for path in WORKFLOWS.glob("*.py"):
        ids |= set(re.findall(r'f?"(dec:[a-z_]+)', path.read_text(encoding="utf-8")))
    ids |= {"dec:reconcile", "dec:source"}
    assert {i for i in ids if CATALOG.decision(i + ":x") is None} == set()


def test_the_longest_prefix_names_the_kind() -> None:
    titles = {i: k.title for i in ("dec:topology:project:p1", "dec:topology")
              if (k := CATALOG.decision(i)) is not None}  # fmt: skip
    assert titles == {"dec:topology:project:p1": "Where one project goes",
                      "dec:topology": "How projects map to GitHub organizations"}  # fmt: skip


def test_a_decision_shows_what_each_option_does() -> None:
    (view,) = [_runs()._explain(_ask("dec:exec:op:run_1:ab:1", "retry", "skip", "escalate"), None)]
    assert view.title == "A write failed"
    assert set(view.option_texts) == {"retry", "skip", "escalate"}


def test_a_conflict_shows_the_entity_skills_own_options() -> None:
    skill = target_skills(PACK, load_settings(EXAMPLE, {}))["integrations.webhook"]
    keys = tuple(o.key for o in skill.front_matter.conflict_options)
    view = _runs()._explain(_ask("dec:reconcile:abc", *keys), "integrations.webhook")
    assert view.option_texts == {o.key: o.text for o in skill.front_matter.conflict_options}


def test_an_option_the_decision_does_not_offer_is_not_shown() -> None:
    view = _runs()._explain(_ask("dec:topology:project:p1", "include", "exclude"), None)
    assert set(view.option_texts) == {"include", "exclude"}


def test_every_level_and_class_a_person_sees_has_a_name() -> None:
    assert set(CATALOG.levels) == set(range(12))
    assert set(CATALOG.classifications) == {"absent", "identical", "equivalent", "drift",
                                            "conflict"}  # fmt: skip
