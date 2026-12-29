"""Live Trello adapter (REST API v1) and an in-memory board for simulated runs."""

from collections.abc import Sequence
from typing import Any

import requests

from backend.adapters.trello.models import Attachment, Card, TrelloError, TrelloMissingLabelError

API = "https://api.trello.com/1"


class TrelloClient:
    """Reads and writes one board. Credentials go in the Authorization header, never in URLs."""

    def __init__(
        self,
        api_key: str,
        token: str,
        board_id: str,
        *,
        session: requests.Session | None = None,
        base_url: str = API,
        timeout: float = 20.0,
    ) -> None:
        self._board_id = board_id
        self._session = session or requests.Session()
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._headers = {
            "Authorization": f'OAuth oauth_consumer_key="{api_key}", oauth_token="{token}"',
            "Accept": "application/json",
        }
        self._labels: dict[str, str] | None = None
        self._lists: dict[str, str] = {}

    def _call(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            response = self._session.request(
                method,
                f"{self._base_url}{path}",
                headers=self._headers,
                timeout=self._timeout,
                **kwargs,
            )
        except requests.RequestException as exc:
            raise TrelloError(f"Trello request failed: {type(exc).__name__}") from exc
        if response.status_code >= 400:
            raise TrelloError(f"Trello answered {response.status_code} for {method} {path}")
        if not response.content:
            return None
        return response.json()

    def _label_ids(self, refresh: bool = False) -> dict[str, str]:
        if self._labels is None or refresh:
            rows = self._call(
                "GET", f"/boards/{self._board_id}/labels", params={"fields": "name", "limit": 1000}
            )
            self._labels = {row["name"]: row["id"] for row in rows if row.get("name")}
        return self._labels

    def _label_id(self, name: str) -> str:
        ids = self._label_ids()
        if name not in ids:
            ids = self._label_ids(refresh=True)
        if name not in ids:
            raise TrelloMissingLabelError(name)
        return ids[name]

    def _list_name(self, list_id: str) -> str:
        if list_id not in self._lists:
            rows = self._call(
                "GET", f"/boards/{self._board_id}/lists", params={"filter": "all", "fields": "name"}
            )
            self._lists = {row["id"]: row["name"] for row in rows}
        return self._lists.get(list_id, "")

    def card(self, card_id: str) -> Card:
        row = self._call(
            "GET",
            f"/cards/{card_id}",
            params={
                "fields": "name,desc,idList,labels,shortLink,shortUrl",
                "attachments": "true",
                "attachment_fields": "name,url",
            },
        )
        return Card(
            id=row["id"],
            name=row["name"],
            desc=row.get("desc") or "",
            list_name=self._list_name(row["idList"]),
            labels=tuple(item["name"] for item in row.get("labels", []) if item.get("name")),
            attachments=tuple(
                Attachment(name=item.get("name") or "", url=item.get("url") or "")
                for item in row.get("attachments", [])
            ),
            short_link=row.get("shortLink") or "",
            url=row.get("shortUrl") or "",
        )

    def _list_id(self, name: str) -> str:
        rows = self._call(
            "GET", f"/boards/{self._board_id}/lists", params={"filter": "open", "fields": "name"}
        )
        matches = [row["id"] for row in rows if row.get("name") == name]
        if len(matches) != 1:
            raise TrelloError(f"The board has {len(matches)} open lists named {name!r}")
        return matches[0]

    def move_card(self, card_id: str, list_name: str) -> None:
        self._call("PUT", f"/cards/{card_id}", json={"idList": self._list_id(list_name)})

    def cards_in_list(self, list_name: str) -> list[Card]:
        rows = self._call(
            "GET", f"/lists/{self._list_id(list_name)}/cards",
            params={"filter": "open", "fields": "name,desc,shortLink,shortUrl"},
        )
        return [
            Card(id=row["id"], name=row["name"], desc=row.get("desc") or "",
                 list_name=list_name, labels=(), attachments=(),
                 short_link=row.get("shortLink") or "", url=row.get("shortUrl") or "")
            for row in rows
        ]

    def update_labels(
        self, card_id: str, *, add: Sequence[str] = (), remove: Sequence[str] = ()
    ) -> None:
        current = set(self.card(card_id).labels)
        remove_ids = [self._label_id(name) for name in remove if name in current]
        add_ids = [self._label_id(name) for name in add if name not in current]
        for label_id in remove_ids:
            self._call("DELETE", f"/cards/{card_id}/idLabels/{label_id}")
        for label_id in add_ids:
            self._call("POST", f"/cards/{card_id}/idLabels", json={"value": label_id})

    def add_label_if_absent(self, card_id: str, label: str) -> bool:
        if label in self.card(card_id).labels:
            return False
        self._call("POST", f"/cards/{card_id}/idLabels", json={"value": self._label_id(label)})
        return True

    def set_description(self, card_id: str, text: str) -> None:
        self._call("PUT", f"/cards/{card_id}", json={"desc": text})

    def add_comment(self, card_id: str, text: str) -> None:
        self._call("POST", f"/cards/{card_id}/actions/comments", json={"text": text})

    def find_card(self, reference: str) -> str:
        """The id of the card whose id, short link or name (start) is `reference`."""
        rows = self._call(
            "GET", f"/boards/{self._board_id}/cards", params={"fields": "name,shortLink"})
        wanted = reference.strip().lower()
        hits = [row["id"] for row in rows if wanted in (row["id"], row.get("shortLink", "").lower())
                or row["name"].lower().startswith(wanted)]
        if len(hits) != 1:
            raise TrelloError(f"{len(hits)} cards match {reference!r}; use the card id or short link")
        return hits[0]

    def comments(self, card_id: str) -> list[str]:
        """Comment texts, newest first."""
        rows = self._call(
            "GET", f"/cards/{card_id}/actions", params={"filter": "commentCard", "limit": 50})
        return [row["data"]["text"] for row in rows or [] if row.get("data", {}).get("text")]

    def webhooks(self, token: str) -> list[dict[str, Any]]:
        return self._call("GET", f"/tokens/{token}/webhooks") or []

    def create_webhook(self, callback_url: str, description: str) -> dict[str, Any]:
        return self._call(
            "POST",
            "/webhooks",
            json={
                "callbackURL": callback_url,
                "idModel": self._board_id,
                "description": description,
            },
        )


class MemoryBoard:
    """Simulated board: same behaviour as the live adapter, nothing leaves the process."""

    def __init__(self, labels: Sequence[str] = ()) -> None:
        self._cards: dict[str, Card] = {}
        self._known_labels = set(labels)
        self.comments: list[tuple[str, str]] = []
        self.label_history: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = []

    def add_card(self, card: Card) -> None:
        self._cards[card.id] = card
        self._known_labels.update(card.labels)

    def card(self, card_id: str) -> Card:
        if card_id not in self._cards:
            raise TrelloError(f"Unknown card {card_id}")
        return self._cards[card_id]

    def update_labels(
        self, card_id: str, *, add: Sequence[str] = (), remove: Sequence[str] = ()
    ) -> None:
        card = self.card(card_id)
        for name in (*add, *remove):
            if self._known_labels and name not in self._known_labels:
                raise TrelloMissingLabelError(name)
        labels = [name for name in card.labels if name not in remove]
        labels += [name for name in add if name not in labels]
        self.label_history.append((card_id, tuple(add), tuple(remove)))
        self._cards[card_id] = Card(**{**card.__dict__, "labels": tuple(labels)})

    def add_label_if_absent(self, card_id: str, label: str) -> bool:
        if label in self.card(card_id).labels:
            return False
        self.update_labels(card_id, add=(label,))
        return True

    def set_description(self, card_id: str, text: str) -> None:
        card = self.card(card_id)
        self._cards[card_id] = Card(**{**card.__dict__, "desc": text})

    def move_card(self, card_id: str, list_name: str) -> None:
        card = self.card(card_id)
        self._cards[card_id] = Card(**{**card.__dict__, "list_name": list_name})

    def cards_in_list(self, list_name: str) -> list[Card]:
        return [card for card in self._cards.values() if card.list_name == list_name]

    def add_comment(self, card_id: str, text: str) -> None:
        self.card(card_id)
        self.comments.append((card_id, text))
