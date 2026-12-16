# ADR-027: Agent context from a skill, and tool binding

## Status
Accepted

Amended by [ADR-031](adr-031-agent-catalog-and-entity-agent.md) and
[ADR-032](adr-032-prompt-registry.md).

## Context
Doc 10 (3.4) says that for each agent invocation the control plane compiles three things:

- a system prompt: the agent's prompt template, the skill's `SKILL.md` body and the output
  contract;
- a tool config: the skill's read tools, with schemas from the gateway's `tools/list`, plus one
  `submit_result` tool whose input schema is the skill's `schema.json`;
- a caller JWT with the skill and its `tool_allowlist_hash`.

What the code had, and what it lacked:

- **Tool names.** Gateway tool names have dots (`ado.git.list_repos`). Bedrock's Converse API
  allows only `[a-zA-Z0-9_-]`, 1 to 64 characters, in a tool name. Gemini allows dots when a
  function is declared, but its call and reply name fields do not list them. The doc's own
  Bedrock example uses a dotted name, which Bedrock would reject.
- **Descriptions.** Gateway tools had no descriptions, so `tools/list` gave the model none.
- **MCP client.** The control plane had no way to call the gateway over MCP.
- **Prompt registry.** The prompt template comes from the prompt registry (4.4), which is not
  built.
- **Token order.** An agent needs its token before it can list tools, so the allow-list hash
  cannot come from the listing.
- **Schema metadata.** `schema.json` carries `$schema`, `$id` and `version`. These are
  metadata, not constraints, and ADR-024 left open whether providers accept them.

## Decision
- **Context** (`urmp_control.agents.context.compile_agent_context`). It takes:
  - the prompt;
  - the loaded skill;
  - the tools the gateway listed for the agent's token;
  - the run id and the tenant.

  It returns:
  - the agent name, prompt version and skill ref;
  - the system prompt: the prompt text, then `# Skill <ref>` and the `SKILL.md` body, then
    `# Output`, which names `submit_result` and the schema's `$id` and version;
  - one tool per read grant, in name order, then `submit_result`;
  - the output model;
  - the caller context;
  - a map from model tool names back to gateway tool names.

  It refuses the following:
  - a skill without a `canonical` type, because agents submit contract models only (coding
    standards);
  - a granted tool the gateway does not list;
  - a listed tool the skill does not grant;
  - a listed tool that is not read-only;
  - a tool name too long for a model.
- **Model tool names.** The model sees each gateway name with `.` replaced by `-`. Gateway
  names never contain `-`, so the mapping is one to one. `gateway_tool(name)` maps a name the
  model returns back to a gateway tool. It returns a name only for the skill's read tools, never
  for `submit_result` or anything else, so model output cannot name a tool outside the
  allow-list.
- **Caller first** (`agent_caller`). It builds the read-only `agent:<name>` caller, with the
  skill ref and the hash of the skill's read grants. The control plane mints the token from it,
  lists tools with that token, then compiles. The compiled caller is the same value.
- **`submit_result`.** `urmp_control.llm.gateway.submit_tool(model)` is now the one place this
  tool is built. `invoke_structured` and the context both use it. Its parameters are the output
  model's JSON schema, which is `schema.json` without `$schema`, `$id` and `version`. The
  pack loader already makes `schema.json` equal the generated schema, so the two cannot drift.
- **Gateway client** (`urmp_control.gateway_client.list_gateway_tools`). It uses the MCP SDK
  client over streamable HTTP. The http client carries the token. The client:
  - reads every page of the list;
  - bypasses the client cache, because the list depends on the caller;
  - maps a protocol error to `GATEWAY_REFUSED`;
  - maps a transport error to `GATEWAY_UNAVAILABLE` (retryable). The SDK may raise these
    inside an exception group.

  `urmp-control` now depends on `mcp` and `httpx2`, which are already locked for the gateway.
- **Tool descriptions.** Every gateway tool now needs a description: the registry refuses a tool
  without one, and `tools/list` sends it. The eight ADO tools have one-sentence descriptions of
  what they return.
- **Prompt.** `AgentPrompt` (agent, version, text) stands in for the registry's output. The
  version must belong to the agent and the text must not be blank. The registry (4.4) will load
  it from `skills/prompts/{agent}/v{n}.md`.

## Consequences
- An integration test runs the doc's flow against the gateway built from the profile, for every
  skill with a canonical type: mint the agent token, list tools over MCP, compile. The
  compiled tools are exactly the skill's read tools.
- **Not verified yet.** A live test sends a compiled context to Gemini. It checks
  that the model calls a tool by its model name with the right arguments, and that Gemini accepts
  the skill's `submit_result` schema. It needs `GEMINI_API_KEY` and has not run yet.
- **Agent output includes `id` and `source`.** The repo skill's records include them, and both
  must come from deterministic code (ADR-009), not from a model. Phase 4.2 or 7.3 must either
  have the control plane fill them or check them against `make_entity_id` before accepting a
  record.
- **Argument limits are not in the tool schemas.** They stay out of the schemas the model sees,
  and the gateway enforces them. A model can still try a value outside a limit and get
  `AUTHZ_DENIED`.
- **Not done here:**
  - Prompt caching marks (Bedrock `cachePoint`) are an adapter concern, for when the Bedrock
    adapter exists.
  - The LangGraph loop that uses the context (reason, act, validate) is 4.2.
- A new tool must have a description, or the gateway refuses to start.
