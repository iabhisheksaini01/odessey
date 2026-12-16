# ADR-033: Untrusted content and prompt-injection defence

## Status
Accepted

## Context
Doc 10, 4.5 lists five threats and their controls:

| Threat | Control in doc 10 |
|---|---|
| Injection via source text | agents get no free text by default; when needed it is wrapped in `<untrusted_source origin=…>` with a note that it is data; output is schema-validated |
| Tool abuse | a tool outside the allow-list is `AUTHZ_DENIED`; agents hold no execute tools |
| Privilege escalation via mapping | Plan Reviewer, a deterministic "no proposal may widen effective access" check, and human approval of the plan |
| Exfiltration | outputs scanned for URLs and commands outside allow-lists; Bedrock behind a VPC endpoint; no egress from the control worker except through the gateway |
| Secret leakage into prompts | ADO never returns secret values; the gateway redacts secret-like patterns; Guardrail masking |

Most controls already exist:

- **ADR-018:** the gateway withholds `UntrustedText` from agents and redacts secrets.
- **ADR-029:** the LLM gateway wraps `Untrusted` blocks, scans URLs and uses the guardrail.
- **ADR-011:** gateway authorization.
- **ADR-027 and ADR-030:** read-only agent contexts.

One gap was found. A skill listed in the shaper's `untrusted_skills` gets free text in its tool
results, and the agent template sends tool results to the model as JSON. That text reached the
model without the delimiter or the note. No skill is listed today, so the gap was not
reachable, but it would have opened with the first one (pipeline translation reading YAML).

## Decision
- **Free text in tool replies is quoted.** `render_untrusted` (`urmp_control.llm.guards`) now
  also walks tool reply content.
  - **What it quotes:** each object with exactly the `UntrustedText` keys and a text value. The
    text is replaced, in place, by the same `<untrusted_source origin="...">` wrapper an
    `Untrusted` block gets.
  - **Escaping and the note:** tags inside the text lose their `<`, and the system prompt gets
    the same note.
  - **Origin:** checked again against the `UntrustedText` pattern, since it goes inside the
    delimiter. An origin that fails is `LLM_REQUEST_REJECTED`, and nothing is sent.
  - **Withheld text** (`null`) is left alone.
  - **Where it runs:** quoting happens when the request is sent. Checkpointed messages keep the
    reply as the gateway returned it, as they do for `Untrusted` blocks.
- **An end-to-end test for the injection row.** It uses the seeded org's recorded project list,
  with one description replaced by an injection attempt. The real ADO tool serves it through
  the real gateway to an agent running the agent template and the LLM gateway. Only the model is
  scripted.
  - **By default:** the model never sees the text, only its origin.
  - **With the skill listed in `untrusted_skills`:** the model sees the text once, inside the
    wrapper, and the system prompt carries the note.
- **Where each row stands:**

| Threat | Built and tested in |
|---|---|
| Injection via source text | withheld at the gateway (`test_shape`), quoted in blocks and replies (`test_llm_guards`), end to end (`test_injection_defence`), output schema and agent validators (`test_llm_gateway`, `test_entity_agent`) |
| Tool abuse | agent token calling a write tool is denied (`test_authz`); a tool name outside the context gets an error reply and no gateway call (`test_agent_template`); a context refuses tools that are not read-only (`test_agent_context`) |
| Privilege escalation via mapping | not built: see below |
| Exfiltration | URLs outside `allowed_url_hosts` are refused (`test_llm_guards`, `test_llm_gateway`, `test_agent_template`); command scan not built: see below |
| Secret leakage | gateway redaction (`test_redact`, `test_shape`); guardrail masking on Bedrock (`test_llm_bedrock`) |

## Consequences
- **Not built: the widen-access check.** "No proposal may widen effective access" compares
  source and target effective access. It needs the access engine (doc 10, Phase 8), the
  `MappingProposal` contract (8.2) and the plan the Plan Reviewer reads (Phase 10). It is built
  there.
- **Not built: the command scan.** No output contract has a field that holds a command; the
  first is the pipeline translation `RuleProposal` (Track B). A pattern scan over every string
  would also refuse pipeline variable references (`$(x)`, `${{ secrets.X }}`), which canonical
  pipeline data keeps on purpose (ADR-018). Allow-lists of commands are per field, so the scan
  is built with the first contract that carries commands.
- **Infrastructure, not code:**
  - the Bedrock VPC endpoint and its policy;
  - no internet egress from the control worker except through the gateway;
  - the guardrail's filter settings.

  These belong to the AWS deployment, which is outside POC scope.
- **Names reach the model unquoted.** Repository, project and branch names, display names and
  task scopes are metadata, not `UntrustedText`, and the gateway cannot tell free text from a
  name (ADR-018). A name can still carry an injection attempt. What limits the damage:
  - agents hold read tools only;
  - outputs are schema-checked and the entity agent's ids are checked against its skill;
  - every write needs an approved plan.
- **The development provider has no guardrail.** Gemini has no Bedrock Guardrail, so on
  Gemini, secret masking is gateway redaction alone. Production uses Bedrock.
- **`untrusted_skills` is not in the profile yet.** The shaper takes it, but
  `gateway_from_settings` passes none, so every agent has free text withheld. It becomes a
  setting with the first skill that needs it.
