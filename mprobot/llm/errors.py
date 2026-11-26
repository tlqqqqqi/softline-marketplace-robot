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


class LlmBudgetExhausted(LlmError):
    """The caller's request budget is spent: raised before the request, never sent, never retried. The chain
    does not catch it, so it ends the whole run."""


class LlmBadOutputError(LlmError):
    """The model returned unusable or over-limit output.

    A billable answer (refusal, truncation) keeps its usage so the call log still records tokens and cost.
    """

    def __init__(
        self,
        detail: str,
        *,
        provider: str | None = None,
        resolved_model: str | None = None,
        tokens_in: int | None = None,
        tokens_out: int | None = None,
        cost_usd: object = None,
    ) -> None:
        super().__init__(detail, provider=provider)
        self.resolved_model = resolved_model
        self.tokens_in = tokens_in
        self.tokens_out = tokens_out
        self.cost_usd = cost_usd


class LlmRefusalError(LlmBadOutputError):
    """The model refused to answer the requested task."""
