"""Domain errors exposed by the provider-independent LLM layer."""


class LlmError(Exception):
    """Base class for failures produced while working with an LLM."""

    def __init__(self, detail: str, *, provider: str | None = None) -> None:
        super().__init__(detail)
        self.provider = provider
        self.detail = detail


class LlmTemporaryError(LlmError):
    """A transient provider failure which may be retried."""

    def __init__(
        self,
        detail: str,
        *,
        provider: str | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(detail, provider=provider)
        self.retry_after = retry_after


class LlmPermanentError(LlmError):
    """A provider or request failure which must not be retried immediately."""


class LlmBadOutputError(LlmError):
    """The model returned unusable or over-limit output."""


class LlmRefusalError(LlmBadOutputError):
    """The model refused to answer the requested task."""
