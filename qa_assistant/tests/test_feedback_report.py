import json

from backend.api.assistant_api.evaluation import feedback


def vote(section, helpful, ticket="TX-1", criterion=None, target="citation"):
    return {
        "review_id": "r", "ticket_id": ticket, "target_type": target,
        "criterion_id": criterion, "section": section, "helpful": helpful,
    }


VOTES = [
    vote("5.1", True), vote("5.1", True), vote("5.1", False),
    vote("3", False, criterion="AC-1-1", target="evidence"),
    vote("3", False, criterion="AC-1-1", target="evidence"),
    vote("3", True),
    vote(None, False),
]


def test_votes_are_grouped_by_section_most_voted_first():
    rows = feedback.by_section(VOTES)

    assert [(r.section, r.helpful, r.not_helpful) for r in rows] == [
        ("3", 1, 2), ("5.1", 2, 1), ("(none)", 0, 1),
    ]
    assert rows[1].helpful_rate == 2 / 3


def test_sections_need_enough_votes_and_a_low_rate_to_need_attention():
    assert feedback.build_report(VOTES)["needs_attention"] == ["3"]
    assert feedback.build_report(VOTES, min_votes=4)["needs_attention"] == []


def test_voted_down_passages_are_listed_with_their_ticket_and_criterion():
    cases = feedback.build_report(VOTES)["unhelpful_cases"]

    assert cases[0] == {
        "ticket_id": "TX-1", "criterion_id": "AC-1-1", "section": "3",
        "target_type": "evidence", "not_helpful_votes": 2,
    }
    assert len(cases) == 3


def test_report_renders_and_handles_no_votes():
    text = feedback.render(feedback.build_report(VOTES))

    assert "7 votes" in text and "| 3 | 1 | 2 | 0.33 |" in text
    assert "Sections with at least 3 votes and a helpful rate below 0.5: 3" in text
    assert feedback.render(feedback.build_report([])) == "No votes recorded yet."


def test_main_reads_votes_from_the_workflow_database(tmp_path, monkeypatch, capsys):
    from backend.api.assistant_api.core.config import Settings
    from workflow_fixtures import make_settings

    monkeypatch.setattr(Settings, "from_env", lambda: make_settings(tmp_path))

    assert feedback.main(["--json"]) == 0
    assert json.loads(capsys.readouterr().out)["votes"] == 0
