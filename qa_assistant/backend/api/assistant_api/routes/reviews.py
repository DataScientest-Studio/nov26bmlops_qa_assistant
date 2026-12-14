from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field

from backend.api.assistant_api.domain.models import Review
from backend.api.assistant_api.routes.common import get_current_user
from backend.api.assistant_api.routes.workflow_dependencies import get_services, request_id
from backend.api.assistant_api.store.reviews import IdempotencyConflict
from backend.api.assistant_api.workflow.factory import Services

router = APIRouter()


class ReviewRequest(BaseModel):
    ticket_id: str = Field(pattern=r"^TX-\d{1,6}$", description="Catalogue ticket id")
    issue_number: int | None = Field(default=None, ge=1, description="GitHub issue number")


@router.post("/reviews", response_model=Review, status_code=201)
def create_review(
    body: ReviewRequest,
    response: Response,
    key: str | None = request_id,
    user: str = Depends(get_current_user),
    services: Services = Depends(get_services),
):
    try:
        review, created = services.reviews.request_review(body.ticket_id, user, body.issue_number, key)
    except IdempotencyConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not created:
        response.status_code = 200
    return review


@router.get("/reviews", response_model=list[Review])
def list_reviews(
    user: str = Depends(get_current_user), services: Services = Depends(get_services)
):
    return services.review_store.recent()


@router.get("/reviews/{review_id}", response_model=Review)
def get_review(
    review_id: str,
    user: str = Depends(get_current_user),
    services: Services = Depends(get_services),
):
    review = services.review_store.get(review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="Review not found.")
    return review
