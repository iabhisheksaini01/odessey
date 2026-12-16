from pathlib import Path

import pytest
from repo_layout import SKILLS_DIR
from urmp_contracts.errors import ConfigError
from urmp_contracts.lanes import LaneRules, load_lane_rules

pytestmark = pytest.mark.unit

# Doc 10, 10.2's lanes as pack data (ADR-058).


def test_the_pack_lanes_end_with_express_for_everything_else() -> None:
    rules = load_lane_rules(SKILLS_DIR).rules
    assert [r.lane for r in rules] == ["expert", "expert", "assisted", "assisted", "assisted",
                                       "express"]  # fmt: skip
    assert rules[-1].when == {}


def test_the_last_rule_must_match_every_repository() -> None:
    with pytest.raises(ValueError, match="no conditions"):
        LaneRules.model_validate({"rules": [{"lane": "express", "when": {"gap": 0}, "why": "w"}]})


def test_a_condition_names_a_known_fact() -> None:
    with pytest.raises(ValueError, match="unknown repository facts: stars"):
        LaneRules.model_validate({"rules": [{"lane": "expert", "when": {"stars": 5}, "why": "w"},
                                            {"lane": "express", "why": "w"}]})  # fmt: skip


def test_a_pack_without_lanes_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="no lane rules"):
        load_lane_rules(tmp_path)
