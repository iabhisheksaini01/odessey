from typing import Annotated, ClassVar, Literal

from pydantic import Field

from urmp_contracts.canonical.entity import CanonicalEntity, Domain
from urmp_contracts.ids import NonEmpty

# Wikis and their pages (doc 10, 12.3 L8; ADR-077). A project wiki keeps its pages in a hidden Git
# repository of its own; a code wiki publishes a folder of an ordinary repository, which moves
# with that repository. Page text is never read into a record: pages move as files, and their
# text is untrusted data that only the bulk job copies.


class Wiki(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.KNOWLEDGE
    schema_version: ClassVar[str] = "1.0.0"
    entity: Literal["wiki"] = "wiki"
    project: NonEmpty
    name: NonEmpty
    kind: Literal["project", "code"]
    # The Git repository that holds the pages, by its ADO id.
    repository_id: NonEmpty
    # A code wiki's folder in its repository; None for a project wiki.
    mapped_path: NonEmpty | None = None


class WikiPage(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.KNOWLEDGE
    schema_version: ClassVar[str] = "1.0.0"
    entity: Literal["wiki_page"] = "wiki_page"
    project: NonEmpty
    wiki: NonEmpty
    # The page's path in the wiki (/Runbooks/Deploy), its place among its siblings, and the file
    # that holds it in the wiki's repository (/Runbooks/Deploy.md); a code wiki's folder page has
    # sub-pages but no file.
    path: NonEmpty
    order: Annotated[int, Field(ge=0)]
    file: NonEmpty | None = None
    has_children: bool
