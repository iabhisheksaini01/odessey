from collections.abc import Mapping, Sequence

from pydantic import JsonValue
from urmp_contracts.digest import sha256_digest
from urmp_contracts.rules import RuleHit, RuleMatch, RuleNeighbour, StoredRule
from urmp_contracts.settings import RuleSearchSettings

# search_existing_rule (doc 10, 11.2; ADR-064), the part that decides. Pure: the activity does
# the reads and the embed call.

# RuleVersion.evidence's limit: the text a rule is stored with is the text it is searched by.
EVIDENCE_MAX_CHARS = 4000
# The evidence's form; bump it when the text changes, since old vectors then compare badly.
EVIDENCE_VERSION = "rule_search@1"


def _leaves(path: str, value: JsonValue) -> list[str]:
    if isinstance(value, dict):
        if not value:
            return [f"{path}: empty"]
        return [line for key in value for line in _leaves(f"{path}.{key}" if path else key,
                                                          value[key])]  # fmt: skip
    if isinstance(value, list):
        if not value:
            return [f"{path}[]: empty"]
        return [line for element in value for line in _leaves(f"{path}[]", element)]
    if isinstance(value, bool):
        return [f"{path}: {'true' if value else 'false'}"]
    if isinstance(value, int | float):
        return [f"{path}: {value}"]
    if value is None:
        return [f"{path}: null"]
    # Free text can be a name, an email or a description: only its place is kept.
    return [f"{path}: text"]


# What the similarity search embeds for an item: its entity, its signature and the shape of its
# settings. Only booleans, numbers and nulls keep their values, so no free text (names, emails,
# descriptions) reaches the embed model. The same item always gives the same text.
def rule_evidence(entity: str, signature: str, item: Mapping[str, JsonValue]) -> str:
    lines = [f"entity: {entity}", f"signature: {signature}"]
    lines += sorted(set(_leaves("", dict(item))))
    text = ""
    for line in lines:
        if len(text) + len(line) + 1 > EVIDENCE_MAX_CHARS:
            break
        text += line + "\n"
    return text.rstrip("\n")


def evidence_digest(text: str) -> str:
    return sha256_digest(text.encode("utf-8"))


# Exact first, the tenant's own before global ones (the store's order); then the closest
# similar rule at or over the candidate line; similar ones under it are examples.
def grade(
    evidence: str,
    exact: Sequence[StoredRule],
    near: Sequence[RuleNeighbour],
    search: RuleSearchSettings,
) -> RuleMatch:
    digest = evidence_digest(evidence)
    if exact:
        return RuleMatch(outcome="found", evidence_sha256=digest, hit=RuleHit.of(exact[0]))
    ranked = sorted(near, key=lambda n: -n.similarity)
    best = ranked[0] if ranked and ranked[0].similarity >= search.candidate else None
    examples = tuple(
        RuleHit.of(n.rule, n.similarity)
        for n in ranked
        if search.example <= n.similarity < search.candidate
    )[: search.max_examples]
    if best is not None:
        hit = RuleHit.of(best.rule, best.similarity)
        return RuleMatch(outcome="candidate", evidence_sha256=digest, hit=hit, examples=examples)
    return RuleMatch(outcome="miss", evidence_sha256=digest, examples=examples)
