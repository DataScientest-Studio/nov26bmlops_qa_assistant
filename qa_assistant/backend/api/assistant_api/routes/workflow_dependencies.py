from functools import lru_cache

from fastapi import Depends, Header, HTTPException

from backend.api.assistant_api.core.config import Settings
from backend.api.assistant_api.observability.metrics import metrics
from backend.api.assistant_api.routes.common import get_current_user
from backend.api.assistant_api.workflow.factory import Services, build_services


@lru_cache
def get_services() -> Services:
    return build_services(
        Settings.from_env(),
        on_finished=lambda status: metrics.reviews.labels(status.value).inc(),
    )


def maintainer(
    user: str = Depends(get_current_user),
    services: Services = Depends(get_services),
) -> str:
    if user not in services.settings.maintainers:
        raise HTTPException(status_code=403, detail="Only maintainers may change documents.")
    return user


request_id = Header(default=None, alias="Idempotency-Key", max_length=200)
