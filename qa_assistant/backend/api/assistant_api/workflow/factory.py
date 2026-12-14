"""Wire the workflow from settings."""

from collections.abc import Callable
from dataclasses import dataclass

from backend.adapters.catalog.tickets import CatalogueTicketSource
from backend.api.assistant_api.core.config import Settings
from backend.api.assistant_api.core.sources import SourceReader
from backend.api.assistant_api.domain.models import ReviewStatus
from backend.api.assistant_api.store.database import Database
from backend.api.assistant_api.store.documents import DocumentStore
from backend.api.assistant_api.store.reviews import ReviewStore
from backend.api.assistant_api.workflow.service import SPEC_SOURCE, ReviewService


@dataclass(frozen=True)
class Services:
    settings: Settings
    tickets: CatalogueTicketSource
    reviews: ReviewService
    review_store: ReviewStore
    documents: DocumentStore


def build_services(
    settings: Settings,
    on_finished: Callable[[ReviewStatus], None] = lambda status: None,
) -> Services:
    # The only files the workflow may read. Held-out data is not part of the list.
    reader = SourceReader(
        [
            settings.sut_path / SPEC_SOURCE,
            settings.sut_path / "tests",
            settings.catalogue_path / "tabular_data",
            settings.catalogue_path / "source_documents",
        ]
    )
    database = Database(settings.database_path)
    tickets = CatalogueTicketSource(settings.catalogue_path, reader)
    review_store = ReviewStore(database)
    documents = DocumentStore(database)
    reviews = ReviewService(
        tickets=tickets,
        reviews=review_store,
        documents=documents,
        reader=reader,
        sut_path=settings.sut_path,
        sut_revision=settings.sut_revision,
        on_finished=on_finished,
    )
    return Services(settings, tickets, reviews, review_store, documents)
