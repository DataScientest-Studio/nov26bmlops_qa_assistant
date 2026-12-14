"""Ticket source backed by the provided catalogue files (simulated tracker)."""

import csv
import io
import re
from pathlib import Path

from backend.api.assistant_api.core.sources import SourceError, SourceMissing, SourceReader
from backend.api.assistant_api.domain.models import Criterion, Ticket

CRITERION = re.compile(r"^(AC-\d+-\d+):\s*(.+)$")
STORY_HEADING = re.compile(
    r"^## (TX-\d+):[^\[]*(?:\[(?P<sections>[^\]]*)\])?\s*$", re.M
)
SECTION_REFERENCE = re.compile(r"§\s*(\d+(?:\.\d+)*)")


class CatalogueError(Exception):
    pass


class CatalogueTicketSource:
    def __init__(self, catalogue_path: Path, reader: SourceReader):
        self._tickets_file = catalogue_path / "tabular_data" / "tickets.csv"
        self._stories_file = catalogue_path / "source_documents" / "user_stories.md"
        self._reader = reader

    def all(self) -> list[Ticket]:
        try:
            rows = csv.DictReader(
                io.StringIO(self._reader.read_text(self._tickets_file))
            )
            sections = self._spec_sections()
            return [self._ticket(row, sections) for row in rows]
        except SourceError as exc:
            raise CatalogueError(str(exc)) from exc
        except KeyError as exc:
            raise CatalogueError(
                f"Missing column in the ticket catalogue: {exc}"
            ) from exc

    def get(self, ticket_id: str) -> Ticket | None:
        return next((item for item in self.all() if item.id == ticket_id), None)

    def _spec_sections(self) -> dict[str, list[str]]:
        try:
            text = self._reader.read_text(self._stories_file)
        except SourceMissing:
            # The sections only enrich the display; tickets.csv is the source of truth.
            return {}
        return {
            match[1]: SECTION_REFERENCE.findall(match["sections"] or "")
            for match in STORY_HEADING.finditer(text)
        }

    @staticmethod
    def _ticket(row: dict[str, str], sections: dict[str, list[str]]) -> Ticket:
        criteria = []
        for part in row["acceptance_criteria"].split("|"):
            match = CRITERION.match(part.strip())
            if match is None:
                raise CatalogueError(f"Unreadable criterion in {row['ticket_id']}")
            criteria.append(Criterion(id=match[1], text=match[2].strip()))
        return Ticket(
            id=row["ticket_id"],
            title=row["title"],
            story=row["story"],
            module=row["module"],
            priority=row["priority"],
            status=row["status"],
            criteria=criteria,
            spec_sections=sections.get(row["ticket_id"], []),
        )
