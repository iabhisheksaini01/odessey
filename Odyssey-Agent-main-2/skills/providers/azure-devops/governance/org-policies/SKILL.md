---
entity: governance.org-policies
provider: azure-devops
domain: governance
version: 0.1.0
# No API reads these policies (OrganizationPolicy answers 404 and 405), so an operator answers
# each question from Organization settings > Policies (doc 10, 7.4; ADR-049).
checklist:
  - key: third-party-oauth
    when: always
    question: >-
      Organization settings > Policies: is "Third-party application access via OAuth" on? It
      decides the target organization's OAuth app access policy.
    choices: ["on", "off"]
    blocking: false
  - key: ssh-authentication
    when: always
    question: >-
      Organization settings > Policies: is "SSH authentication" on? GitHub has no switch to turn
      SSH off; if it is off, decide whether the target requires SSH certificates.
    choices: ["on", "off"]
    blocking: false
  - key: public-projects
    when: always
    question: >-
      Organization settings > Policies: is "Allow public projects" on? It decides whether members
      of the target organization may create public repositories.
    choices: ["on", "off"]
    blocking: false
---
# Organization policies (Azure DevOps)

## What exists
Organization-wide switches under Organization settings > Policies: application connection
policies (third-party OAuth, SSH), security policies (public projects) and user policies. Each
decides a setting of the target organization.

## How to extract
Nothing is read. Every planned run raises this skill's questions as checklist items for an
operator, and goes on without waiting for the answers.

## Gotchas
- The REST API has no read for these policies: `_apis/OrganizationPolicy/Policies` answers 404 and
  `.../Policy.DisallowOAuthAuthentication` answers 405 (observed on the live org). Never guess a
  policy from other settings.
- None of the questions blocks plan approval: the target foundation has a default for each.

## Output contract
No records. Checklist items, one per question, answered on or off.
