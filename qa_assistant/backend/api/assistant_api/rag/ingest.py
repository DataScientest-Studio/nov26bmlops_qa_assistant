"""Fill the index from the allowlisted sources. Safe to run again.

Every chunk gets an id built from its source and version, so running this twice
on the same content writes the same documents. Older versions are flagged as not
current, and sources that were deleted or removed are flagged as deleted.
Nothing outside the reader's allowlist is read, and held-out data is refused.

    python -m backend.api.assistant_api.rag.ingest
"""

import json
import logging
import os
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from backend.adapters.github.issues import GitHubIssueError
from backend.api.assistant_api.core.sources import SourceError, SourceReader
from backend.api.assistant_api.rag.chunking import (
    chunk_specification,
    chunk_source,
    chunk_tests,
)
from backend.api.assistant_api.rag.index import IndexingError, SearchIndex
from backend.api.assistant_api.rag.models import Chunk, ChunkKind
from backend.api.assistant_api.store.documents import (
    DocumentDeleted,
    DocumentStore,
    content_hash,
    refuse_held_out,
)
from backend.api.assistant_api.workflow.service import SPEC_SOURCE

logger = logging.getLogger("qa_assistant.rag")

TEST_KINDS = (ChunkKind.TEST, ChunkKind.FIXTURE, ChunkKind.HELPER)
SOURCE_KINDS = (ChunkKind.SOURCE,)


@dataclass
class IngestReport:
    indexed: Counter = field(default_factory=Counter)
    retired: int = 0
    deleted: int = 0
    notes: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def summary(self) -> dict:
        return {
            "indexed": dict(self.indexed),
            "retired": self.retired,
            "deleted": self.deleted,
            "notes": self.notes,
            "errors": self.errors,
        }


class Ingestor:
    def __init__(
        self,
        *,
        index: SearchIndex,
        reader: SourceReader,
        documents: DocumentStore,
        sut_path: Path,
        sut_revision: str | None = None,
    ) -> None:
        self._index = index
        self._reader = reader
        self._documents = documents
        self._sut_path = sut_path
        self._sut_revision = sut_revision

    def run(self) -> IngestReport:
        report = IngestReport()
        self._index.prepare()
        for step in (self._specification, self._tests, self._source):
            try:
                step(report)
            except (SourceError, SyntaxError) as exc:
                report.errors.append(f"{step.__name__.strip('_')}: {exc}")
        self._reconcile_deleted_documents(report)
        return report

    def _write(self, chunks: Sequence[Chunk], report: IngestReport) -> None:
        for chunk in chunks:
            # Fail closed: nothing that looks held out may reach the index.
            refuse_held_out(chunk.source, chunk.text)
        self._index.upsert(chunks)
        report.indexed.update(chunk.kind.value for chunk in chunks)

    def _specification(self, report: IngestReport) -> None:
        text = self._reader.read_text(self._sut_path / SPEC_SOURCE)
        try:
            _, revision = self._documents.sync(
                source=SPEC_SOURCE,
                title="TaxiFare functional specification",
                content=text,
                actor="ingestion",
            )
        except DocumentDeleted:
            report.deleted += self._index.mark_deleted(SPEC_SOURCE)
            report.notes.append(f"{SPEC_SOURCE} is deleted in the document store.")
            return
        chunks = chunk_specification(
            revision.content,
            source=SPEC_SOURCE,
            revision=revision.number,
            content_hash=revision.content_hash,
        )
        self._write(chunks, report)
        report.retired += self._index.retire(SPEC_SOURCE, str(revision.number))

    def _tests(self, report: IngestReport) -> None:
        root = self._sut_path.resolve()
        present: set[str] = set()
        for path in self._reader.list_files(self._sut_path / "tests", "*.py"):
            relative = path.relative_to(root).as_posix()
            try:
                code = self._reader.read_text(path)
            except SourceError as exc:
                report.errors.append(f"{relative} was skipped: {exc}")
                continue
            digest = content_hash(code)
            try:
                chunks = chunk_tests(
                    code, path=relative, content_hash=digest, sha=self._sut_revision
                )
            except SyntaxError:
                report.errors.append(f"{relative} could not be parsed and was skipped.")
                continue
            present.add(relative)
            self._write(chunks, report)
            report.retired += self._index.retire(relative, digest[:12])
        for source in self._index.sources(TEST_KINDS) - present:
            report.deleted += self._index.mark_deleted(source)

    def _source(self, report: IngestReport) -> None:
        root = self._sut_path.resolve()
        present: set[str] = set()
        for path in self._reader.list_files(self._sut_path / "services", "*.py"):
            relative = path.relative_to(root).as_posix()
            try:
                code = self._reader.read_text(path)
            except SourceError as exc:
                report.errors.append(f"{relative} was skipped: {exc}")
                continue
            digest = content_hash(code)
            try:
                chunks = chunk_source(
                    code, path=relative, content_hash=digest, sha=self._sut_revision
                )
            except SyntaxError:
                report.errors.append(f"{relative} could not be parsed and was skipped.")
                continue
            present.add(relative)
            self._write(chunks, report)
            report.retired += self._index.retire(relative, digest[:12])
        for source in self._index.sources(SOURCE_KINDS) - present:
            report.deleted += self._index.mark_deleted(source)

    def _reconcile_deleted_documents(self, report: IngestReport) -> None:
        for document in self._documents.all():
            if document.status == "deleted":
                report.deleted += self._index.mark_deleted(document.source)


def main() -> int:
    import meilisearch  # noqa: F401  (fail early with a clear error if missing)

    from backend.api.assistant_api.core.clients import create_meili_client
    from backend.api.assistant_api.core.config import Settings
    from backend.api.assistant_api.rag.index import MeilisearchIndex
    from backend.api.assistant_api.rag.github_done import sync_from_env
    from backend.api.assistant_api.rag.trello_done import sync_from_env as sync_trello
    from backend.adapters.trello.models import TrelloError
    from backend.api.assistant_api.store.documents import HeldOutDocument
    from backend.api.assistant_api.store.database import Database
    from backend.api.assistant_api.workflow.factory import build_reader

    logging.basicConfig(level=logging.INFO)
    settings = Settings.from_env()
    if settings.meili_url is None:
        print("MEILI_URL and MEILI_KEY are required.", file=sys.stderr)
        return 2
    reader = build_reader(settings)
    database = Database(settings.database_path)
    ingestor = Ingestor(
        index=MeilisearchIndex(create_meili_client(), settings.meili_index),
        reader=reader,
        documents=DocumentStore(database),
        sut_path=settings.sut_path,
        sut_revision=settings.sut_revision,
    )
    report = ingestor.run()
    if settings.rag_enabled and settings.github_enabled:
        try:
            valid, invalid = sync_from_env(database)
            report.notes.append(f"GitHub Done issue synchronization: {valid} valid, {invalid} invalid.")
        except (GitHubIssueError, IndexingError, ValueError, OSError) as exc:
            report.errors.append(f"GitHub Done synchronization failed: {type(exc).__name__}")
    else:
        report.notes.append("GitHub Done issue synchronization skipped: integration or RAG is disabled.")
    if settings.rag_enabled and settings.trello_enabled:
        try:
            valid, invalid = sync_trello(database)
            report.notes.append(f"Trello Done card synchronization: {valid} valid, {invalid} invalid.")
        except (TrelloError, HeldOutDocument, IndexingError, ValueError, OSError) as exc:
            report.errors.append(f"Trello Done synchronization failed: {type(exc).__name__}")
    else:
        report.notes.append("Trello Done card synchronization skipped: integration or RAG is disabled.")
    print(json.dumps(report.summary(), indent=2))
    return 1 if report.errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
