# ADR-064: Rule search before the Mapping Agent

## Status
Accepted

## Context
Doc 10, 11.2 (`search_existing_rule`):
1. **Exact:** `source_signature` and provider pair, the tenant's rules before global ones.
2. **Similar:** embed the evidence text. Cosine 0.85 or more is a candidate, which still needs a
   sandbox run in this context. 0.70 to 0.85 is passed to the generator as an example.
3. Return found, candidate or miss, with validation history counts.

What existed:
- the rule library's storage and the embed call (ADR-063);
- every unmapped item went to the Mapping Agent, then to a human decision (ADR-052);
- an approved proposal that is emulated or under 0.85 confidence became a pending rule, which
  the approval gate defers or holds (ADR-062).

The team chose (11.2 questions):
- search before the agent, inside the mapping step;
- a found rule is still asked, with Approve preselected;
- the embedded text is a summary built by code;
- the thresholds are profile settings.

## Decision
- **Where:** `propose_mapping` searches the library before the Mapping Agent, for rules of kind
  `mapping` and the profile's provider pair (`source.provider->target.provider`).
- **Evidence text** (`engines/rule_search.rule_evidence`, version `rule_search@1`):
  - the item's entity, its signature, and one line per setting path, sorted, with list elements
    sharing a line;
  - only booleans, numbers and nulls keep their values;
  - free text (names, emails, descriptions) becomes `text`, so no personal data reaches the
    embed model;
  - the same item always gives the same text; at most 4000 characters, cut at a line.
- **Search:**
  - exact first (`find_by_signature`: approved, the tenant's own before global ones, newest
    version first);
  - on a miss, the embed call runs only when the library holds vectors of the profile's embed
    model for the pair. An empty library costs no model call.
  - `nearest` returns up to `max_examples + 1` rules; `grade` decides.
- **Outcomes** (`RuleMatch`, kept in `ProposedMapping.rule`):

  | Outcome | When | What happens |
  |---|---|---|
  | found | an approved rule for the exact signature | the rule proposes (`source: rule`), confidence 1.0; approving it needs no sandbox run |
  | candidate | none exact; the closest is at or above `candidate` | the rule proposes with its similarity as confidence; approved, it is a pending rule, as doc 10 asks |
  | miss | neither | the Mapping Agent proposes, with similar rules between `example` and `candidate` as examples |

  Each hit carries its rule `id@version`, its approver, and its passed and failed validation
  counts (migration 0023 adds the failed count to `rule_versions`).
- **A rule's form** (`MappingEmit`):
  - the construct's own fields and its GitHub lowering;
  - the item's scope and enforcement come from what its map rules emitted, and win over the
    rule's, so a rule never brings another item's scope. 11.3 stores rules in this form.
  - A rule whose form does not validate for the item is set aside (`set_aside` says why), and
    the agent proposes with the rule as its first example.
- **Examples for the Mapping Agent:**
  - quoted data (`urmp:rule-examples`), after the item: rule, lowering, emit, evidence and
    similarity, never the approver;
  - without examples the task message is as before, so the prompt is unchanged.
- **Decision and story:**
  - the mapping decision names the rule, its validation history and its approver, with Approve
    as the default;
  - for a candidate, it says the item waits for a sandbox run;
  - the story names the rule instead of the agent, and counts the examples an agent got.
- **Settings:** `rules.search` with `candidate` 0.85, `example` 0.70 and `max_examples` 3. The
  example line must be below the candidate line. Profile schema 6.8.0.
- **Records:**
  - the embed call is recorded as agent `rule_search` with prompt version `rule_search@1`, on
    its own invocation id, so it does not count against the Mapping Agent's token budget;
  - a rule's proposal is saved where agent outputs are (source `rule`, migration 0023), so a
    retried activity returns it.

## Consequences
- **Verified:**
  - an exact rule in the library answers a full discovery run with no Mapping Agent call;
  - the run asks with Approve preselected, and nothing is deferred;
  - the candidate, example, set-aside and empty-library paths, on Postgres with a scripted
    embed model;
  - a live check with the example profile's embed model (`tests/live/test_rule_search_live.py`):
    a minimum-reviewers policy with other settings scored 0.971 against a stored one (a
    candidate), and a build-validation policy scored 0.785.
- **Thresholds need tuning on real rules:** the evidence text is structured and shares much of
  its wording, so even an unrelated policy (0.785) lands in doc 10's example band and would be
  shown to the agent. Examples are hints, and a human decides every mapping, but
  `rules.search.example` should be raised once the library holds real rules.
- **Not built yet:**
  - **11.3:** generating rules from approved proposals and validating them in the sandbox, so
    real runs find nothing until rules exist;
  - **11.4:** approval and promotion of rules;
  - **receipts:** the plan manifest does not yet pin the `rule_id@version` an approved mapping
    used.
- **Replay:** history set `2026-12-10-rule-search`.
