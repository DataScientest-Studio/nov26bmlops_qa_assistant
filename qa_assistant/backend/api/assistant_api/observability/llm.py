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
    ):
        self._metrics = metrics
        self._model = model
        self._prices = prices
        self._clock = clock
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
        cost = None
        if usage:
            for direction in ("input", "output"):
                self._metrics.llm_tokens.labels(self._model, direction).inc(
                    usage[f"{direction}_tokens"]
                )
        if usage and self._prices:
            cost = (
                usage["input_tokens"] * self._prices[0]
                + usage["output_tokens"] * self._prices[1]
            ) / 1_000_000
            self._metrics.llm_cost.labels(self._model).inc(cost)
        else:
            self._metrics.llm_unpriced.labels(self._model).inc()
        logger.info(
            "llm_call model=%s outcome=success seconds=%.3f input_tokens=%s "
            "output_tokens=%s cost_usd=%s",
            self._model,
            elapsed,
            usage["input_tokens"] if usage else "unknown",
            usage["output_tokens"] if usage else "unknown",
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
    def _usage(response: LLMResult) -> dict | None:
        for generations in response.generations:
            for generation in generations:
                message = getattr(generation, "message", None)
                usage = getattr(message, "usage_metadata", None)
                if usage:
                    return usage
        return None
