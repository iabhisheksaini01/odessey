# 04: Decisions and approvals

Where people come in. A run asks a person only what rules cannot settle, and never writes
without a second person's approval.

---

## 1. The roles

Set in the profile, `control.roles`:

```yaml
control:
  roles:
    operator: [user:poc-operator]       # starts runs, chooses scope, answers checklists, executes
    approver: [user:poc-approver]       # answers decisions, approves plans, rolls back
    rule_approver: []                   # approves learned rules
```

| Request | Answered by |
|---|---|
| decision | approver |
| plan | approver, who did not start the run |
| rule | rule_approver |
| checklist item | operator |

**Four eyes:** the person who started a run never counts as its plan approver (ADR-060). The
profile can ask for more than one approver.

---

## 2. A decision, step by step

```
 workflow reaches a question
        │
        ▼
 1  write the decision (id, title, options, evidence, safe default)
 2  status → waiting; the story says what it waits for
        │
        ▼   (any time later)
 3  a person answers: choice + their principal + an optional reason
 4  the workflow checks the role, then records who answered, when, and why
 5  it carries on from the same step
```

Nothing is answered for anyone. The option a rule would pick is shown as the suggestion, but the
run still waits.

### Decision kinds

Every decision id starts with its kind. `skills/plan/catalog.yaml` names each kind and says what
each option does.

| Prefix | Asks | Options |
|---|---|---|
| `dec:constraint:` | the target has a hard limit | accept, stop |
| `dec:topology` | how projects map to GitHub orgs | A, B, C |
| `dec:topology:project:` | where one project goes | include, exclude, own org |
| `dec:foundation` | prepare the target org | apply, skip |
| `dec:domains` | how work items are organized | approve, catalog |
| `dec:domains:skip:` | a part of the org the plan would skip | keep, skip |
| `dec:snapshot` | run bulk read jobs | approve, skip |
| `dec:discover:` | a read failed | retry, exclude |
| `dec:unknown:` | something the skills do not know | confirm, reject |
| `dec:mapping:` | a mapping for an unmapped setting | approve, reject |
| `dec:identity:` | a person's GitHub account | accept, invite, outside collaborator, exclude |
| `dec:access:` | someone would get more access on GitHub | downgrade, accept admin |
| `dec:reconcile:` | an object already on GitHub | the entity's own options, or reapply, adopt |
| `dec:scope` | choose what moves | all, selected |
| `dec:defer:` | a rule still waits for the sandbox | defer, hold |
| `dec:exec:` | a write failed | retry, skip, escalate |
| `dec:source:` | how a source object moves | named by the entity's skill |

A **checklist item** (`chk:*`) is different: it asks the operator to do something outside
Odyssey, such as give the token a missing permission, then mark it done.

---

## 3. The plan approval

```
 seal: operations sorted, with arguments → manifest → sha256 hash
        │
        ▼
 approver reads the plan (GET /api/runs/{id}/plan)
        │
        ├── approve: with the same hash, ticking each acknowledgement
        │            → the hash becomes the key the gateway checks on every write
        │
        └── send back: with a reason → the run goes back for changes
```

The manifest also carries the **context** an approver needs (`PlanContext`): the source and
target, the topology, everything left out, the skill pack, the rules in use, the gateway policy
hash, how many approvals are required, and every decision with who made it.

If the hash a person approves does not match the sealed one, nothing happens: the plan changed
after they read it.
