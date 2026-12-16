from urmp_gateway.registry import ToolSpec
from urmp_gateway.toolboxes.github.attested import lookup as attested_lookup
from urmp_gateway.toolboxes.github.codeowners import (
    get_codeowners,
    list_codeowners,
    propose_codeowners,
)
from urmp_gateway.toolboxes.github.collaborators import (
    add_collaborator,
    get_collaborator,
    list_collaborators,
)
from urmp_gateway.toolboxes.github.custom_properties import get_property, get_schema, put_property
from urmp_gateway.toolboxes.github.invitation_writes import (
    cancel_invitation,
    find_invitation,
    invite,
    pending_invitation,
)
from urmp_gateway.toolboxes.github.invitations import list_invitations

# The github.* tools built so far: the 6.1 probes, the 6.3 target foundation, the 8.3 identity
# reads, the 9.1 snapshot reads, the 10.3 plan writes and the 11.3 rule sandbox. Later phases
# add theirs here.
from urmp_gateway.toolboxes.github.issue_types import (
    get_issue_type,
    list_issue_types,
    put_issue_type,
)
from urmp_gateway.toolboxes.github.members import list_members, list_saml_identities
from urmp_gateway.toolboxes.github.meta import get_meta
from urmp_gateway.toolboxes.github.orgs import get_baseline, get_org, update_baseline
from urmp_gateway.toolboxes.github.repo_writes import (
    create_placeholder,
    delete_repo,
    get_properties,
    get_repo,
    get_settings,
    set_properties,
    update_settings,
)
from urmp_gateway.toolboxes.github.repos import list_repos
from urmp_gateway.toolboxes.github.ruleset_writes import (
    delete_ruleset,
    find_ruleset,
    get_ruleset,
    put_ruleset,
)
from urmp_gateway.toolboxes.github.rulesets import list_rulesets
from urmp_gateway.toolboxes.github.sandbox import SANDBOX_TOOLS
from urmp_gateway.toolboxes.github.team_writes import (
    delete_team,
    find_team,
    get_team,
    get_team_repos,
    grant_repos,
    put_team,
)
from urmp_gateway.toolboxes.github.teams import list_teams
from urmp_gateway.toolboxes.github.webhooks import WEBHOOK_TOOLS

GITHUB_TOOLS: tuple[ToolSpec, ...] = (
    list_issue_types,
    get_issue_type,
    put_issue_type,
    get_meta,
    get_org,
    get_baseline,
    update_baseline,
    get_property,
    put_property,
    list_members,
    list_saml_identities,
    attested_lookup,
    list_teams,
    list_repos,
    list_rulesets,
    get_schema,
    list_invitations,
    get_team,
    put_team,
    get_team_repos,
    grant_repos,
    find_team,
    delete_team,
    get_repo,
    delete_repo,
    get_properties,
    get_settings,
    set_properties,
    update_settings,
    create_placeholder,
    list_collaborators,
    get_collaborator,
    add_collaborator,
    list_codeowners,
    get_codeowners,
    propose_codeowners,
    get_ruleset,
    put_ruleset,
    find_ruleset,
    delete_ruleset,
    find_invitation,
    invite,
    pending_invitation,
    cancel_invitation,
    *SANDBOX_TOOLS,
    *WEBHOOK_TOOLS,
)
