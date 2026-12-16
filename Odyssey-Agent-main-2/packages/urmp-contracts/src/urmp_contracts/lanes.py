from pathlib import Path
from typing import Annotated, Literal, Self

import yaml
from pydantic import Field, JsonValue, ValidationError, model_validator

from urmp_contracts.base import ContractModel
from urmp_contracts.errors import ConfigError, describe_validation_error
from urmp_contracts.ids import NonEmpty

# The lane rules (doc 10, 10.2; ADR-058): pack data, so a client's lane criteria change without
# a code change. The first rule whose conditions all match a repository's facts decides; the last
# rule has no conditions, so every repository gets a lane.
LANES_FILE = Path("plan") / "lanes.yaml"
Lane = Literal["express", "assisted", "expert"]
FACTS = frozenset({"disabled_source", "gap", "emulated", "pending", "decisions", "native"})


class LaneRule(ContractModel):
    lane: Lane
    when: dict[NonEmpty, JsonValue] = Field(default_factory=dict)
    why: NonEmpty

    @model_validator(mode="after")
    def _known_facts(self) -> Self:
        unknown = sorted(set(self.when) - FACTS)
        if unknown:
            raise ValueError(f"unknown repository facts: {', '.join(unknown)}")
        return self


class LaneRules(ContractModel):
    rules: Annotated[tuple[LaneRule, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def _last_matches_all(self) -> Self:
        if self.rules[-1].when:
            raise ValueError("the last lane rule has no conditions, so every repository has a lane")
        return self


def load_lane_rules(root: Path) -> LaneRules:
    path = root / LANES_FILE
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"the pack has no lane rules ({LANES_FILE})") from None
    except yaml.YAMLError as error:
        raise ConfigError(f"{LANES_FILE} is not YAML: {error}") from None
    try:
        return LaneRules.model_validate(raw)
    except ValidationError as error:
        raise ConfigError(f"{LANES_FILE}: {describe_validation_error(error)}") from None
