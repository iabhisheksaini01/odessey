# ADR-073: A profile for a client's orgs

## Status
Proposed

## Context
A client demo starts from the client's ADO organization URL and GitHub organization. Everything
the platform does is driven by the profile and the skill pack; no code, skill, map or rule names
the test organization (checked: they appear only in tests and recorded fixtures). A profile
holds a few values tied to one organization pair: the source URL, the target org, the sandbox
org, the gateway's allowed scopes, and what names that pair's people or projects (deny rules,
the attested identities file, the GEI user).

## Decision
`urmp-control profile --profile <base> --ado-org-url <url> --github-org <org> [--sandbox-org
<org>] [--tenant <name>] --out <new profile>` writes a profile for the client's orgs from an
existing one:
- the ADO URL is `https://dev.azure.com/<org>` or `https://<org>.visualstudio.com`; the GitHub
  org is its name or `https://github.com/<org>`;
- the source URL, the target and sandbox orgs and the allowed scopes are set to them;
- deny rules, the attested identities file and the GEI user are dropped, never carried over;
- credentials stay `secret://` references; the command writes no secret;
- an existing file is never replaced, and a profile that does not load is removed.

## Consequences
- A demo against a client's orgs needs that profile, the client's ADO PAT and GitHub App
  installation (and the GEI token for imports) in the referenced secrets, and the App granted
  the permissions the target needs.
