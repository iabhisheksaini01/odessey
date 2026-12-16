# ADR-003: AWS Bedrock behind an internal LLM gateway

## Status
Accepted

Amended by [ADR-022](adr-022-llm-provider-adapters.md) and
[ADR-029](adr-029-llm-gateway-bedrock-budgets-guards.md).

## Context
Several agents call a model. Each call needs the same controls: structured output, token and cost
budgets, guardrails, prompt versioning and a record for audit. The model provider may change, and
model availability differs by AWS region.

## Decision
- All model calls go through one module, the LLM gateway in `urmp_control.llm`. No other code
  creates a Bedrock client.
- The provider is AWS Bedrock, using the Converse API.
- Structured output uses a forced tool call whose input schema comes from `urmp-contracts`. The
  result is validated; one retry with the validation error is allowed, then the call goes to a
  human decision.
- Code refers to model aliases (`reasoning`, `fast`, `embed`). Config maps aliases to Bedrock model
  or inference-profile IDs.
- Every call records model, prompt version, tokens, cost, latency and run ID. Budgets are enforced
  in the gateway.
- Bedrock Guardrails are applied on every call. Traffic uses a VPC endpoint in deployed
  environments.
- Region: `ap-south-1` if the chosen models are offered there, otherwise an APAC cross-region
  inference profile. This is verified before the first build that calls a model.

## Consequences
- Changing provider or model touches one module and config, not the agents.
- Bedrock-specific features (guardrails, inference profiles) are wrapped, so a future provider
  needs equivalents or explicit gaps.
- Callers cannot raise their own budgets.
