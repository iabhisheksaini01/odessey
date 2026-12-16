import re

from pydantic import JsonValue
from urmp_contracts.envelopes import ToolError

# Secret-like text is masked before a result leaves the gateway or an outcome is stored
# (doc 10, 2.8; ADR-018). Masks are never matched again, so redaction is idempotent. Pipeline
# variable references such as $(name) and ${{ secrets.X }} are not secrets and are kept, because
# pipeline translation needs them. A secret ref (secret://backend/path) names where a secret is
# kept, not its value, and is kept too (ADR-076).
_KEPT_VALUE = r"(?!\$|\[redacted)"

_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"-----BEGIN[A-Z0-9 ]*PRIVATE KEY-----(?:.*?-----END[A-Z0-9 ]*PRIVATE KEY-----|.*)",
            re.DOTALL,
        ),
        "[redacted:private-key]",
    ),
    (
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,255}|github_pat_[A-Za-z0-9_]{22,255})\b"),
        "[redacted:github-token]",
    ),
    # Azure DevOps PATs: the current 84-character form carries AZDO at a fixed place; the
    # legacy form is 52 characters of lower-case base32.
    (re.compile(r"\b[A-Za-z0-9]{76}AZDO[A-Za-z0-9]{4}\b"), "[redacted:ado-pat]"),
    (re.compile(r"\b[a-z2-7]{52}\b"), "[redacted:ado-pat]"),
    (re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"), "[redacted:aws-key]"),
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
        "[redacted:jwt]",
    ),
    (
        re.compile(
            r"(?<![A-Za-z0-9])((?:password|passwd|pwd|accountkey|sharedaccesskey|client_?secret"
            rf"|secret)\s*[=:]\s*)(?!//){_KEPT_VALUE}(?:\"[^\"]*\"|'[^']*'|[^;\s,\"']+)",
            re.IGNORECASE,
        ),
        r"\1[redacted:secret]",
    ),
    (
        re.compile(rf"\b([a-z][a-z0-9+.-]*://[^/\s:@]+:){_KEPT_VALUE}[^/\s@]+@", re.IGNORECASE),
        r"\1[redacted:secret]@",
    ),
    (
        re.compile(rf"\b((?:bearer|basic)\s+){_KEPT_VALUE}[A-Za-z0-9._~+/-]{{16,}}=*", re.I),
        r"\1[redacted:secret]",
    ),
)


def redact_text(text: str) -> str:
    for pattern, mask in _PATTERNS:
        text = pattern.sub(mask, text)
    return text


def redact_json(value: JsonValue) -> JsonValue:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        return [redact_json(item) for item in value]
    if isinstance(value, dict):
        return redact_mapping(value)
    return value


def redact_mapping(value: dict[str, JsonValue]) -> dict[str, JsonValue]:
    return {key: redact_json(item) for key, item in value.items()}


def redact_error(error: ToolError) -> ToolError:
    message = redact_text(error.message)
    return error if message == error.message else error.model_copy(update={"message": message})
