from contextlib import asynccontextmanager

from fastapi import FastAPI

from backend.api.assistant_api.core.logging import configure_logging
from backend.api.assistant_api.routes import (
    analyze,
    chat,
    explain_test,
    full_pipeline,
    generate_test,
    history,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_logging()
    yield


app = FastAPI(
    title="Assistant API",
    description="API for interacting with the assistant",
    version="1.0.0",
    lifespan=lifespan,
)

app.include_router(analyze.router, tags=["analyze"])
app.include_router(generate_test.router, tags=["generate-test"])
app.include_router(explain_test.router, tags=["explain-test"])
app.include_router(full_pipeline.router, tags=["full-pipeline"])
app.include_router(chat.router, tags=["chat"])
app.include_router(history.router, tags=["history"])