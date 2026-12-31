import csv

import pytest

from backend.api.assistant_api.core.config import ASSISTANT_ROOT, Settings
from backend.api.assistant_api.core.schemas import Assessment, Finding
from backend.api.assistant_api.core.sources import SourceNotAllowed
from backend.api.assistant_api.domain.models import (
    AcceptanceCriterion,
    RetrievedPassage,
    Ticket,
)
from backend.api.assistant_api.evaluation.review_quality import (
    LABELS_PATH,
    Context,
    Label,
    Outcome,
    describe_error,
    evaluate,
    load_labels,
    render,
    review_once,
    score,
    whole_spec_context,
)
from backend.api.assistant_api.workflow.factory import build_reader

TICKETS = ASSISTANT_ROOT / "docs" / "data" / "tabular_data" / "tickets.csv"


def catalogue_criteria():
    with TICKETS.open(encoding="utf-8", newline="") as file:
        for row in csv.DictReader(file):
            ids = [part.split(":")[0].strip() for part in row["acceptance_criteria"].split("|")]
            yield row["ticket_id"], row["spec_sections"].strip(), ids


def test_every_catalogue_criterion_has_exactly_one_label():
    labels = load_labels()
    expected = {cid: tid for tid, _, ids in catalogue_criteria() for cid in ids}

    assert {cid: item.ticket_id for cid, item in labels.items()} == expected
    assert all(item.basis for item in labels.values())


def test_only_criteria_of_tickets_without_references_are_ambiguous():
    labels = load_labels()
    unreferenced = {cid for _, refs, ids in catalogue_criteria() if not refs for cid in ids}

    assert {cid for cid, item in labels.items() if item.label == "ambiguous"} == unreferenced


def test_labels_are_outside_every_source_the_assistant_can_read():
    settings = Settings(catalogue_path=ASSISTANT_ROOT / "docs" / "data")
    reader = build_reader(settings)

    with pytest.raises(SourceNotAllowed):
        reader.read_text(LABELS_PATH)


def make_ticket(ticket_id="TX-1", criteria=("AC-1-1", "AC-1-2"), sections=("1.1",)):
    return Ticket(
        id=ticket_id, title="T", story="S", module="m", priority="low", status="open",
        acceptance_criteria=[AcceptanceCriterion(id=cid, text="text") for cid in criteria],
        spec_sections=list(sections),
    )


def passage(section="1.1"):
    return RetrievedPassage(
        kind="spec", source="spec", version="1", content_hash="h", section=section, excerpt="x"
    )


class Scripted:
    def __init__(self, *answers):
        self.answers = list(answers)

    def assess(self, ticket, spec, *, bypass_cache=False):
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def finding(criterion_id, category="ambiguity", indices=(0,)):
    return Finding(
        category=category, criterion_id=criterion_id, explanation="e", question="q?",
        spec_indices=list(indices),
    )


def test_a_valid_call_keeps_the_findings_and_their_evidence_sections():
    context = Context(make_ticket(), [passage("1.1")])
    assessor = Scripted(Assessment(summary="s", findings=[finding("AC-1-1")]))

    outcome = review_once(assessor, context, "retrieved", 1)

    assert outcome.valid and outcome.error is None
    assert outcome.findings == [{
        "category": "ambiguity", "criterion_id": "AC-1-1", "question": "q?",
        "spec_indices": [0], "evidence_sections": ["1.1"],
    }]


def test_invalid_citations_and_failed_calls_are_recorded_not_raised():
    context = Context(make_ticket(), [passage()])
    assessor = Scripted(
        Assessment(summary="s", findings=[finding("AC-1-1", indices=(5,))]),
        RuntimeError("boom"),
    )

    invalid = review_once(assessor, context, "retrieved", 1)
    failed = review_once(assessor, context, "retrieved", 2)

    assert not invalid.valid and "invalid specification references" in invalid.error
    assert not failed.valid and failed.error == "call failed: RuntimeError"


def labels_for(*rows):
    return {cid: Label(tid, cid, label, "basis") for tid, cid, label in rows}


def outcome(ticket_id, condition, findings, valid=True, error=None, run=1):
    return Outcome(ticket_id, condition, run, 2.0, 10, 20, error, valid, findings)


def item(criterion_id, category="ambiguity", sections=()):
    return {
        "category": category, "criterion_id": criterion_id, "question": "q?",
        "spec_indices": [], "evidence_sections": list(sections),
    }


def test_scores_count_flags_on_ambiguous_and_clear_criteria_per_condition():
    labels = labels_for(
        ("TX-1", "AC-1-1", "clear"), ("TX-1", "AC-1-2", "clear"),
        ("TX-2", "AC-2-1", "ambiguous"),
    )
    outcomes = [
        outcome("TX-1", "retrieved", [item("AC-1-1", sections=["1.1"]), item(None, "contradiction")]),
        outcome("TX-2", "retrieved", [item("AC-2-1")]),
        outcome("TX-1", "whole_spec", []),
        outcome("TX-2", "whole_spec", [], valid=False, error="bad"),
    ]

    scores = score(outcomes, labels, {"TX-1": ["1.1"], "TX-2": []})

    retrieved = scores["retrieved"]
    assert retrieved["ambiguous_hit_total"] == "1/1"
    assert retrieved["clear_flag_total"] == "1/2" and retrieved["clear_flag_rate"] == 0.5
    assert retrieved["ticket_wide_findings"] == 1 and retrieved["contradiction_findings"] == 1
    assert retrieved["findings_citing_own_sections"] == 0.5
    whole = scores["whole_spec"]
    assert whole["valid_rate"] == 0.5 and whole["failures"] == ["bad"]
    assert whole["ambiguous_hit_total"] == "0/0" and whole["ambiguous_recall"] is None
    assert whole["findings_citing_own_sections"] is None


def test_evaluate_runs_every_ticket_condition_and_run_and_reports_progress():
    contexts = {
        "TX-1": {
            "retrieved": Context(make_ticket(), [passage()]),
            "whole_spec": Context(make_ticket(), [passage()]),
        }
    }
    answers = [Assessment(summary="s", findings=[]) for _ in range(4)]
    seen = []

    outcomes = evaluate(Scripted(*answers), contexts, runs=2, on_outcome=seen.append)

    assert [(o.run, o.condition) for o in outcomes] == [
        (1, "retrieved"), (1, "whole_spec"), (2, "retrieved"), (2, "whole_spec"),
    ]
    assert seen == outcomes


def test_evaluate_can_be_limited_to_one_condition():
    contexts = {
        "TX-1": {
            "retrieved": Context(make_ticket(), [passage()]),
            "whole_spec": Context(make_ticket(), [passage()]),
        }
    }

    outcomes = evaluate(
        Scripted(Assessment(summary="s", findings=[])), contexts, runs=1, conditions=["whole_spec"]
    )

    assert [o.condition for o in outcomes] == ["whole_spec"]


def test_error_description_keeps_type_status_and_provider_code_only():
    class ProviderError(Exception):
        status_code = 429
        body = {"error": {"code": "rate_limit_exceeded", "message": "secret-looking text"}}

    text = describe_error(ProviderError("Bearer abc"))

    assert text == "ProviderError HTTP 429 rate_limit_exceeded"
    assert describe_error(RuntimeError("x")) == "RuntimeError"


def test_render_shows_both_conditions():
    labels = labels_for(("TX-1", "AC-1-1", "clear"))
    outcomes = [outcome("TX-1", "retrieved", []), outcome("TX-1", "whole_spec", [])]

    text = render(score(outcomes, labels, {"TX-1": []}), 1, "model-x")

    assert "model-x" in text and "retrieved" in text and "whole_spec" in text


def test_whole_spec_context_gives_one_full_passage_per_section():
    text = "# Spec\n\n## 1. One\n\nAlpha text.\n\n## 2. Two\n\nBeta text.\n"

    context = whole_spec_context(make_ticket(), text, "h" * 64)

    assert [p.section for p in context.passages] == ["1", "2"]
    assert "Alpha text." in context.passages[0].excerpt
    assert not any(p.truncated for p in context.passages)
