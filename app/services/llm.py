"""OpenAI integration: a single chat completion call with timeout and one retry.

Maps OpenAI/client failures to domain errors:
  - timeout                  -> ModelTimeoutError (504)
  - API/connection/other     -> ModelError (502)

The OpenAI client is constructed with the configured per-request timeout. We add
one retry with exponential backoff for transient failures (we disable the SDK's
built-in retries to keep retry/backoff explicit and bounded). API keys are never
logged.

Every attempt that reached OpenAI is reported to the UsageRecorder (provider,
model, tokens, USD cost), including responses that are later rejected as empty.
"""

from __future__ import annotations

import asyncio

import httpx
from openai import (
    APIConnectionError,
    APIError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
    OpenAIError,
)

from app.core.config import Settings
from app.core.errors import ModelError, ModelTimeoutError
from app.core.logging import get_logger
from app.services.provider_costs import (
    ProviderCall,
    UsageRecorder,
    openai_chat_call,
    openai_rejected_call,
    openai_unknown_call,
)
from app.services.runtime_config import RuntimeConfig

logger = get_logger(__name__)

_MAX_ATTEMPTS = 2  # initial attempt + 1 retry
_BACKOFF_BASE_SECONDS = 0.5


class LLMClient:
    """Thin wrapper over AsyncOpenAI chat completions."""

    def __init__(
        self,
        settings: Settings,
        *,
        runtime: RuntimeConfig | None = None,
        recorder: UsageRecorder | None = None,
    ) -> None:
        self._api_key = runtime.openai_api_key if runtime else settings.OPENAI_API_KEY
        self._model = runtime.model if runtime else settings.OPENAI_MODEL
        self._max_output_tokens = (
            runtime.max_output_tokens if runtime else settings.MAX_OUTPUT_TOKENS
        )
        self._recorder = recorder
        self._client = AsyncOpenAI(
            # A placeholder keeps construction lazy; complete() refuses an empty key.
            api_key=self._api_key or "unconfigured",
            timeout=settings.OPENAI_TIMEOUT_SECONDS,
            max_retries=0,
        )

    async def complete(self, messages: list[dict[str, str]]) -> str:
        """Run a chat completion, returning the assistant message content.

        Retries once on timeout/connection errors with exponential backoff.
        Raises ModelTimeoutError (504) on timeout and ModelError (502) otherwise.
        """
        if not self._api_key:
            logger.error("OpenAI API key is not configured (disabled or unreadable)")
            raise ModelError("OpenAI returned a model/API error.")

        last_timeout: Exception | None = None
        last_error: Exception | None = None

        for attempt in range(1, _MAX_ATTEMPTS + 1):
            try:
                response = await self._client.chat.completions.create(
                    model=self._model,
                    messages=messages,  # type: ignore[arg-type]
                    max_tokens=self._max_output_tokens,
                )
            except APITimeoutError as exc:
                await self._record_failure(exc)
                last_timeout = exc
                logger.warning("OpenAI timeout on attempt %d/%d", attempt, _MAX_ATTEMPTS)
            except (APIConnectionError, APIStatusError) as exc:
                await self._record_failure(exc)
                last_error = exc
                logger.warning(
                    "OpenAI API error on attempt %d/%d: %s",
                    attempt,
                    _MAX_ATTEMPTS,
                    type(exc).__name__,
                )
            except OpenAIError as exc:
                # Non-transient client error: do not retry.
                await self._record_failure(exc)
                logger.warning("OpenAI client error: %s", type(exc).__name__)
                raise ModelError("OpenAI returned a model/API error.") from exc
            else:
                # Billed even when the content turns out to be empty below.
                await self._record(openai_chat_call(response, self._model))
                content = self._extract_content(response)
                if content is None:
                    raise ModelError("OpenAI returned an empty/invalid response.")
                return content

            if attempt < _MAX_ATTEMPTS:
                await asyncio.sleep(_BACKOFF_BASE_SECONDS * attempt)

        if last_timeout is not None:
            raise ModelTimeoutError("OpenAI request timed out.") from last_timeout
        raise ModelError("OpenAI returned a model/API error.") from last_error

    async def _record(self, call: ProviderCall) -> None:
        if self._recorder is not None:
            await self._recorder.record(call)

    async def _record_failure(self, exc: OpenAIError) -> None:
        """Account for a failed attempt according to what OpenAI could have billed."""
        if isinstance(exc, APIStatusError):
            await self._record(openai_rejected_call(self._model))
        elif isinstance(exc, APIError) and not _never_sent(exc):
            await self._record(openai_unknown_call(self._model))

    @staticmethod
    def _extract_content(response: object) -> str | None:
        """Safely extract the first choice message content from a response."""
        choices = getattr(response, "choices", None)
        if not choices:
            return None
        message = getattr(choices[0], "message", None)
        if message is None:
            return None
        content = getattr(message, "content", None)
        if not isinstance(content, str) or not content.strip():
            return None
        return content


def _never_sent(exc: BaseException) -> bool:
    """True when the request provably did not reach OpenAI, so nothing can be billed."""
    return isinstance(exc.__cause__, httpx.ConnectError | httpx.ConnectTimeout | httpx.PoolTimeout)
