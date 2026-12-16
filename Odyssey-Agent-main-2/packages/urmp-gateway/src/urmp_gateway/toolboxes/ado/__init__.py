from urmp_gateway.registry import ToolSpec
from urmp_gateway.toolboxes.ado.analytics import pipeline_runs
from urmp_gateway.toolboxes.ado.commits import list_commit_authors
from urmp_gateway.toolboxes.ado.core import (
    get_connection_data,
    get_org_region,
    get_project,
    list_projects,
    list_teams,
)
from urmp_gateway.toolboxes.ado.extensions import list_installed
from urmp_gateway.toolboxes.ado.git import (
    get_repo_state,
    get_repository,
    list_lfs_usage,
    list_refs,
    list_repos,
    list_submodules,
    set_disabled,
)
from urmp_gateway.toolboxes.ado.graph import list_groups, list_memberships, list_users
from urmp_gateway.toolboxes.ado.hooks import list_subscriptions
from urmp_gateway.toolboxes.ado.memberships import list_group_memberships
from urmp_gateway.toolboxes.ado.pipelines import list_definitions, list_resources
from urmp_gateway.toolboxes.ado.policy import get_type, list_configurations, list_reviewers
from urmp_gateway.toolboxes.ado.scopes import check_token_scopes
from urmp_gateway.toolboxes.ado.security import (
    list_git_acl_subjects,
    list_git_acls,
    list_git_root_acl,
)
from urmp_gateway.toolboxes.ado.team_admins import list_team_admins
from urmp_gateway.toolboxes.ado.tokens import list_personal_access_tokens
from urmp_gateway.toolboxes.ado.wiki import list_pages, list_wikis
from urmp_gateway.toolboxes.ado.wit import count_work_items, list_work_item_types

# The ado.* read tools built so far (doc 10, Appendix A). Later phases add theirs here.
ADO_TOOLS: tuple[ToolSpec, ...] = (
    get_connection_data,
    get_org_region,
    check_token_scopes,
    list_subscriptions,
    list_projects,
    list_repos,
    list_lfs_usage,
    get_repository,
    get_repo_state,
    set_disabled,
    list_refs,
    list_configurations,
    get_type,
    list_wikis,
    list_pages,
    list_submodules,
    list_memberships,
    list_resources,
    count_work_items,
    pipeline_runs,
    get_project,
    list_teams,
    list_team_admins,
    list_groups,
    list_users,
    list_installed,
    list_reviewers,
    list_definitions,
    list_git_acls,
    list_git_acl_subjects,
    list_personal_access_tokens,
    list_commit_authors,
    list_group_memberships,
    list_git_root_acl,
    list_work_item_types,
)
