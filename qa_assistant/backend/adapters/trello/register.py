"""Register the board webhook once the receiver is reachable.

    python -m backend.adapters.trello.register

Trello checks the callback URL with a HEAD request while creating the webhook, so the API
must already be running behind that URL. Running it twice does not create a second webhook.
Only the Trello settings are needed here; the model and GitHub settings are not checked.
"""

import os
import sys

# Importing the settings module loads the local .env file.
import backend.api.assistant_api.core.config  # noqa: F401
from backend.adapters.trello.client import TrelloClient
from backend.adapters.trello.models import TrelloError


def main() -> int:
    key = os.getenv("TRELLO_API_KEY", "").strip()
    token = os.getenv("TRELLO_TOKEN", "").strip()
    board = os.getenv("TRELLO_BOARD_ID", "").strip()
    callback = os.getenv("TRELLO_CALLBACK_URL", "").strip()
    if not (key and token and board and callback):
        print("TRELLO_API_KEY, TRELLO_TOKEN, TRELLO_BOARD_ID and TRELLO_CALLBACK_URL are required.",
              file=sys.stderr)
        return 2
    if not callback.startswith("https://"):
        print("TRELLO_CALLBACK_URL must be an https URL.", file=sys.stderr)
        return 2
    client = TrelloClient(key, token, board)
    try:
        for hook in client.webhooks(token):
            if hook.get("callbackURL") == callback and hook.get("idModel") == board:
                print(f"Webhook {hook['id']} already exists (active={hook.get('active')}).")
                return 0
        created = client.create_webhook(callback, "QA assistant trigger")
    except TrelloError as exc:
        print(f"Webhook not registered: {exc}", file=sys.stderr)
        return 1
    print(f"Webhook {created['id']} created for board {created['idModel']}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
