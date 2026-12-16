# 03: The skill pack

How Odyssey knows what a repository, a team or a branch policy is: from files in `skills/`, not
from code. Adding a kind of object means adding files.

---

## 1. The layout

```
skills/
├── VERSION                         pack version, pinned by hash on every run
├── providers/
│   ├── azure-devops/
│   │   ├── domains.yaml            the 12 discovery domains and their entities
│   │   ├── api-coverage.yaml       every ADO API group, and which skill reads it
│   │   └── <domain>/<entity>/      one skill per entity, e.g. code/repo
│   └── github/
│       └── <domain>/<entity>/      e.g. code/repo, code/ruleset, identity/team
├── mappings/
│   ├── ado__canonical/             source  → canonical model
│   └── canonical__github/          canonical model → target
├── rules/                          learned, validated fixes (seed rules and scenarios)
├── prompts/<agent>/v<n>.md         every agent prompt, versioned (+ lock.json)
└── plan/
    ├── catalog.yaml                level names, class names, decision option texts
    ├── lanes.yaml                  how operations group into waves
    └── review.yaml                 what the plan reviewer checks
```

---

## 2. One skill, file by file

Example: `skills/providers/azure-devops/code/repo/`.

| File | What it says |
|---|---|
| `SKILL.md` | front matter (entity, provider, domain, version, read mode, ids) and a plain description of the object and its gotchas |
| `schema.json` | the shape of one extracted record |
| `tools.yaml` | the tools this skill may use: `read`, `execute`, `bulk` |
| `extract.yaml` | how to read it without a model (the deterministic extractor) |
| `fixtures/` | recorded, scrubbed provider responses for tests |
| `evals/` | cases the entity agent is scored on |

### SKILL.md front matter

```yaml
entity: code.repo              # <domain>.<entity>
provider: azure-devops
domain: code
version: 0.4.0
extract_mode: deterministic    # agentic | deterministic, by volume
volume:
  probe: { tool: ado.git.list_repos, args: { project: $.project }, count: $.items }
  agentic_max: 25              # above this, the extractor reads, not the agent
  inline_max: 80               # above this, only the bulk snapshot reads all of them
unreadable_policy: checklist   # a read the token is not allowed becomes a checklist item
canonical: repository          # which canonical model it maps to
schema: schema.json
tools: tools.yaml
extractor: extract.yaml
ids:
  scope: $.project_id          # survives a project rename
  source_id: $.id
```

### tools.yaml

```yaml
read:
  - name: ado.git.list_repos
  - name: ado.git.get_repository
  - name: ado.wiki.list_wikis
  - name: ado.git.list_lfs_usage
execute: []                    # a source skill never writes
bulk:
  - name: bulk.code.repos.snapshot
```

The gateway builds its allow-list from these files. An agent acting for this skill can call the
`read` tools and nothing else.

---

## 3. Source → canonical → target

Data never maps straight from Azure DevOps to GitHub. It goes through one **canonical model**
(`urmp_contracts/canonical/`):

```
ADO record ──(mappings/ado__canonical)──► canonical record ──(mappings/canonical__github)──► GitHub request
```

So a new source platform needs one mapping folder into the canonical model, and a new target one
mapping folder out of it, not one per pair.

A mapping says, for each item, how well it carries over:

| Kind | Meaning |
|---|---|
| native | the target has the same thing |
| emulated | the target can imitate it (becomes a pending rule, tested in the sandbox org) |
| kept | stays in the source on purpose |
| gap | the target has nothing like it; the plan says so |

An item no mapping covers is **UNMAPPED**: it goes to the mapping agent, then to a person.

---

## 4. Rules that learn

When a person approves an emulated mapping, it becomes a **rule** in `control.rules`:

1. the scenario writer agent writes a test scenario,
2. `ValidateRule` runs it in the sandbox GitHub org,
3. a person with `rule_approver` approves it,
4. `PromoteRule` makes it available to later runs.

Later runs map the same item without asking.

---

## 5. Prompts and the catalog

- **Prompts** live in `skills/prompts/<agent>/v<n>.md`. Changing one means a new version and an
  eval run; `lock.json` pins the versions in use.
- **The catalog** (`skills/plan/catalog.yaml`) holds every word the UI shows next to the
  platform's data: level names, what each reconcile class means, and what each decision option
  does. The UI holds no domain wording of its own (ADR-079).

To add a new kind of object, follow [`../adding-a-source-entity.md`](../adding-a-source-entity.md).
