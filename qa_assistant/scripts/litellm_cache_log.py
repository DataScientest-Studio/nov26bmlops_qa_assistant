"""Log only the cache status reported by LiteLLM, never request contents."""

import logging

logger = logging.getLogger("uvicorn.error")


async def cache_logger(kwargs, response_obj, start_time, end_time):
    payload = kwargs.get("standard_logging_object") or {}
    cache_hit = payload.get("cache_hit")
    status = "true" if cache_hit is True else "false" if cache_hit is False else "unknown"
    logger.info("litellm_cache cache_hit=%s", status)
