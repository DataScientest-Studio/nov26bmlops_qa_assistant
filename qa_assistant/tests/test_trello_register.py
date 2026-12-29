import pytest

from backend.adapters.trello import register
from backend.adapters.trello.models import TrelloError

ENV = {"TRELLO_API_KEY": "k", "TRELLO_TOKEN": "t", "TRELLO_BOARD_ID": "b",
       "TRELLO_CALLBACK_URL": "https://host.example/trello/webhook"}


class Client:
    existing: list = []
    created: list = []
    fail = False

    def __init__(self, key, token, board):
        pass

    def webhooks(self, token):
        if self.fail:
            raise TrelloError("Trello answered 401")
        return self.existing

    def create_webhook(self, callback, description):
        self.created.append(callback)
        return {"id": "w1", "idModel": "b"}


@pytest.fixture
def env(monkeypatch):
    for name in ("GITHUB_TOKEN", "LLM_REVIEW_ENABLED", "TRELLO_ENABLED"):
        monkeypatch.delenv(name, raising=False)  # not needed to register
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    Client.existing, Client.created, Client.fail = [], [], False
    monkeypatch.setattr(register, "TrelloClient", Client)


def test_the_webhook_is_created_without_any_github_or_model_setting(env, capsys):
    assert register.main() == 0
    assert Client.created == [ENV["TRELLO_CALLBACK_URL"]]
    assert "created" in capsys.readouterr().out


def test_an_existing_webhook_is_not_created_twice(env, capsys):
    Client.existing = [{"id": "w0", "callbackURL": ENV["TRELLO_CALLBACK_URL"], "idModel": "b", "active": True}]

    assert register.main() == 0
    assert Client.created == [] and "already exists" in capsys.readouterr().out


def test_missing_settings_and_non_https_urls_are_refused(env, monkeypatch):
    monkeypatch.setenv("TRELLO_BOARD_ID", "")
    assert register.main() == 2
    monkeypatch.setenv("TRELLO_BOARD_ID", "b")
    monkeypatch.setenv("TRELLO_CALLBACK_URL", "http://host.example/x")
    assert register.main() == 2


def test_a_trello_failure_is_reported_without_a_traceback(env, capsys):
    Client.fail = True

    assert register.main() == 1
    assert "not registered" in capsys.readouterr().err
