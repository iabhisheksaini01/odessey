import re
from collections.abc import Mapping
from dataclasses import dataclass, field

from urmp_contracts.errors import SecretNotFoundError, SecretRefError
from urmp_contracts.secret_ref import SecretRef

ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]*")


# Local development only; deployed profiles use aws-sm (ADR-007).
@dataclass(frozen=True, slots=True)
class EnvSecretBackend:
    environ: Mapping[str, str] = field(repr=False)

    def fetch(self, ref: SecretRef) -> str:
        if not ENV_NAME.fullmatch(ref.path):
            raise SecretRefError(f"{ref}: env secret path must be an upper-case variable name")
        value = self.environ.get(ref.path, "")
        if not value:
            raise SecretNotFoundError(f"{ref}: variable is unset or empty")
        return value
