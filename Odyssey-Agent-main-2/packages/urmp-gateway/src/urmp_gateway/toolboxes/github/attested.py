import csv
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import ValidationError
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import Role
from urmp_contracts.errors import ConfigError
from urmp_contracts.tools.github import AttestedLogin, AttestedLogins, AttestedLookupArgs

from urmp_gateway.pipeline.scope import Scope
from urmp_gateway.registry import ToolContext, tool

# Step 3 of identity resolution (doc 10, 8.3; ADR-053): logins the platform lead attests for
# source addresses, from a CSV the gateway loads at start. The file holds people's addresses, so
# it is outside every repository and only the asked addresses leave the gateway.
HEADER = ("ado_email", "github_login")


@dataclass(frozen=True, slots=True)
class AttestedMap:
    logins: Mapping[str, str] = field(default_factory=dict)
    available: bool = False

    @classmethod
    def load(cls, path: Path | None) -> "AttestedMap":
        if path is None:
            return cls()
        try:
            with path.open(encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
        except OSError as error:
            raise ConfigError(f"attested identities: {type(error).__name__}") from None
        return cls(_logins(rows), available=True)

    def lookup(self, emails: Iterable[str]) -> list[AttestedLogin]:
        wanted = sorted({email.lower() for email in emails})
        return [AttestedLogin(email=e, login=self.logins[e]) for e in wanted if e in self.logins]


# Line numbers only in errors: a value is a person's address.
def _logins(rows: list[dict[str, str]]) -> dict[str, str]:
    logins: dict[str, str] = {}
    for number, row in enumerate(rows, start=2):
        if set(HEADER) - set(row):
            raise ConfigError(f"attested identities need columns {', '.join(HEADER)}")
        try:
            entry = AttestedLogin(email=row["ado_email"].strip(), login=row["github_login"].strip())
        except ValidationError:
            raise ConfigError(f"attested identities line {number} is not valid") from None
        email = entry.email.lower()
        if logins.get(email, entry.login) != entry.login:
            raise ConfigError(f"attested identities line {number} gives an address two logins")
        logins[email] = entry.login
    return logins


def attested_scope(args: AttestedLookupArgs) -> Scope:
    return Scope(provider="github", org=args.org)


async def lookup_fn(ctx: ToolContext, args: AttestedLookupArgs) -> AttestedLogins:
    attested = ctx.attested_map
    return AttestedLogins(available=attested.available, items=tuple(attested.lookup(args.emails)))


# Scoped to the target org the logins belong to; it reads no API, so it spends the read budget
# of none.
lookup = tool(
    name="identity.attested.lookup",
    description=(
        "Looks up the GitHub logins the platform lead attests for source addresses. available is"
        " false when no attested file is configured."
    ),
    domain=Domain.IDENTITY,
    role=Role.READ,
    input_model=AttestedLookupArgs,
    output_model=AttestedLogins,
    endpoint_class="github.rest.read",
    scope=attested_scope,
)(lookup_fn)
