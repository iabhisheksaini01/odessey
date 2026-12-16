from typing import Any

from urmp_contracts.ids import make_entity_id

HASH = "sha256:" + "c" * 64
SHA = "a" * 40


def eid(scope: str, entity: str, source_id: str) -> str:
    return make_entity_id(
        tenant="contoso-poc", provider="ado", scope=scope, entity=entity, source_id=source_id
    )


def source(ref: str, skill: str) -> dict[str, str]:
    return {"provider": "azure-devops", "ref": ref, "skill": skill}


def artifact(records: int) -> dict[str, Any]:
    return {
        "bucket": "contoso-poc-artifacts",
        "key": "run_0007/code/payments-api.jsonl",
        "sha256": HASH,
        "size_bytes": 2048,
        "media_type": "application/x-ndjson",
        "records": records,
    }


USER = eid("org", "identity", "aad.priya")
GROUP = eid("Payments", "group", "vssgp.contributors")
REPO = eid("Payments/payments-api", "repository", "3f1c7e2a")
TEAM = eid("Payments", "team", "billing")
AREA = eid("Payments", "area_node", "12")
ITERATION = eid("Payments", "iteration", "31")
ACE = eid("Payments/payments-api", "access_control_entry", "contributors")
REPO_RESOURCE = {"kind": "repository", "project": "Payments", "repository": "payments-api"}
GROUP_PRINCIPAL = {"kind": "group", "id": GROUP}

EXAMPLES: dict[str, dict[str, Any]] = {
    "identity": {
        "id": USER,
        "source": source("graph/users/aad.priya", "ado/identity.user@0.1.0"),
        "kind": "member",
        "display_name": "Priya",
        "email": "priya@contoso.example",
        "principal_name": "priya@contoso.example",
        "directory_id": "5b1c0000-0000-0000-0000-000000000001",
    },
    "group": {
        "id": GROUP,
        "source": source("graph/groups/vssgp.contributors", "ado/identity.group@0.1.0"),
        "name": "Contributors",
        "project": "Payments",
        "origin": "platform",
        "well_known": "contributors",
    },
    "membership": {
        "id": eid("Payments", "membership", "contributors-priya"),
        "source": source("graph/memberships/aad.priya", "ado/identity.group@0.1.0"),
        "group": GROUP,
        "member": USER,
        "member_kind": "identity",
    },
    "entitlement": {
        "id": eid("org", "entitlement", "aad.priya"),
        "source": source("userentitlements/aad.priya", "ado/identity.user@0.1.0"),
        "identity": USER,
        "access_level": "basic",
        "last_accessed": "2026-11-28",
    },
    "access_control_entry": {
        "id": ACE,
        "source": source("acl/git/repoV2/p/r", "ado/access.acl@0.3.0"),
        "resource": REPO_RESOURCE,
        "subject": GROUP_PRINCIPAL,
        "allow": ["read", "contribute"],
        "deny": ["force_push"],
    },
    "effective_access": {
        "id": eid("Payments/payments-api", "effective_access", "aad.priya"),
        "source": source("computed/effective/aad.priya", "ado/access.acl@0.3.0"),
        "subject": {"kind": "identity", "id": USER},
        "resource": REPO_RESOURCE,
        "granted": ["contribute", "read"],
        "sources": [ACE],
    },
    "access_grant": {
        "id": eid("Payments/payments-api", "access_grant", "contributors"),
        "source": source("computed/grant/contributors", "ado/access.acl@0.3.0"),
        "principal": GROUP_PRINCIPAL,
        "resource": REPO_RESOURCE,
        "role": "write",
        "derived_from": [ACE],
    },
    "bypass_grant": {
        "id": eid("Payments/payments-api", "bypass_grant", "leads"),
        "source": source("computed/bypass/leads", "ado/access.acl@0.3.0"),
        "principal": GROUP_PRINCIPAL,
        "resource": {**REPO_RESOURCE, "kind": "branch", "ref": "refs/heads/release/*"},
        "mode": "pull_request",
        "derived_from": [ACE],
    },
    "project": {
        "id": eid("Payments", "project", "p-1"),
        "source": source("projects/p-1", "ado/project.project@0.1.0"),
        "name": "Payments",
        "visibility": "private",
        "process": "Contoso Agile",
        "services": {
            "boards": True,
            "repos": True,
            "pipelines": True,
            "test_plans": False,
            "artifacts": True,
        },
    },
    "team": {
        "id": TEAM,
        "source": source("teams/billing", "ado/project.team@0.1.0"),
        "name": "Billing",
        "project": "Payments",
        "admins": [USER],
    },
    "team_settings": {
        "id": eid("Payments", "team_settings", "billing"),
        "source": source("work/teamsettings/billing", "ado/project.team@0.1.0"),
        "team": TEAM,
        "working_days": ["monday", "tuesday", "wednesday", "thursday", "friday"],
        "bug_behavior": "as_requirements",
        "areas": [{"area": AREA, "include_children": True}],
        "iterations": [ITERATION],
    },
    "area_node": {
        "id": AREA,
        "source": source("wit/classificationnodes/areas/12", "ado/project.area@0.1.0"),
        "project": "Payments",
        "path": "Payments\\Billing",
    },
    "iteration": {
        "id": ITERATION,
        "source": source("wit/classificationnodes/iterations/31", "ado/project.iteration@0.1.0"),
        "project": "Payments",
        "path": "Payments\\Sprint 1",
        "start_date": "2026-11-02",
        "finish_date": "2026-11-13",
    },
    "repository": {
        "id": REPO,
        "source": source("git/repositories/3f1c7e2a", "ado/code.repo@0.1.0"),
        "name": "payments-api",
        "project": "Payments",
        "default_branch": "refs/heads/main",
        "size_bytes": 524_288,
    },
    "ref_set": {
        "id": eid("Payments/payments-api", "ref_set", "3f1c7e2a"),
        "source": source("git/repositories/3f1c7e2a/refs", "ado/code.repo@0.1.0"),
        "count": 9,
        "artifact": artifact(9),
        "sample": [{"name": "refs/heads/main", "sha": SHA}],
        "repository": REPO,
        "branch_count": 6,
        "tag_count": 3,
    },
    "pull_request_set": {
        "id": eid("Payments/payments-api", "pull_request_set", "3f1c7e2a"),
        "source": source("git/repositories/3f1c7e2a/pullrequests", "ado/code.pr@0.1.0"),
        "count": 3,
        "artifact": artifact(3),
        "sample": [
            {
                "number": 7,
                "state": "active",
                "source_ref": "refs/heads/feature/x",
                "target_ref": "refs/heads/main",
            }
        ],
        "repository": REPO,
        "by_state": {"active": 1, "completed": 1, "abandoned": 1},
    },
    "policy": {
        "id": eid("Payments/payments-api", "policy", "101"),
        "source": source("policy/configurations/101", "ado/repo.policy@3.4.0"),
        "scope": REPO_RESOURCE,
        "ref_pattern": "refs/heads/main",
        "enforcement": "blocking",
        "rule": {"kind": "required_approvals", "count": 2},
        "lowering": "native",
    },
    "push_policy": {
        "id": eid("Payments/Payments.wiki", "push_policy", "201"),
        "source": source("policy/configurations/201", "ado/repo.policy@3.4.0"),
        "scope": {"kind": "repository", "project": "Payments", "repository": "Payments.wiki"},
        "enforcement": "blocking",
        "lowering": "native",
        "max_file_size_bytes": 26_214_400,
    },
    "repo_settings": {
        "id": eid("Payments/payments-api", "repo_settings", "3f1c7e2a"),
        "source": source("git/repositories/3f1c7e2a", "ado/code.repo@0.1.0"),
        "repository": REPO,
        "forks_allowed": False,
    },
    "extension": {
        "id": eid("org", "extension", "sonarsource.sonarcloud"),
        "source": source("sonarsource.sonarcloud", "ado/governance.extension@0.1.0"),
        "publisher": "SonarSource",
        "name": "sonarcloud",
        "display_name": "SonarCloud",
        "version": "1.0.0",
        "built_in": False,
        "disabled": False,
        "scopes": ["vso.build", "vso.code"],
    },
    "advanced_security": {
        "id": eid("Payments/payments-api", "advanced_security", "r-1"),
        "source": source("r-1", "ado/governance.advanced-security@0.1.0"),
        "level": "repository",
        "project": "Payments",
        "repository": "payments-api",
        "enabled": False,
    },
    "audit_stream": {
        "id": eid("org", "audit_stream", "1"),
        "source": source("1", "ado/governance.audit-stream@0.1.0"),
        "consumer_type": "Splunk",
        "status": "enabled",
    },
    "notification_settings": {
        "id": eid("org", "notification_settings", "org"),
        "source": source("org", "ado/governance.notification-settings@0.1.0"),
        "default_group_delivery": "eachMember",
    },
    "personal_access_token": {
        "id": eid("org", "personal_access_token", "5b0e"),
        "source": source("5b0e", "ado/integrations.pat@0.1.0"),
        "owner": {"kind": "identity", "id": USER},
        "name": "release bot",
        "scopes": ["vso.build_execute", "vso.code"],
        "all_organizations": False,
        "valid": True,
        "expires": "2027-03-01",
    },
    "service_hook": {
        "id": eid("Payments", "service_hook", "9a7c"),
        "source": source("hooks/subscriptions/9a7c", "ado/integrations.service-hook@0.1.0"),
        "project": "Payments",
        "publisher": "tfs",
        "event_type": "git.push",
        "consumer": "webHooks",
        "action": "httpRequest",
        "enabled": True,
        "target_host": "hooks.example.invalid",
        "consumer_inputs": ["httpHeaders", "url"],
        "repository": "payments-api",
        "branch": "main",
        "other_filters": ["pushedBy"],
    },
    "wiki": {
        "id": eid("Payments", "wiki", "5b2e"),
        "source": source("wiki/wikis/5b2e", "ado/knowledge.wiki@0.1.0"),
        "project": "Payments",
        "name": "Payments.wiki",
        "kind": "project",
        "repository_id": "7d41c2aa-0000-4000-8000-000000000001",
    },
    "wiki_page": {
        "id": eid("Payments", "wiki_page", "5b2e-runbooks"),
        "source": source("wiki/wikis/5b2e/pages", "ado/knowledge.wiki-page@0.1.0"),
        "project": "Payments",
        "wiki": "Payments.wiki",
        "path": "/Runbooks",
        "order": 1,
        "file": "/Runbooks.md",
        "has_children": True,
    },
    "github_connection": {
        "id": eid("Payments", "github_connection", "c2f1"),
        "source": source("githubconnections/c2f1", "ado/integrations.github-connection@0.1.0"),
        "project": "Payments",
        "name": "contoso",
        "authorization": "PersonalAccessToken",
        "valid": True,
    },
    # Work tracking (doc 10, 12.3; ADR-069), shaped as the seeded org answers.
    "process": {
        "id": eid("org", "process", "inherited-agile"),
        "source": source("work/processes/inherited-agile", "ado/work-tracking.process@0.1.0"),
        "name": "Contoso Agile",
        "reference_name": "Inherited.contoso-agile",
        "customization": "inherited",
        "parent": "Microsoft.VSTS.Process.Agile",
    },
    "work_item_type": {
        "id": eid("Payments", "work_item_type", "Microsoft.VSTS.WorkItemTypes.Bug"),
        "source": source("wit/workitemtypes/Bug", "ado/work-tracking.work-item-type@0.1.0"),
        "project": "Payments",
        "name": "Bug",
        "reference_name": "Microsoft.VSTS.WorkItemTypes.Bug",
        "category": "standard",
        "color": "CC293D",
        "icon": "icon_insect",
        "states": [
            {"name": "New", "category": "Proposed", "color": "b2b2b2"},
            {"name": "Active", "category": "InProgress", "color": "007acc"},
            {"name": "Closed", "category": "Completed", "color": "339933"},
        ],
    },
    "behavior": {
        "id": eid(
            "org", "behavior", "inherited-agile.Microsoft.VSTS.Agile.RequirementBacklogBehavior"
        ),
        "source": source("behaviors/requirement", "ado/work-tracking.behavior@0.1.0"),
        "process": "Inherited.contoso-agile",
        "name": "Stories",
        "reference_name": "System.RequirementBacklogBehavior",
        "rank": 2,
        "customization": "inherited",
        "inherits": "System.PortfolioBacklogBehavior",
    },
    "work_item_field": {
        "id": eid("org", "work_item_field", "Custom.CustomerImpact"),
        "source": source("wit/fields/Custom.CustomerImpact", "ado/work-tracking.field@0.1.0"),
        "name": "Customer Impact",
        "reference_name": "Custom.CustomerImpact",
        "type": "string",
        "picklist": True,
        "custom": True,
    },
    "picklist": {
        "id": eid("org", "picklist", "5d3c0000"),
        "source": source("lists/5d3c0000", "ado/work-tracking.field@0.1.0"),
        "name": "picklist_customer_impact",
        "type": "String",
        "items": ["High", "Low", "Medium"],
    },
    "work_item_rule": {
        "id": eid("org", "work_item_rule", "r-1"),
        "source": source("rules/r-1", "ado/work-tracking.rule@0.1.0"),
        "process": "Inherited.contoso-agile",
        "work_item_type": "Microsoft.VSTS.WorkItemTypes.Bug",
        "customization": "custom",
        "conditions": ["whenChanged System.State"],
        "actions": ["makeRequired Microsoft.VSTS.Common.ClosedDate"],
    },
    "query": {
        "id": eid("Payments", "query", "q-1"),
        "source": source("wit/queries/q-1", "ado/work-tracking.query@0.1.0"),
        "project": "Payments",
        "path": "Shared Queries/Active bugs",
        "wiql": "SELECT [System.Id] FROM WorkItems WHERE [System.WorkItemType] = 'Bug'",
    },
    "tag": {
        "id": eid("Payments", "tag", "t-1"),
        "source": source("wit/tags/t-1", "ado/work-tracking.tag@0.1.0"),
        "project": "Payments",
        "name": "customer",
    },
    "work_item_template": {
        "id": eid("Payments", "work_item_template", "tp-1"),
        "source": source("wit/templates/tp-1", "ado/work-tracking.template@0.1.0"),
        "project": "Payments",
        "team": "Payments Team",
        "name": "Production bug",
        "work_item_type": "Bug",
        "fields": ["Microsoft.VSTS.Common.Priority", "System.Tags"],
    },
    "board": {
        "id": eid("Payments", "board", "b-1"),
        "source": source("work/boards/b-1", "ado/work-tracking.board@0.1.0"),
        "project": "Payments",
        "team": "Payments Team",
        "name": "Stories",
        "columns": [
            {"name": "New", "column_type": "incoming", "state_mappings": {"User Story": "New"}},
            {
                "name": "Active",
                "column_type": "inProgress",
                "item_limit": 5,
                "state_mappings": {"User Story": "Active"},
            },
            {
                "name": "Closed",
                "column_type": "outgoing",
                "state_mappings": {"User Story": "Closed"},
            },
        ],
        "taskboard_columns": ["To Do", "Doing", "Done"],
    },
    "delivery_plan": {
        "id": eid("Payments", "delivery_plan", "pl-1"),
        "source": source("work/plans/pl-1", "ado/work-tracking.plan@0.1.0"),
        "project": "Payments",
        "name": "Q3 roadmap",
        "type": "deliveryTimelineView",
        "team_backlogs": ["Payments Team: Features"],
    },
}
