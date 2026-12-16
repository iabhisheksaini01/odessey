import re
from collections.abc import Mapping
from copy import deepcopy
from typing import Any

from urmp_contracts.errors import ConfigError

# A profile for another organization pair, from an existing one (ADR-073): the source and target
# orgs and the gateway's allowed scopes change; what names the old orgs' people or projects (deny
# rules, the attested identities file, the GEI user) is dropped, never carried to another client.
# Credentials stay secret:// references; this never writes a secret.
ADO_URL = re.compile(
    r"^https://(?:dev\.azure\.com/(?P<org>[A-Za-z0-9][A-Za-z0-9-]{0,49})"
    r"|(?P<legacy>[A-Za-z0-9][A-Za-z0-9-]{0,49})\.visualstudio\.com)/?$"
)
GITHUB_ORG = re.compile(
    r"^(?:https://github\.com/)?(?P<org>[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?)/?$"
)
TENANT = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def ado_org(url: str) -> str:
    match = ADO_URL.match(url.strip())
    if match is None:
        raise ConfigError("the ADO org URL must be https://dev.azure.com/<org>")
    return match.group("org") or match.group("legacy")


def github_org(value: str) -> str:
    match = GITHUB_ORG.match(value.strip())
    if match is None:
        raise ConfigError("the GitHub org must be its name or https://github.com/<org>")
    return match.group("org")


def retarget(
    raw: Mapping[str, Any],
    ado_url: str,
    github: str,
    sandbox: str | None = None,
    tenant: str | None = None,
) -> dict[str, Any]:
    source, target = ado_org(ado_url), github_org(github)
    profile = deepcopy(dict(raw))
    profile["source"]["org_url"] = f"https://dev.azure.com/{source}"
    profile["target"]["org"] = target
    profile["target"].pop("gei_user", None)
    orgs = [target]
    if sandbox is not None:
        profile["target"]["sandbox_org"] = github_org(sandbox)
        orgs.append(profile["target"]["sandbox_org"])
    else:
        profile["target"].pop("sandbox_org", None)
    gateway = profile["gateway"]
    gateway["allowed_scopes"] = {"ado_orgs": [source], "github_orgs": orgs}
    gateway.pop("deny", None)
    gateway.pop("attested_identities", None)
    if tenant is not None:
        if not TENANT.match(tenant):
            raise ConfigError("the tenant must be lower-case words joined by hyphens")
        profile["tenant"] = tenant
    return profile
