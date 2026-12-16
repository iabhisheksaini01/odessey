from enum import StrEnum

from urmp_contracts.envelopes import RETRYABLE_TOOL_ERRORS, ToolError, ToolErrorCode


# Raised inside the pipeline and turned into a ToolResult error at its edge. Messages name the
# rule that failed, never caller input.
class GatewayError(Exception):
    def __init__(
        self, code: ToolErrorCode, message: str, *, retry_after_seconds: int | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retry_after_seconds = retry_after_seconds

    def to_tool_error(self) -> ToolError:
        return ToolError(
            code=self.code, message=self.message, retry_after_seconds=self.retry_after_seconds
        )


def denied(message: str) -> GatewayError:
    return GatewayError(ToolErrorCode.AUTHZ_DENIED, message)


# How a provider call failed, as far as a retry is concerned (doc 10, 2.6). The HTTP client
# picks the kind from the status; the idempotent write path decides what a retry may do.
class ProviderFailure(StrEnum):
    REJECTED = "rejected"
    ALREADY_EXISTS = "already_exists"
    UNCERTAIN = "uncertain"
    RATE_LIMITED = "rate_limited"


class ProviderCallError(GatewayError):
    def __init__(
        self,
        failure: ProviderFailure,
        code: ToolErrorCode,
        message: str,
        *,
        status: int | None = None,
        retry_after_seconds: int | None = None,
    ) -> None:
        super().__init__(code, message, retry_after_seconds=retry_after_seconds)
        self.failure = failure
        self.status = status


# 4xx validation or permission errors: the same request will fail again.
def provider_rejected(
    status: int, message: str, code: ToolErrorCode = ToolErrorCode.PROVIDER_REJECTED
) -> ProviderCallError:
    if RETRYABLE_TOOL_ERRORS[code]:
        raise ValueError(f"{code} is retryable; a rejection must not be")
    return ProviderCallError(ProviderFailure.REJECTED, code, message, status=status)


# 409, or a 422 that says the object already exists.
def provider_already_exists(status: int, message: str) -> ProviderCallError:
    return ProviderCallError(
        ProviderFailure.ALREADY_EXISTS, ToolErrorCode.CONFLICT, message, status=status
    )


# Timeout, 5xx or a reset after the request may have been sent: it may or may not have landed.
def provider_uncertain(message: str, status: int | None = None) -> ProviderCallError:
    return ProviderCallError(
        ProviderFailure.UNCERTAIN, ToolErrorCode.PROVIDER_5XX, message, status=status
    )


def provider_rate_limited(
    message: str, retry_after_seconds: int, status: int = 429
) -> ProviderCallError:
    return ProviderCallError(
        ProviderFailure.RATE_LIMITED,
        ToolErrorCode.RATE_LIMITED,
        message,
        status=status,
        retry_after_seconds=retry_after_seconds,
    )
