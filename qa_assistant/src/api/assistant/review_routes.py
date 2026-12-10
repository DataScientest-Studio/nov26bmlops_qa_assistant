"""Routes for tickets, reviews, documents and monitoring."""

from collections.abc import Callable
from functools import lru_cache

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel, Field

from src.adapters.catalogue.tickets import CatalogueError
from src.core.settings import Settings
from src.domain.models import Review, Ticket
from src.observability.metrics import metrics
from src.store.documents import (
    AuditEvent,
    Document,
    DocumentClass,
    DocumentConflict,
    DocumentDeleted,
    DocumentError,
    DocumentNotFound,
    DocumentResult,
    HeldOutDocument,
    Revision,
)
from src.store.reviews import IdempotencyConflict
from src.workflow.factory import Services, build_services

MAX_DOCUMENT_CHARACTERS = 200_000
ERROR_STATUS = {
    DocumentNotFound: 404,
    DocumentDeleted: 409,
    DocumentConflict: 409,
    HeldOutDocument: 422,
}


@lru_cache
def get_services() -> Services:
    return build_services(
        Settings.from_env(),
        on_finished=lambda status: metrics.reviews.labels(status.value).inc(),
    )


class ReviewRequest(BaseModel):
    ticket_id: str = Field(pattern=r"^TX-\d{1,6}$", description="Catalogue ticket id")
    issue_number: int | None = Field(default=None, ge=1, description="GitHub issue number")


class NewDocument(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    doc_class: DocumentClass
    source: str = Field(min_length=1, max_length=500)
    content: str = Field(min_length=1, max_length=MAX_DOCUMENT_CHARACTERS)


class DocumentContent(BaseModel):
    content: str = Field(min_length=1, max_length=MAX_DOCUMENT_CHARACTERS)


def document_failure(error: DocumentError) -> HTTPException:
    return HTTPException(status_code=ERROR_STATUS.get(type(error), 400), detail=str(error))


def build_router(current_user: Callable[..., str]) -> APIRouter:
    router = APIRouter()
    request_id = Header(default=None, alias="Idempotency-Key", max_length=200)

    def maintainer(
        user: str = Depends(current_user), services: Services = Depends(get_services)
    ) -> str:
        if user not in services.settings.maintainers:
            raise HTTPException(
                status_code=403, detail="Only maintainers may change documents."
            )
        return user

    @router.get("/tickets", response_model=list[Ticket])
    def list_tickets(
        user: str = Depends(current_user), services: Services = Depends(get_services)
    ):
        try:
            return services.tickets.all()
        except CatalogueError as exc:
            raise HTTPException(
                status_code=503, detail="The ticket catalogue is unavailable."
            ) from exc

    @router.post("/reviews", response_model=Review, status_code=201)
    def create_review(
        body: ReviewRequest,
        response: Response,
        key: str | None = request_id,
        user: str = Depends(current_user),
        services: Services = Depends(get_services),
    ):
        try:
            review, created = services.reviews.request_review(
                body.ticket_id, user, body.issue_number, key
            )
        except IdempotencyConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not created:
            response.status_code = 200
        return review

    @router.get("/reviews", response_model=list[Review])
    def list_reviews(
        user: str = Depends(current_user), services: Services = Depends(get_services)
    ):
        return services.review_store.recent()

    @router.get("/reviews/{review_id}", response_model=Review)
    def get_review(
        review_id: str,
        user: str = Depends(current_user),
        services: Services = Depends(get_services),
    ):
        review = services.review_store.get(review_id)
        if review is None:
            raise HTTPException(status_code=404, detail="Review not found.")
        return review

    @router.get("/documents", response_model=list[Document])
    def list_documents(
        user: str = Depends(current_user), services: Services = Depends(get_services)
    ):
        return services.documents.all()

    @router.post("/documents", response_model=DocumentResult, status_code=201)
    def add_document(
        body: NewDocument,
        response: Response,
        key: str | None = request_id,
        user: str = Depends(maintainer),
        services: Services = Depends(get_services),
    ):
        try:
            result = services.documents.add(**body.model_dump(), actor=user, request_id=key)
        except DocumentError as exc:
            raise document_failure(exc) from exc
        if not result.created:
            response.status_code = 200
        return result

    @router.put("/documents/{document_id}", response_model=DocumentResult)
    def edit_document(
        document_id: str,
        body: DocumentContent,
        response: Response,
        key: str | None = request_id,
        user: str = Depends(maintainer),
        services: Services = Depends(get_services),
    ):
        try:
            result = services.documents.edit(document_id, body.content, user, key)
        except DocumentError as exc:
            raise document_failure(exc) from exc
        response.status_code = 201 if result.created else 200
        return result

    @router.delete("/documents/{document_id}", status_code=204)
    def delete_document(
        document_id: str,
        key: str | None = request_id,
        user: str = Depends(maintainer),
        services: Services = Depends(get_services),
    ):
        try:
            services.documents.delete(document_id, user, key)
        except DocumentError as exc:
            raise document_failure(exc) from exc

    @router.get("/documents/{document_id}/revisions", response_model=list[Revision])
    def list_revisions(
        document_id: str,
        user: str = Depends(current_user),
        services: Services = Depends(get_services),
    ):
        try:
            return services.documents.revisions(document_id)
        except DocumentError as exc:
            raise document_failure(exc) from exc

    @router.get("/audit", response_model=list[AuditEvent])
    def audit_log(
        document_id: str | None = None,
        user: str = Depends(current_user),
        services: Services = Depends(get_services),
    ):
        return services.documents.audit(document_id)

    @router.get("/monitoring/summary")
    def monitoring_summary(user: str = Depends(current_user)):
        return metrics.summary()

    # Unauthenticated so that a Prometheus server can scrape it; it holds counts only.
    @router.get("/metrics", include_in_schema=False)
    def prometheus_metrics():
        return Response(content=metrics.render(), media_type=metrics.content_type)

    return router
