import pytest

from backend.adapters.github.pulls import GitHubError, MemoryPullRequests
from backend.adapters.trello.models import TrelloError
from backend.adapters.trello.publish import gh_token, latest_publication, publish_card
from backend.api.assistant_api.workflow.trello_publication import Publication, parse, render

from test_trello_automation import Setup
from trello_fixtures import pull

PUBLICATION = Publication(
    pull_url="https://github.com/acme/taxi/pull/7", branch="qa-assistant/tx-107-tests",
    path="tests/test_tx_107_scenarios.py", title="test: add scenario tests for TX-107",
    body="Tests for TX-107.\n\n## Cases\n- S1 verifies AC-107-1",
    content="# aigen\nimport pytest\n\n\ndef test_a():\n    text = '''```'''\n    assert text\n")


def test_a_publication_survives_the_round_trip_through_a_comment():
    assert parse(render("Tests were written.", PUBLICATION)) == PUBLICATION


@pytest.mark.parametrize("comment", [
    "Just a comment", "No unpublished\n\nQA Assistant publication\nBranch: b",
    render("x", PUBLICATION)[:-40],  # cut short by the comment limit
])
def test_a_comment_without_a_complete_publication_is_not_one(comment):
    assert parse(comment) is None


def test_the_assistant_without_write_access_leaves_a_publishable_comment(tmp_path):
    setup = Setup(tmp_path, can_write=False)
    setup.move()

    assert setup.approve() == "tests_ready_without_pull_request"

    comment = setup.board.comments[-1][1]
    found = parse(comment)
    assert found.branch == "qa-assistant/tx-107-tests" and found.path == "tests/test_tx_107_scenarios.py"
    assert found.pull_url == pull().url and found.content.startswith("# aigen")
    assert "gh auth login" in comment and "uv sync --frozen" in comment
    assert "trello.publish TX-107 --dry-run" in comment
    assert "branch `qa-assistant/tx-107-tests`" in comment and "into `feature/ingest`" in comment
    assert "never merges" in comment


def test_a_refused_push_also_leaves_a_publishable_comment(tmp_path):
    setup = Setup(tmp_path)
    setup.move()

    def refuse(*args, **kwargs):
        raise GitHubError("GitHub answered 403")

    setup.pulls.publish = refuse
    setup.approve()

    assert any(parse(text) for _, text in setup.board.comments)


class FakeTrello:
    def __init__(self, comments, found="c1"):
        self._comments, self._found, self.posted = comments, found, []

    def find_card(self, reference):
        if self._found is None:
            raise TrelloError("0 cards match")
        return self._found

    def comments(self, card_id):
        return self._comments

    def add_comment(self, card_id, text):
        self.posted.append(text)


def github(can_write=True):
    pulls = MemoryPullRequests(can_write=can_write)
    pulls.add(pull())
    return pulls


def test_the_command_opens_the_pull_request_and_reports_it_on_the_card():
    trello, pulls, lines = FakeTrello([render("new", PUBLICATION), "older"]), github(), []

    assert publish_card("TX-107", trello=trello, github=lambda: pulls, dry_run=False, out=lines.append) == 0

    sent = pulls.published[0]
    assert sent["branch"] == PUBLICATION.branch and sent["base"] == "feature/ingest"
    assert sent["files"] == {PUBLICATION.path: PUBLICATION.content} and sent["body"] == PUBLICATION.body
    assert sent["url"] in trello.posted[0] and sent["url"] in lines[-1]


def test_a_dry_run_pushes_nothing():
    trello, pulls, lines = FakeTrello([render("new", PUBLICATION)]), github(), []

    assert publish_card("TX-107", trello=trello, github=lambda: pulls, dry_run=True, out=lines.append) == 0

    assert pulls.published == [] and trello.posted == [] and "Dry run" in lines[-1]


def test_the_newest_publication_wins_and_other_comments_are_skipped():
    newer = Publication(**{**PUBLICATION.__dict__, "branch": "qa-assistant/newer"})

    assert latest_publication(["thanks", render("b", newer), render("a", PUBLICATION)]) == newer


def test_nothing_is_published_when_the_card_has_no_publication():
    lines = []

    code = publish_card("TX-107", trello=FakeTrello(["hello"]), github=github, dry_run=False, out=lines.append)

    assert code == 1 and "No unpublished tests" in lines[0]


def test_an_unknown_card_is_reported_not_guessed():
    with pytest.raises(TrelloError):
        publish_card("TX-1", trello=FakeTrello([], found=None), github=github, dry_run=False)


def test_the_github_login_comes_from_the_cli_and_failures_are_explained(monkeypatch):
    class Result:
        returncode, stdout = 0, "token-value\n"

    monkeypatch.setattr("subprocess.run", lambda *a, **k: Result())
    assert gh_token() == "token-value"

    Result.returncode, Result.stdout = 1, ""
    with pytest.raises(GitHubError, match="gh auth login"):
        gh_token()

    def missing(*a, **k):
        raise FileNotFoundError

    monkeypatch.setattr("subprocess.run", missing)
    with pytest.raises(GitHubError, match="install gh"):
        gh_token()
