# ADR-071: Access at L4: team grants, direct collaborators and CODEOWNERS

## Status
Proposed

## Context
Built while the user was away; each choice below is the recommended default, open to review.

Doc 10, 12.3 (L4) lists the access writes: each team's repository roles, a person's direct
access where ADO grants it outside groups, and CODEOWNERS through a pull request, so the branch
protection is respected rather than pushed past. What existed:
- team grants (`github.teams.grant_repos`, a follow-up of each team at L4, ADR-059);
- the effective access per repository (8.4, ADR-054), each person's grant marked `direct_grant`,
  with a human's downgrade already applied;
- identity links (8.3, ADR-053), with GitHub logins and outside collaborators;
- the policy map's `codeowners_lines` for ADO's path-scoped required reviewers (ADR-047), never
  carried into the desired state.

## Decision
- **Direct collaborators** (target skill `github/code.collaborator`):
  - desired: one per access grant to a person on a repository (a project grant reaches each of
    the project's repositories), for a person with a GitHub login: a member linked
    automatically, or an outside collaborator a human chose. Anyone else is noted, since adding
    them would invite them outside the invitation step;
  - the role is the grant's, with the team grants' permission names (`read` is `pull`, `write`
    is `push`);
  - `github.collaborators.list(org)` reads every repository's direct collaborators and pending
    repository invitations; `github.repos.add_collaborator` sets one (GitHub invites a person who
    is not yet a collaborator), with its read-back `github.repos.get_collaborator`;
  - a collaborator who exists with another role and was not set by the platform is a conflict:
    keep theirs (default, nothing changes silently) or set ours.
- **CODEOWNERS** (target skill `github/code.codeowners`):
  - desired: one `.github/CODEOWNERS` per repository, from the policies' lines. Lines for the
    same pattern join their owners. Lines are ordered by depth, then pattern, so a deeper path
    comes later and wins, as GitHub reads the last match. The first line is the platform's
    header, which marks the file as its own;
  - `github.codeowners.list(org)` reads each repository's `.github/CODEOWNERS` on its default
    branch;
  - `github.codeowners.propose` writes it through a pull request: a branch `urmp/codeowners`
    from the default branch, the file on it, a pull request, a squash merge, then the branch is
    removed. Each step is skipped when already done, so a retry finishes the rest. A merge the
    repository's protection refuses fails the operation for a human;
  - a file there that is not the platform's is a conflict: propose ours (default; a pull
    request, which a human may still refuse) or leave theirs.
- **Order:** both at L4, after the repository (L3) and the teams (L2) they name; L5's rulesets
  come after, so the CODEOWNERS pull request is merged before `require_code_owner_review`
  applies.

## Consequences
- ADO requires every listed reviewer of each policy; CODEOWNERS asks one owner of the line. A
  path that several ADO policies covered gets one line with all their owners: fewer approvals
  than ADO required. The desired state notes each such path.
- A team renamed by a conflict answer is not renamed inside CODEOWNERS lines (they are text,
  not a reference); noted as a limit.
- Adding a collaborator who is not yet one sends GitHub's repository invitation by email.
