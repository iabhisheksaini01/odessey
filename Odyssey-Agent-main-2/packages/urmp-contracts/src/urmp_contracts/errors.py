from typing import ClassVar

from pydantic import ValidationError


class UrmpError(Exception):
    code: ClassVar[str] = "INTERNAL"
    retryable: ClassVar[bool] = False


class ConfigError(UrmpError):
    code = "CONFIG_INVALID"


class InvalidIdError(UrmpError):
    code = "ID_INVALID"


class MigrationError(UrmpError):
    code = "MIGRATION_INVALID"


class SchemaIncompatibleError(UrmpError):
    code = "SCHEMA_INCOMPATIBLE"


class SecretRefError(ConfigError):
    code = "SECRET_REF_INVALID"


class SecretBackendUnknownError(ConfigError):
    code = "SECRET_BACKEND_UNKNOWN"


class SecretNotFoundError(UrmpError):
    code = "SECRET_NOT_FOUND"


class SecretAccessDeniedError(UrmpError):
    code = "SECRET_ACCESS_DENIED"


class SecretBackendError(UrmpError):
    code = "SECRET_BACKEND_ERROR"


class SecretBackendUnavailableError(SecretBackendError):
    code = "SECRET_BACKEND_UNAVAILABLE"
    retryable = True


class CredentialNotPermittedError(UrmpError):
    code = "CREDENTIAL_NOT_PERMITTED"


class CredentialRejectedError(UrmpError):
    code = "CREDENTIAL_REJECTED"


class CredentialUnavailableError(UrmpError):
    code = "CREDENTIAL_UNAVAILABLE"
    retryable = True


# The ledger or its exports do not form one unbroken hash chain: evidence of tampering or of a
# bug, and never retried (ADR-019).
class LedgerIntegrityError(UrmpError):
    code = "LEDGER_INTEGRITY"


class LedgerExportUnavailableError(UrmpError):
    code = "LEDGER_EXPORT_UNAVAILABLE"
    retryable = True


# Model provider errors, raised by the adapters in urmp_control.llm (ADR-022).
class LlmUnavailableError(UrmpError):
    code = "LLM_UNAVAILABLE"
    retryable = True


# retry_after_seconds is the wait the provider named, when it named one (ADR-042).
class LlmRateLimitedError(LlmUnavailableError):
    code = "LLM_RATE_LIMITED"

    def __init__(self, message: str, *, retry_after_seconds: float | None = None) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class LlmRejectedError(UrmpError):
    code = "LLM_REQUEST_REJECTED"


# The request is larger than the profile's llm.guards.max_input_chars; nothing was sent.
class LlmInputTooLargeError(LlmRejectedError):
    code = "LLM_INPUT_TOO_LARGE"


class LlmBlockedError(UrmpError):
    code = "LLM_BLOCKED"


# A run, an agent type in a run, or one agent invocation has used its LLM budget (doc 10, 4.1).
# Nothing was sent; the agent takes its deterministic fallback.
class BudgetExceededError(UrmpError):
    code = "BUDGET_EXCEEDED"


# The llm_calls record cannot be read or written. Budgets cannot be checked without it, so no
# call is made.
class LlmRecordUnavailableError(UrmpError):
    code = "LLM_RECORD_UNAVAILABLE"
    retryable = True


# The model did not return what was asked for; for structured output, after the one retry.
class LlmOutputInvalidError(UrmpError):
    code = "LLM_OUTPUT_INVALID"


# A skill's deterministic extractor could not produce its records, or the skill has none: the
# entity is marked extraction_failed on the plan (doc 10, 7.1 and WF1).
class ExtractionFailedError(UrmpError):
    code = "EXTRACTION_FAILED"


# The control plane reaches providers only through the MCP gateway (ADR-001, doc 10, 3.4).
class GatewayUnavailableError(UrmpError):
    code = "GATEWAY_UNAVAILABLE"
    retryable = True


# The gateway answered with a protocol error, such as a refused caller token.
class GatewayRefusedError(UrmpError):
    code = "GATEWAY_REFUSED"


# The artifact bucket did not answer a read of a bulk job's rows (ADR-044).
class ArtifactUnavailableError(UrmpError):
    code = "ARTIFACT_UNAVAILABLE"
    retryable = True


# A workflow or activity input or output over the payload limit (doc 10, 5.1; ADR-035).
class PayloadTooLargeError(UrmpError):
    code = "PAYLOAD_TOO_LARGE"


# An entity stored for a run differs from the one now extracted under the same id.
class EntityConflictError(UrmpError):
    code = "ENTITY_CONFLICT"


# A run restarted with other fixed facts (its skill pack, source, target or starter), or an agent
# output that differs from the one stored under its key (ADR-038).
class RunConflictError(UrmpError):
    code = "RUN_CONFLICT"


# What execution would run differs from the approved manifest: stored arguments that no longer
# hash to the approved hash (doc 10, 12.1; ADR-067). Critical, never retried or fixed by itself.
class ManifestMismatchError(UrmpError):
    code = "MANIFEST_MISMATCH"


# The control plane's own database could not be reached; the activity retries.
class StoreUnavailableError(UrmpError):
    code = "STORE_UNAVAILABLE"
    retryable = True


# A human update the workflow refuses (doc 10, 5.3; ADR-037). The validator rejects it before
# it is accepted, so it never reaches the workflow's history.
class NotPendingError(UrmpError):
    code = "NOT_PENDING"


class RoleMissingError(UrmpError):
    code = "ROLE_MISSING"


class FourEyesError(UrmpError):
    code = "FOUR_EYES"


class ChoiceInvalidError(UrmpError):
    code = "CHOICE_INVALID"


# Field path and rule only: pydantic's own text includes the input, which may be a secret.
def describe_validation_error(error: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(part) for part in item['loc']) or '<root>'}: {item['msg']}"
        for item in error.errors(include_input=False, include_url=False)
    )
