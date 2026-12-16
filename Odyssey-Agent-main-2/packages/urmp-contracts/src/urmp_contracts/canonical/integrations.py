from datetime import date
from typing import Annotated, ClassVar, Literal

from pydantic import AfterValidator

from urmp_contracts.canonical.entity import CanonicalEntity, Domain, Principal, sorted_unique
from urmp_contracts.ids import NonEmpty

# What other systems hold to reach the organization, and what it calls out to (doc 10, 7.4;
# ADR-049). None of it moves: each record is inventory for cutover, when its owner re-creates it
# against GitHub. No secret is ever read into a record: not a token, a webhook's credentials or
# headers, nor a webhook URL's path or query, which can carry a token too.

Names = Annotated[tuple[NonEmpty, ...], AfterValidator(sorted_unique)]


class PersonalAccessToken(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.INTEGRATIONS
    schema_version: ClassVar[str] = "1.0.0"
    entity: Literal["personal_access_token"] = "personal_access_token"
    owner: Principal
    name: NonEmpty
    scopes: Names = ()
    # A token not limited to this organization reaches every organization its owner can.
    all_organizations: bool
    valid: bool
    expires: date


# 1.1.0 (ADR-076): the repository and branch filters, and the names of other filters, so the
# webhook that replaces a hook goes where its events came from.
class ServiceHook(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.INTEGRATIONS
    schema_version: ClassVar[str] = "1.1.0"
    entity: Literal["service_hook"] = "service_hook"
    project: NonEmpty | None = None
    publisher: NonEmpty
    event_type: NonEmpty
    consumer: NonEmpty
    action: NonEmpty
    enabled: bool
    target_host: NonEmpty | None = None
    # The names of the consumer inputs that are set, never their values.
    consumer_inputs: Names = ()
    repository: NonEmpty | None = None
    branch: NonEmpty | None = None
    # The names of the other publisher filters that are set, never their values.
    other_filters: Names = ()


class GitHubConnection(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.INTEGRATIONS
    schema_version: ClassVar[str] = "1.0.0"
    entity: Literal["github_connection"] = "github_connection"
    project: NonEmpty
    # The GitHub organization or user the connection reaches.
    name: NonEmpty
    authorization: NonEmpty
    valid: bool
