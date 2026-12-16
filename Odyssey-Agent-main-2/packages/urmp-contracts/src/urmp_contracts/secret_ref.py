import re
from dataclasses import dataclass
from typing import Self

from urmp_contracts.errors import SecretRefError

PREFIX = "secret://"
BACKEND = re.compile(r"[a-z][a-z0-9-]*")
PATH_SEGMENT = re.compile(r"[A-Za-z0-9_+=@-][A-Za-z0-9_+=.@-]*")


# Error messages never repeat the raw input: a malformed ref is often a pasted secret.
@dataclass(frozen=True, slots=True)
class SecretRef:
    backend: str
    path: str

    def __post_init__(self) -> None:
        if not BACKEND.fullmatch(self.backend):
            raise SecretRefError("secret ref backend must be lowercase letters, digits or '-'")
        if not all(PATH_SEGMENT.fullmatch(segment) for segment in self.path.split("/")):
            raise SecretRefError(
                "secret ref path must be '/'-separated names of letters, digits and _+=.@-, "
                "not starting with '.'"
            )

    @classmethod
    def parse(cls, raw: str) -> Self:
        if not raw.startswith(PREFIX):
            raise SecretRefError("secret ref must start with secret://")
        backend, _, path = raw.removeprefix(PREFIX).partition("/")
        return cls(backend, path)

    def __str__(self) -> str:
        return f"{PREFIX}{self.backend}/{self.path}"
