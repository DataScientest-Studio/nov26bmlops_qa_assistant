"""Search indexes: an in-memory one for tests and evaluation, and Meilisearch.

Both keep every version of a chunk and flag the old ones instead of deleting
them, so that a report that cited an old revision can still be explained.
Searches return only current, not deleted chunks.
"""

import json
import math
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from typing import Protocol

from backend.api.assistant_api.rag.models import Chunk, ChunkKind, Passage

# Only these fields are searched. The spec references of a story are not among them.
SEARCHABLE = ("heading", "text", "symbol", "ticket_id", "criterion_id")
FILTERABLE = ("kind", "source", "version", "ticket_id", "criterion_id", "current", "deleted")
FILTER_KEYS = frozenset(FILTERABLE) - {"current", "deleted"}


class IndexingError(Exception):
    pass


class SearchIndex(Protocol):
    def prepare(self) -> None: ...

    def upsert(self, chunks: Sequence[Chunk]) -> None: ...

    def retire(self, source: str, keep_version: str) -> int:
        """Flag the other versions of a source as not current."""
        ...

    def mark_deleted(self, source: str) -> int: ...

    def sources(self, kinds: Iterable[ChunkKind]) -> set[str]:
        """Sources that still have chunks that are not deleted."""
        ...

    def search(
        self,
        query: str,
        *,
        k: int,
        kinds: Sequence[ChunkKind] = (),
        filters: Mapping[str, str] | None = None,
    ) -> list[Passage]: ...

    def count(self) -> int: ...


def check_filters(filters: Mapping[str, str] | None) -> dict[str, str]:
    filters = dict(filters or {})
    unknown = set(filters) - FILTER_KEYS
    if unknown:
        raise ValueError(f"Unsupported filter: {', '.join(sorted(unknown))}")
    return filters


def tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


class MemoryIndex:
    """BM25 over the searchable fields. Deterministic; needs no service."""

    def __init__(self) -> None:
        self._chunks: dict[str, Chunk] = {}

    def prepare(self) -> None:
        return None

    def upsert(self, chunks: Sequence[Chunk]) -> None:
        for chunk in chunks:
            self._chunks[chunk.id] = chunk.model_copy()

    def _flag(self, source: str, keep_version: str | None, **changes) -> int:
        changed = 0
        for key, chunk in self._chunks.items():
            if chunk.source != source:
                continue
            if keep_version is not None and chunk.version == keep_version:
                continue
            if any(getattr(chunk, name) != value for name, value in changes.items()):
                self._chunks[key] = chunk.model_copy(update=changes)
                changed += 1
        return changed

    def retire(self, source: str, keep_version: str) -> int:
        return self._flag(source, keep_version, current=False)

    def mark_deleted(self, source: str) -> int:
        return self._flag(source, None, deleted=True)

    def sources(self, kinds: Iterable[ChunkKind]) -> set[str]:
        wanted = set(kinds)
        return {
            chunk.source
            for chunk in self._chunks.values()
            if chunk.kind in wanted and not chunk.deleted
        }

    def count(self) -> int:
        return len(self._chunks)

    def search(
        self,
        query: str,
        *,
        k: int,
        kinds: Sequence[ChunkKind] = (),
        filters: Mapping[str, str] | None = None,
    ) -> list[Passage]:
        filters = check_filters(filters)
        candidates = [
            chunk
            for chunk in self._chunks.values()
            if chunk.current
            and not chunk.deleted
            and (not kinds or chunk.kind in kinds)
            and all(str(getattr(chunk, name)) == value for name, value in filters.items())
        ]
        terms = set(tokens(query))
        if not candidates or not terms or k <= 0:
            return []
        documents = {
            chunk.key: Counter(
                token for name in SEARCHABLE for token in tokens(str(getattr(chunk, name) or ""))
            )
            for chunk in candidates
        }
        average = sum(sum(c.values()) for c in documents.values()) / len(documents) or 1
        scored = []
        for chunk in candidates:
            counts = documents[chunk.key]
            length = sum(counts.values())
            score = 0.0
            for term in terms:
                frequency = counts.get(term, 0)
                if not frequency:
                    continue
                containing = sum(1 for other in documents.values() if term in other)
                idf = math.log(1 + (len(documents) - containing + 0.5) / (containing + 0.5))
                score += idf * frequency * 2.2 / (frequency + 1.2 * (0.25 + 0.75 * length / average))
            if score > 0:
                scored.append((score, chunk))
        scored.sort(key=lambda item: (-item[0], item[1].key))
        return [Passage(chunk=chunk, score=round(score, 6)) for score, chunk in scored[:k]]


def quote(value: str) -> str:
    return json.dumps(value)


class MeilisearchIndex:
    """Lexical search in Meilisearch. Embeddings are not written or used yet."""

    BATCH = 100
    PAGE = 1000

    def __init__(self, client, uid: str, timeout_ms: int = 60_000) -> None:
        self._client = client
        self._uid = uid
        self._timeout_ms = timeout_ms

    @property
    def _index(self):
        return self._client.index(self._uid)

    def _wait(self, task) -> None:
        result = self._client.wait_for_task(task.task_uid, timeout_in_ms=self._timeout_ms)
        if result.status != "succeeded":
            raise IndexingError(f"Index task {task.task_uid} {result.status}")

    def prepare(self) -> None:
        """Create the index if needed and apply the search settings (idempotent)."""
        try:
            self._client.get_index(self._uid)
        except Exception:
            self._wait(self._client.create_index(self._uid, {"primaryKey": "id"}))
        self._wait(
            self._index.update_settings(
                {
                    "searchableAttributes": list(SEARCHABLE),
                    "filterableAttributes": list(FILTERABLE),
                }
            )
        )

    def upsert(self, chunks: Sequence[Chunk]) -> None:
        documents = [chunk.document() for chunk in chunks]
        for start in range(0, len(documents), self.BATCH):
            self._wait(self._index.add_documents(documents[start : start + self.BATCH]))

    def _ids(self, expression: str) -> list[str]:
        found: list[str] = []
        while True:
            page = self._index.get_documents(
                {"filter": expression, "fields": ["id"], "limit": self.PAGE, "offset": len(found)}
            )
            found += [item.id for item in page.results]
            if len(page.results) < self.PAGE:
                return found

    def _flag(self, ids: list[str], **changes) -> None:
        for start in range(0, len(ids), self.BATCH):
            self._wait(
                self._index.update_documents(
                    [{"id": item, **changes} for item in ids[start : start + self.BATCH]]
                )
            )

    def retire(self, source: str, keep_version: str) -> int:
        expression = (
            f"source = {quote(source)} AND version != {quote(keep_version)} AND current = true"
        )
        ids = self._ids(expression)
        self._flag(ids, current=False)
        return len(ids)

    def mark_deleted(self, source: str) -> int:
        ids = self._ids(f"source = {quote(source)} AND deleted = false")
        self._flag(ids, deleted=True)
        return len(ids)

    def sources(self, kinds: Iterable[ChunkKind]) -> set[str]:
        names = " OR ".join(f"kind = {quote(kind.value)}" for kind in kinds)
        found: set[str] = set()
        offset = 0
        while names:
            page = self._index.get_documents(
                {
                    "filter": f"({names}) AND deleted = false",
                    "fields": ["source"],
                    "limit": self.PAGE,
                    "offset": offset,
                }
            )
            found |= {item.source for item in page.results}
            if len(page.results) < self.PAGE:
                break
            offset += self.PAGE
        return found

    def count(self) -> int:
        return self._index.get_stats().number_of_documents

    def search(
        self,
        query: str,
        *,
        k: int,
        kinds: Sequence[ChunkKind] = (),
        filters: Mapping[str, str] | None = None,
    ) -> list[Passage]:
        filters = check_filters(filters)
        if not query.strip() or k <= 0:
            return []
        conditions = ["current = true", "deleted = false"]
        if kinds:
            conditions.append("(" + " OR ".join(f"kind = {quote(item.value)}" for item in kinds) + ")")
        conditions += [f"{name} = {quote(value)}" for name, value in filters.items()]
        response = self._index.search(
            query,
            {
                "filter": " AND ".join(conditions),
                "limit": k,
                "showRankingScore": True,
                # Criteria are sentences. The default strategy drops words from the
                # end and finds nothing when the first word is not in the index;
                # "frequency" drops the most common words first instead.
                "matchingStrategy": "frequency",
            },
        )
        passages = []
        for hit in response["hits"]:
            score = hit.pop("_rankingScore", None)
            hit.pop("id", None)
            passages.append(Passage(chunk=Chunk.model_validate(hit), score=score))
        return passages
