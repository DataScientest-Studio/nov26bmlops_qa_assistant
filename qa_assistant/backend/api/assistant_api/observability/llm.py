"""Record latency, tokens and estimated cost of every model call.
Prompts and responses are never logged. Cost is estimated only when both prices
are configured; no default price is assumed.
"""

import logging
import os
import time
from collections.abc import Callable, Mapping
from uuid import UUID

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.outputs import LLMResult

from backend.api.assistant_api.observability.metrics import Metrics

logger = logging.getLogger("qa_assistant.llm")


def configured_prices(
    env: Mapping[str, str] = os.environ,
) -> tuple[float, float] | None:
    """US dollars per million input and output tokens, if both are set."""
    try:
        prices = (
            float(env["LLM_INPUT_COST_PER_MTOK"]),
            float(env["LLM_OUTPUT_COST_PER_MTOK"]),
        )
    except (KeyError, ValueError):
        return None
    return prices if min(prices) >= 0 else None


class LLMMetricsHandler(BaseCallbackHandler):
    def __init__(
        self,
        metrics: Metrics,
        model: str,
        prices: tuple[float, float] | None = None,
        clock: Callable[[], float] = time.perf_counter,
        proxy_cache_enabled: bool = False,
    ):
        self._metrics = metrics
        self._model = model
        self._prices = prices
        self._clock = clock
        self._proxy_cache_enabled = proxy_cache_enabled
        self._started: dict[UUID, float] = {}

    def on_chat_model_start(
        self, serialized, messages, *, run_id: UUID, **kwargs
    ) -> None:
        self._started[run_id] = self._clock()

    def on_llm_start(self, serialized, prompts, *, run_id: UUID, **kwargs) -> None:
        self._started[run_id] = self._clock()

    def on_llm_end(self, response: LLMResult, *, run_id: UUID, **kwargs) -> None:
        elapsed = self._finish(run_id, "success")
        usage = self._usage(response)
        served_model, fallbacks = self._served(response)
        source = (
            self._response_source(response)
            if self._proxy_cache_enabled
            else "direct_provider"
        )
        self._metrics.llm_response_sources.labels(source).inc()
        cache_hit = source == "redis_cache"
        if fallbacks and not cache_hit:
            self._metrics.llm_fallbacks.labels(self._model).inc()
            logger.warning(
                "llm_fallback model=%s served_model=%s fallbacks=%s",
                self._model,
                served_model or "unknown",
                fallbacks,
            )
        cost = None
        if usage and not cache_hit:
            for direction in ("input", "output"):
                self._metrics.llm_tokens.labels(self._model, direction).inc(
                    usage[f"{direction}_tokens"]
                )
        if usage and self._prices and not cache_hit:
            cost = (
                usage["input_tokens"] * self._prices[0]
                + usage["output_tokens"] * self._prices[1]
            ) / 1_000_000
            self._metrics.llm_cost.labels(self._model).inc(cost)
        elif not cache_hit:
            self._metrics.llm_unpriced.labels(self._model).inc()
        logger.info(
            "llm_call model=%s served_model=%s source=%s outcome=success seconds=%.3f "
            "input_tokens=%s output_tokens=%s cost_usd=%s",
            self._model,
            served_model or "unknown",
            source,
            elapsed,
            usage["input_tokens"] if usage and not cache_hit else "unknown",
            usage["output_tokens"] if usage and not cache_hit else "unknown",
            f"{cost:.6f}" if cost is not None else "unknown",
        )

    def on_llm_error(self, error: BaseException, *, run_id: UUID, **kwargs) -> None:
        elapsed = self._finish(run_id, "error")
        logger.warning(
            "llm_call model=%s outcome=error seconds=%.3f error=%s",
            self._model,
            elapsed,
            type(error).__name__,
        )

    def _finish(self, run_id: UUID, outcome: str) -> float:
        started = self._started.pop(run_id, None)
        elapsed = self._clock() - started if started is not None else 0.0
        self._metrics.llm_calls.labels(self._model, outcome).inc()
        self._metrics.llm_duration.labels(self._model).observe(elapsed)
        return elapsed

    @staticmethod
    def _served(response: LLMResult) -> tuple[str | None, int]:
        """Model that actually answered and how many proxy fallbacks it took.

        The proxy reports fallbacks in the x-litellm-attempted-fallbacks header;
        without that header (direct provider calls) the count is zero.
        """
        metadata = LLMMetricsHandler._response_metadata(response)
        headers = LLMMetricsHandler._response_headers(metadata)
        try:
            fallbacks = max(int(headers.get("x-litellm-attempted-fallbacks", 0)), 0)
        except (TypeError, ValueError):
            fallbacks = 0
        return metadata.get("model_name"), fallbacks

    @staticmethod
    def _response_source(response: LLMResult) -> str:
        headers = LLMMetricsHandler._response_headers(
            LLMMetricsHandler._response_metadata(response)
        )
        return (
            "redis_cache"
            if "x-litellm-cache-key" in headers
            else "llm_provider"
        )

    @staticmethod
    def _response_metadata(response: LLMResult) -> dict:
        for generations in response.generations:
            for generation in generations:
                message = getattr(generation, "message", None)
                if message is not None:
                    return getattr(message, "response_metadata", None) or {}
        return {}

    @staticmethod
    def _response_headers(metadata: dict) -> dict[str, object]:
        return {
            str(key).lower(): value
            for key, value in (metadata.get("headers") or {}).items()
        }

    @staticmethod
    def _usage(response: LLMResult) -> dict | None:
        for generations in response.generations:
            for generation in generations:
                message = getattr(generation, "message", None)
                usage = getattr(message, "usage_metadata", None)
                if usage:
                    return usage
        return None
