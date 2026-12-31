"""Retrieval over application source and existing tests, as test generation uses it.

`docs/data/retrieval_dev_set/code_labels.csv` names, per acceptance criterion, the source
symbols a tester has to read and the existing tests that touch the criterion. The query is
the criterion id and text. Test generation also sends queries built from the pull request
and reads the changed files directly, so these numbers cover the criterion query alone.
The labels were written by one person and are used for scoring only.

    python -m backend.api.assistant_api.evaluation.code_retrieval [--live] [--json]
"""

import argparse
import csv
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from backend.api.assistant_api.core.config import ASSISTANT_ROOT
from backend.api.assistant_api.rag.models import ChunkKind, Retriever

LABELS_PATH = ASSISTANT_ROOT / "docs" / "data" / "retrieval_dev_set" / "code_labels.csv"
GROUPS = {
    "source": (ChunkKind.SOURCE,),
    "tests": (ChunkKind.TEST, ChunkKind.FIXTURE, ChunkKind.HELPER),
}
DEFAULT_KS = (1, 3, 5)


@dataclass(frozen=True)
class Case:
    criterion_id: str
    query: str
    expected: dict[str, tuple[str, ...]]  # group -> "path::symbol"


def load_cases(criteria: dict[str, str], path: Path = LABELS_PATH) -> list[Case]:
    cases = []
    with path.open(encoding="utf-8", newline="") as file:
        for row in csv.DictReader(file):
            criterion_id = row["criterion_id"]
            if criterion_id not in criteria:
                raise ValueError(f"Labelled criterion not in the catalogue: {criterion_id}")
            cases.append(
                Case(
                    criterion_id,
                    f"{criterion_id} {criteria[criterion_id]}",
                    {
                        "source": tuple(filter(None, row["source_symbols"].split(";"))),
                        "tests": tuple(filter(None, row["existing_tests"].split(";"))),
                    },
                )
            )
    return cases


def evaluate(retriever: Retriever, cases: Sequence[Case], ks: Sequence[int] = DEFAULT_KS) -> dict:
    """Mean recall@k and MRR per group, over the criteria that have a label in the group."""
    result = {}
    for group, kinds in GROUPS.items():
        recalls: dict[int, list[float]] = {k: [] for k in ks}
        ranks: list[float] = []
        missed = []
        for case in cases:
            expected = set(case.expected[group])
            if not expected:
                continue
            passages = retriever.search(case.query, k=max(ks), kind=kinds)
            found = [f"{p.chunk.source}::{p.chunk.symbol}" for p in passages]
            for k in ks:
                recalls[k].append(len(expected & set(found[:k])) / len(expected))
            ranks.append(
                next((1 / rank for rank, name in enumerate(found, 1) if name in expected), 0.0)
            )
            if expected - set(found[: max(ks)]):
                missed.append(
                    {"criterion_id": case.criterion_id,
                     "missing": sorted(expected - set(found[: max(ks)]))}
                )
        result[group] = {
            "criteria": len(ranks),
            "recall": {f"@{k}": round(sum(v) / len(v), 3) for k, v in recalls.items() if v},
            "mrr": round(sum(ranks) / len(ranks), 3) if ranks else None,
            "missed_at_max_k": missed,
        }
    return result


def render(result: dict, mode: str) -> str:
    ks = list(next(iter(result.values()))["recall"])
    lines = [
        f"Code retrieval evaluation ({mode})",
        "",
        "| Group | criteria | " + " | ".join(f"recall{k}" for k in ks) + " | MRR |",
        "|---|---|" + "---|" * (len(ks) + 1),
    ]
    for group, row in result.items():
        cells = " | ".join(f"{row['recall'][k]:.3f}" for k in ks)
        lines.append(f"| {group} | {row['criteria']} | {cells} | {row['mrr']:.3f} |")
    for group, row in result.items():
        if row["missed_at_max_k"]:
            lines.append(f"\n{group}, not found at {ks[-1]}:")
            lines += [
                f"- {m['criterion_id']}: {', '.join(m['missing'])}" for m in row["missed_at_max_k"]
            ]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="query the Meilisearch index")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    from backend.adapters.catalog.tickets import CatalogueTicketSource
    from backend.api.assistant_api.core.config import Settings
    from backend.api.assistant_api.rag.chunking import chunk_source, chunk_tests
    from backend.api.assistant_api.rag.index import MemoryIndex
    from backend.api.assistant_api.rag.retriever import IndexRetriever
    from backend.api.assistant_api.workflow.factory import build_reader

    settings = Settings.from_env()
    reader = build_reader(settings)
    tickets = CatalogueTicketSource(settings.catalogue_path, reader).all()
    criteria = {item.id: item.text for ticket in tickets for item in ticket.acceptance_criteria}

    if args.live:
        from backend.api.assistant_api.core.clients import create_meili_client
        from backend.api.assistant_api.rag.index import MeilisearchIndex

        if settings.meili_url is None:
            print("MEILI_URL and MEILI_KEY are required for --live.", file=sys.stderr)
            return 2
        index = MeilisearchIndex(create_meili_client(), settings.meili_index)
    else:
        index = MemoryIndex()
        root = settings.sut_path.resolve()
        for folder, chunker in (("services", chunk_source), ("tests", chunk_tests)):
            for path in reader.list_files(settings.sut_path / folder, "*.py"):
                index.upsert(
                    chunker(
                        reader.read_text(path),
                        path=path.relative_to(root).as_posix(),
                        content_hash="eval",
                    )
                )

    result = evaluate(IndexRetriever(index), load_cases(criteria))
    mode = "live" if args.live else "simulated"
    print(json.dumps(result, indent=2) if args.json else render(result, mode))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
