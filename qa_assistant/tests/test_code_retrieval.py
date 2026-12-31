import csv

from backend.api.assistant_api.evaluation.code_retrieval import LABELS_PATH, Case, evaluate
from backend.api.assistant_api.rag.chunking import chunk_source, chunk_tests
from backend.api.assistant_api.rag.index import MemoryIndex
from backend.api.assistant_api.rag.retriever import IndexRetriever

SUT = LABELS_PATH.parents[4]


def test_every_labelled_symbol_and_test_exists_in_the_checkout():
    known = set()
    for folder, chunker in (("services", chunk_source), ("tests", chunk_tests)):
        for path in (SUT / folder).rglob("*.py"):
            relative = path.relative_to(SUT).as_posix()
            chunks = chunker(path.read_text(), path=relative, content_hash="x")
            known |= {f"{chunk.source}::{chunk.symbol}" for chunk in chunks}
    with LABELS_PATH.open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file))

    labelled = {
        name
        for row in rows
        for column in ("source_symbols", "existing_tests")
        for name in row[column].split(";")
        if name
    }
    assert len(rows) == 31 and labelled <= known, labelled - known


def test_recall_and_rank_are_scored_per_group():
    index = MemoryIndex()
    index.upsert(chunk_source(
        "def health():\n    return 'ready'\n\ndef predict():\n    return 'fare'\n",
        path="services/app.py", content_hash="x",
    ))
    case = Case("AC-1-1", "health ready", {"source": ("services/app.py::health",), "tests": ()})

    result = evaluate(IndexRetriever(index), [case], ks=(1,))

    assert result["source"]["recall"] == {"@1": 1.0} and result["source"]["mrr"] == 1.0
    assert result["tests"]["criteria"] == 0 and result["tests"]["mrr"] is None
