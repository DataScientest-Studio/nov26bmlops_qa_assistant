"""Read the acceptance criteria of a card and match approved manual cases to them."""

import re
from collections.abc import Mapping, Sequence
from typing import Any

CRITERION_PATTERN = re.compile(r"^(AC-\d+-\d+):\s*(.+?)\s*$")
_BULLET = re.compile(r"^\s*(?:[-*+]\s*)?(?:\[[ xX]\]\s*)?")


def normalized_text(value: str) -> str:
    return " ".join(value.split()).casefold()


def criterion_parts(line: str) -> list[str]:
    return [part.strip() for part in _BULLET.sub("", line).split("|")]


def parse_criteria(description: str) -> dict[str, str]:
    criteria: dict[str, str] = {}
    for line in description.splitlines():
        for part in criterion_parts(line):
            match = CRITERION_PATTERN.fullmatch(part)
            if match is None:
                continue
            criterion_id, text = match.groups()
            text = " ".join(text.split())
            if criterion_id in criteria and criteria[criterion_id] != text:
                raise ValueError(f"Trello card contains conflicting text for {criterion_id}.")
            criteria[criterion_id] = text
    return criteria


def cases_by_criterion(
    criteria: Mapping[str, str], approved: Sequence[Mapping[str, Any]]
) -> dict[str, list[Mapping[str, Any]]]:
    """Approved cases per criterion.

    A case covers a criterion only while the criterion still has the text the case was
    approved for, so an edited criterion needs a new approval.
    """
    found: dict[str, list[Mapping[str, Any]]] = {}
    for criterion_id, text in criteria.items():
        wanted = normalized_text(text)
        matches = [
            item for item in approved
            if wanted in {normalized_text(covered) for covered in item["covers"]}
        ]
        if matches:
            found[criterion_id] = matches
    return found


def ticket_id_of(title: str) -> str:
    """The ticket id in a card title; manual cases are stored under it."""
    match = re.search(r"\b([A-Z][A-Z0-9]+-\d+)\b", title.upper())
    return match.group(1) if match else title.strip()[:200] or "unknown"
