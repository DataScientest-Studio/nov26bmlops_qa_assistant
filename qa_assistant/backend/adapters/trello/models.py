"""Trello data used by the workflow, and the translation of webhook actions into events."""

import base64
import hashlib
import hmac
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol


FORMAT_ERROR_LABEL = "Format_Error"


class TrelloError(Exception):
    pass


class TrelloMissingLabelError(TrelloError):
    def __init__(self, label: str) -> None:
        self.label = label
        super().__init__(f"The board has no label named {label!r}")


@dataclass(frozen=True)
class Attachment:
    name: str
    url: str


@dataclass(frozen=True)
class Card:
    id: str
    name: str
    desc: str
    list_name: str
    labels: tuple[str, ...]
    attachments: tuple[Attachment, ...]
    short_link: str = ""
    url: str = ""


@dataclass(frozen=True)
class BoardEvent:
    """A card move or a label added to a card, as reported by one Trello action."""

    action_id: str
    kind: str  # "card_moved" or "label_added"
    card_id: str
    member: str
    list_before: str | None = None
    list_after: str | None = None
    label: str | None = None


class Board(Protocol):
    """What the workflow needs from the board; a live and a simulated adapter implement it."""

    def card(self, card_id: str) -> Card: ...

    def update_labels(
        self, card_id: str, *, add: tuple[str, ...] = (), remove: tuple[str, ...] = ()
    ) -> None: ...

    def set_description(self, card_id: str, text: str) -> None: ...

    def add_comment(self, card_id: str, text: str) -> None: ...

    def move_card(self, card_id: str, list_name: str) -> None: ...


def signature(body: bytes, callback_url: str, secret: str) -> str:
    """Trello signs the raw request body followed by the callback URL (base64 HMAC-SHA1)."""
    digest = hmac.new(secret.encode(), body + callback_url.encode(), hashlib.sha1).digest()
    return base64.b64encode(digest).decode()


def verify_signature(body: bytes, header: str | None, callback_url: str, secret: str) -> bool:
    if not header:
        return False
    return hmac.compare_digest(signature(body, callback_url, secret), header.strip())


def parse_event(payload: Mapping[str, Any]) -> BoardEvent | None:
    """Return the event for a card move or an added label; anything else is not relevant."""
    action = payload.get("action") if isinstance(payload, Mapping) else None
    if not isinstance(action, Mapping):
        return None
    data = action.get("data")
    data = data if isinstance(data, Mapping) else {}
    card = data.get("card")
    action_id = action.get("id")
    if not isinstance(card, Mapping) or not card.get("id") or not action_id:
        return None
    member = action.get("memberCreator")
    username = member.get("username", "") if isinstance(member, Mapping) else ""
    kind = action.get("type")
    if kind == "updateCard":
        before, after = data.get("listBefore"), data.get("listAfter")
        if isinstance(before, Mapping) and isinstance(after, Mapping):
            return BoardEvent(
                action_id=str(action_id),
                kind="card_moved",
                card_id=str(card["id"]),
                member=str(username),
                list_before=str(before.get("name", "")),
                list_after=str(after.get("name", "")),
            )
    if kind == "addLabelToCard":
        label = data.get("label")
        if isinstance(label, Mapping) and label.get("name"):
            return BoardEvent(
                action_id=str(action_id),
                kind="label_added",
                card_id=str(card["id"]),
                member=str(username),
                label=str(label["name"]),
            )
    return None
