from backend.api.assistant_api.evaluation.retrieval import (
    Case,
    covers,
    evaluate,
    recall_at,
    reciprocal_rank,
)
from backend.api.assistant_api.evaluation import retrieval
from backend.api.assistant_api.core.config import Settings
from backend.api.assistant_api.rag.chunking import chunk_specification
from backend.api.assistant_api.rag.index import MemoryIndex
from backend.api.assistant_api.rag.retriever import IndexRetriever
from workflow_fixtures import SPEC, make_settings


def test_a_parent_section_is_covered_by_its_subsections():
    assert covers("5.1", "5") and covers("5", "5")
    assert not covers("51", "5") and not covers(None, "5")


def test_recall_and_rank_follow_the_order_of_the_results():
    found = ["2", "5.1", "3"]
    assert recall_at(found, ("5.1", "3"), 1) == 0
    assert recall_at(found, ("5.1", "3"), 2) == 0.5
    assert recall_at(found, ("5.1", "3"), 3) == 1
    assert reciprocal_rank(found, ("5.1",)) == 0.5
    assert reciprocal_rank(found, ("9",)) == 0


def test_abstention_cases_are_reported_apart_from_the_scores():
    index = MemoryIndex()
    index.upsert(chunk_specification(SPEC, source="spec", revision=1, content_hash="h"))
    cases = [
        Case("T/A", "A basket holds items", ("1.1",)),
        Case("X/A", "zebra", ()),
    ]
    report = evaluate(IndexRetriever(index), cases, spec_chars=len(SPEC), mode="simulated")
    assert report.cases == 1
    assert report.recall[1] == 1 and report.mrr == 1
    assert [item["case"] for item in report.abstention] == ["X/A"]


def test_evaluation_fails_if_there_are_no_scored_cases(tmp_path, monkeypatch, capsys):
    settings = make_settings(tmp_path)
    monkeypatch.setattr(Settings, "from_env", lambda: settings)
    monkeypatch.setattr(retrieval, "build_cases", lambda tickets: [Case("X/A", "zebra", ())])

    assert retrieval.main([]) == 1
    assert "No criteria with expected sections" in capsys.readouterr().err
