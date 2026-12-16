from typing import ClassVar

from pydantic import BaseModel, ConfigDict


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    # Set on each model exported as a JSON schema; see urmp_contracts.schemas and ADR-010.
    schema_version: ClassVar[str]
