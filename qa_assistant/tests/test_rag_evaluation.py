from backend.api.assistant_api.evaluation.retrieval import (
    Case,
    covers,
    evaluate,
    recall_at,
    reciprocal_rank,
)
import json

import pytest

from backend.api.assistant_api.evaluation import hybrid, retrieval
from backend.api.assistant_api.core.config import Settings
from backend.api.assistant_api.rag.chunking import chunk_specification
from backend.api.assistant_api.rag.index import MemoryIndex
from backend.api.assistant_api.rag.retriever import IndexRetriever
from backend.api.assistant_api.store.documents import content_hash
from backend.api.assistant_api.workflow.service import SPEC_SOURCE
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


def test_hybrid_evaluation_uses_same_cases_and_rejects_stale_index(tmp_path, monkeypatch, capsys):
    settings = make_settings(tmp_path).model_copy(update={
        "meili_url": "http://meili:7700", "tei_url": "http://tei:80",
    })
    index = MemoryIndex()
    chunks = chunk_specification(
        SPEC, source=SPEC_SOURCE, revision=1, content_hash=content_hash(SPEC)
    )
    index.upsert(chunks)

    class Embeddings:
        def __init__(self, url, dimensions):
            pass

        def info(self):
            return {"model_id": "test-model"}

        def signature(self):
            return "test-model"

        def embed(self, texts):
            return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(Settings, "from_env", lambda: settings)
    monkeypatch.setattr(hybrid, "create_meili_client", lambda: None)
    monkeypatch.setattr(hybrid, "MeilisearchIndex", lambda client, uid: index)
    monkeypatch.setattr(hybrid, "TEIEmbeddings", Embeddings)
    assert hybrid.main(["--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    lexical = result["results"]["lexical"]["report"]
    dense = result["results"]["hybrid_rrf"]["report"]
    assert result["embedding_model"] == "test-model"
    assert lexical["cases"] == dense["cases"] == 2
    assert [case["case"] for case in lexical["abstention"]] == [
        case["case"] for case in dense["abstention"]
    ]

    index.upsert([chunks[0].model_copy(update={"text": "stale"})])
    with pytest.raises(RuntimeError, match="does not match"):
        hybrid.main(["--json"])


def _report(recall, mrr):
    return retrieval.Report(mode="simulated", ks=(1, 5), cases=2, recall=recall, mrr=mrr)


def test_thresholds_report_every_result_below_its_minimum():
    report = _report({1: 0.8, 5: 0.9}, 0.85)

    assert retrieval.check_thresholds(report, {1: 0.8, 5: 0.9}, 0.85) == []
    assert retrieval.check_thresholds(report, {5: 0.95}, 0.9) == [
        "recall@5 0.900 is below 0.95",
        "MRR 0.850 is below 0.9",
    ]
    assert retrieval.check_thresholds(report, {3: 0.5}, None) == [
        "recall@3 was not measured; add --k 3"
    ]
    assert retrieval.parse_recall_thresholds(["3=0.9", "5=0.95"]) == {3: 0.9, 5: 0.95}


def test_main_exits_with_status_3_when_a_threshold_is_missed(tmp_path, monkeypatch, capsys):
    settings = make_settings(tmp_path)
    monkeypatch.setattr(Settings, "from_env", lambda: settings)
    cases = [Case("T/A", "A basket holds items", ("1.1",)), Case("T/B", "zebra", ("1.1",))]
    monkeypatch.setattr(retrieval, "build_cases", lambda tickets: cases)

    assert retrieval.main(["--k", "1", "--min-recall", "1=0.4"]) == 0
    assert retrieval.main(["--k", "1", "--min-recall", "1=1.0", "--min-mrr", "1.0"]) == 3
    err = capsys.readouterr().err
    assert "FAILED: recall@1 0.500 is below 1.0" in err
    assert "FAILED: MRR 0.500 is below 1.0" in err


def test_score_separation_says_whether_a_threshold_could_tell_the_queries_apart():
    clear = retrieval.Report(
        mode="simulated", ks=(1,), in_scope_scores=[3.0, 4.0], out_of_scope_scores=[1.0, 2.0]
    )
    overlap = retrieval.Report(
        mode="simulated", ks=(1,), in_scope_scores=[1.5, 4.0], out_of_scope_scores=[2.0]
    )

    assert clear.score_separation()["separable"] is True
    assert overlap.score_separation() == {
        "lowest_in_scope_top_score": 1.5,
        "highest_out_of_scope_top_score": 2.0,
        "separable": False,
        "in_scope_below_highest_out_of_scope": 1,
    }
    assert retrieval.Report(mode="simulated", ks=(1,)).score_separation() is None


def test_evaluation_records_top_scores_of_answerable_and_out_of_scope_queries():
    index = MemoryIndex()
    index.upsert(chunk_specification(SPEC, source="spec", revision=1, content_hash="h"))
    cases = [Case("T/A", "A basket holds items", ("1.1",))]

    report = evaluate(IndexRetriever(index), cases, spec_chars=len(SPEC), mode="simulated")

    assert len(report.in_scope_scores) == 1 and report.in_scope_scores[0] > 0
    assert len(report.out_of_scope_scores) == len(retrieval.OUT_OF_SCOPE_QUERIES)
    assert "Top retrieval score" in retrieval.render(report)
