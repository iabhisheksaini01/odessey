from typing import Annotated

from pydantic import AwareDatetime, Field

from urmp_contracts.base import ContractModel
from urmp_contracts.human import MAX_REASON, Principal
from urmp_contracts.ids import NonEmpty

SCOPE_DECISION = "dec:scope"
ALL = "all"
SELECTED = "selected"


# One object a human left out of the migration before the plan (ADR-079): the target skill's
# entity and the reconcile key, as the org DAG names it.
class ScopeExclusion(ContractModel):
    entity: NonEmpty
    key: NonEmpty
    by: Principal
    reason: Annotated[str, Field(min_length=1, max_length=MAX_REASON)]
    at: AwareDatetime

    def sealed(self) -> str:
        return f"{self.entity}:{self.key}"
