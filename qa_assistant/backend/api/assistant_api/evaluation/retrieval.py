"""Retrieval evaluation on a dev set derived from the ticket catalogue.

Every criterion of a ticket that names spec sections is one case: the query is
the criterion text and the expected sections are the ones the ticket cites.
Unknown tickets (TX-999) and tickets without references (TX-109..TX-111) have no
expected section; they are abstention cases and are reported apart.
`reference_cases.csv` is never read here; it is reserved for the final evaluation.

    python -m backend.api.assistant_api.evaluation.retrieval [--live] [--k 1 3 5] [--json]
        [--min-recall 3=0.9 5=0.95] [--min-mrr 0.9]

With --min-recall or --min-mrr the command exits with status 3 when a result is below
its threshold, so a scheduled or pull-request run fails on a retrieval regression.

Without --live the spec is indexed in memory ("simulated"); with --live the
already ingested Meilisearch index is queried ("live").
"""

import argparse
import json
import sys
from dataclasses import asdict, dataclass, field

from backend.api.assistant_api.domain.models import Ticket
from backend.api.assistant_api.rag.models import ChunkKind, Retriever

DEFAULT_KS = (1, 3, 5)
UNKNOWN_TICKET_QUERY = "Support for loyalty points in the mobile application."
# Requests the TaxiFare spec says nothing about. Used only to see whether the retrieval
# score separates a question the spec can answer from one it cannot.
OUT_OF_SCOPE_QUERIES = (
    UNKNOWN_TICKET_QUERY,
    "The user can change the interface language to French.",
    "Export the monthly invoice as a PDF file.",
    "Send a push notification when the driver arrives.",
    "Reset the password through a link sent by email.",
    "Show the weather forecast before the user books a ride.",
    # Same vocabulary as the spec (fare, trip, taxi, API) but a subject it does not cover.
    "Refund the fare automatically when the driver cancels the trip.",
    "The taxi fare receipt shows the driver rating and a tip option.",
    "Users can share a trip with friends through a link.",
    "The API supports pagination of past fare predictions per user.",
    "Drivers can accept or decline a trip request within thirty seconds.",
    "Pay for the trip with a credit card stored in the user profile.",
    "Prices are shown in euros and converted from dollars at the daily rate.",
    "Support night surcharges and holiday pricing for the taxi fare.",
    "Store the user's favourite pickup locations for faster booking.",
    "Allow the administrator to deactivate a taxi driver account.",
    "Display the estimated arrival time of the taxi on a map.",
    "Group bookings of several passengers split the fare equally.",
    "Rate limiting rejects more than one hundred API requests per minute.",
    "The mobile application works offline and syncs when the connection returns.",
)


@dataclass(frozen=True)
class Case:
    case_id: str
    query: str
    expected_sections: tuple[str, ...]


def build_cases(tickets: list[Ticket]) -> list[Case]:
    """The query is the criterion text alone, as in the review workflow."""
    cases = [
        Case(f"{ticket.id}/{item.id}", item.text, tuple(ticket.spec_sections))
        for ticket in tickets
        for item in ticket.acceptance_criteria
    ]
    cases.append(Case("TX-999/AC-999-1", UNKNOWN_TICKET_QUERY, ()))
    return cases


def top_score(retriever: Retriever, query: str) -> float:
    passages = retriever.search(query, k=1, kind=ChunkKind.SPEC)
    return passages[0].score or 0.0 if passages else 0.0


def covers(section: str | None, wanted: str) -> bool:
    """A cited section also covers its subsections: "5" is met by "5.1"."""
    return section is not None and (section == wanted or section.startswith(f"{wanted}."))


def recall_at(found: list[str | None], expected: tuple[str, ...], k: int) -> float:
    hits = sum(1 for want in expected if any(covers(s, want) for s in found[:k]))
    return hits / len(expected)


def reciprocal_rank(found: list[str | None], expected: tuple[str, ...]) -> float:
    for rank, section in enumerate(found, start=1):
        if any(covers(section, want) for want in expected):
            return 1 / rank
    return 0.0


@dataclass
class Report:
    mode: str
    ks: tuple[int, ...]
    cases: int = 0
    recall: dict[int, float] = field(default_factory=dict)
    mrr: float = 0.0
    misses: list[dict] = field(default_factory=list)
    abstention: list[dict] = field(default_factory=list)
    rag_context_chars: dict[int, float] = field(default_factory=dict)
    whole_spec_chars: int = 0
    in_scope_scores: list[float] = field(default_factory=list)
    out_of_scope_scores: list[float] = field(default_factory=list)

    def to_dict(self) -> dict:
        data = asdict(self)
        data["recall"] = {f"recall@{k}": round(v, 3) for k, v in self.recall.items()}
        data["mrr"] = round(self.mrr, 3)
        data["score_separation"] = self.score_separation()
        return data

    def score_separation(self) -> dict | None:
        """Whether one score threshold could tell answerable queries from unanswerable ones."""
        if not self.in_scope_scores or not self.out_of_scope_scores:
            return None
        lowest_in = min(self.in_scope_scores)
        highest_out = max(self.out_of_scope_scores)
        return {
            "lowest_in_scope_top_score": round(lowest_in, 3),
            "highest_out_of_scope_top_score": round(highest_out, 3),
            "separable": highest_out < lowest_in,
            "in_scope_below_highest_out_of_scope": sum(
                1 for score in self.in_scope_scores if score <= highest_out
            ),
        }


def evaluate(
    retriever: Retriever,
    cases: list[Case],
    *,
    spec_chars: int,
    mode: str,
    ks: tuple[int, ...] = DEFAULT_KS,
) -> Report:
    report = Report(mode=mode, ks=ks, whole_spec_chars=spec_chars)
    top = max(ks)
    totals = dict.fromkeys(ks, 0.0)
    context = dict.fromkeys(ks, 0)
    ranks = 0.0
    scored = 0
    for case in cases:
        passages = retriever.search(case.query, k=top, kind=ChunkKind.SPEC)
        found = [passage.chunk.section for passage in passages]
        if not case.expected_sections:
            report.abstention.append(
                {
                    "case": case.case_id,
                    "top_sections": found[:3],
                    "top_score": passages[0].score if passages else None,
                }
            )
            continue
        scored += 1
        report.in_scope_scores.append(passages[0].score or 0.0 if passages else 0.0)
        for k in ks:
            totals[k] += recall_at(found, case.expected_sections, k)
            context[k] += sum(len(p.chunk.text) for p in passages[:k])
        ranks += reciprocal_rank(found, case.expected_sections)
        if recall_at(found, case.expected_sections, top) < 1:
            report.misses.append(
                {"case": case.case_id, "expected": list(case.expected_sections), "found": found}
            )
    report.out_of_scope_scores = [top_score(retriever, query) for query in OUT_OF_SCOPE_QUERIES]
    report.cases = scored
    if scored:
        report.recall = {k: totals[k] / scored for k in ks}
        report.rag_context_chars = {k: context[k] / scored for k in ks}
        report.mrr = ranks / scored
    return report


def render(report: Report) -> str:
    ks = report.ks
    lines = [
        f"Retrieval evaluation ({report.mode}), {report.cases} scored criteria",
        "",
        "| Method | " + " | ".join(f"recall@{k}" for k in ks) + " | MRR | avg context chars |",
        "|---|" + "---|" * (len(ks) + 2),
        "| Lexical retrieval | "
        + " | ".join(f"{report.recall.get(k, 0):.3f}" for k in ks)
        + f" | {report.mrr:.3f} | "
        + ", ".join(f"@{k}: {report.rag_context_chars.get(k, 0):.0f}" for k in ks)
        + " |",
        "| Whole spec in prompt | "
        + " | ".join("1.000" for _ in ks)
        + f" | n/a | {report.whole_spec_chars} |",
    ]
    if report.misses:
        lines += ["", f"Criteria missing an expected section at k={max(ks)}:"]
        lines += [
            f"- {m['case']}: expected {m['expected']}, found {m['found']}" for m in report.misses
        ]
    separation = report.score_separation()
    if separation:
        lines += [
            "",
            f"Top retrieval score: lowest for the {len(report.in_scope_scores)} answerable "
            f"criteria {separation['lowest_in_scope_top_score']}, highest for the "
            f"{len(report.out_of_scope_scores)} out-of-scope queries "
            f"{separation['highest_out_of_scope_top_score']}; "
            + (
                "a score threshold would separate them."
                if separation["separable"]
                else f"{separation['in_scope_below_highest_out_of_scope']} answerable criteria "
                "score no higher than the best out-of-scope query, so a score threshold "
                "cannot tell them apart."
            ),
        ]
    if report.abstention:
        lines += ["", "Abstention cases (no expected section):"]
        lines += [
            f"- {a['case']}: top sections {a['top_sections']}, top score {a['top_score']}"
            for a in report.abstention
        ]
    return "\n".join(lines)


def parse_recall_thresholds(values: list[str]) -> dict[int, float]:
    thresholds = {}
    for value in values:
        k, _, minimum = value.partition("=")
        thresholds[int(k)] = float(minimum)
    return thresholds


def check_thresholds(
    report: Report, min_recall: dict[int, float], min_mrr: float | None
) -> list[str]:
    """One message per result below its threshold."""
    failures = []
    for k, minimum in sorted(min_recall.items()):
        if k not in report.recall:
            failures.append(f"recall@{k} was not measured; add --k {k}")
        elif report.recall[k] < minimum:
            failures.append(f"recall@{k} {report.recall[k]:.3f} is below {minimum}")
    if min_mrr is not None and report.mrr < min_mrr:
        failures.append(f"MRR {report.mrr:.3f} is below {min_mrr}")
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Retrieval evaluation")
    parser.add_argument("--live", action="store_true", help="query the Meilisearch index")
    parser.add_argument("--k", type=int, nargs="+", default=list(DEFAULT_KS))
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--min-recall", nargs="+", default=[], metavar="K=VALUE")
    parser.add_argument("--min-mrr", type=float)
    args = parser.parse_args(argv)
    ks = tuple(sorted(set(args.k)))
    min_recall = parse_recall_thresholds(args.min_recall)

    from backend.adapters.catalog.tickets import CatalogueTicketSource
    from backend.api.assistant_api.core.config import Settings
    from backend.api.assistant_api.rag.chunking import chunk_specification
    from backend.api.assistant_api.rag.index import MemoryIndex
    from backend.api.assistant_api.rag.retriever import IndexRetriever
    from backend.api.assistant_api.workflow.factory import build_reader
    from backend.api.assistant_api.workflow.service import SPEC_SOURCE

    settings = Settings.from_env()
    reader = build_reader(settings)
    tickets = CatalogueTicketSource(settings.catalogue_path, reader).all()
    spec = reader.read_text(settings.sut_path / SPEC_SOURCE)

    if args.live:
        from backend.api.assistant_api.core.clients import create_meili_client
        from backend.api.assistant_api.rag.index import MeilisearchIndex

        if settings.meili_url is None:
            print("MEILI_URL and MEILI_KEY are required for --live.", file=sys.stderr)
            return 2
        index = MeilisearchIndex(create_meili_client(), settings.meili_index)
        mode = "live"
    else:
        index = MemoryIndex()
        index.upsert(
            chunk_specification(spec, source=SPEC_SOURCE, revision=1, content_hash="eval")
        )
        mode = "simulated"

    report = evaluate(
        IndexRetriever(index), build_cases(tickets), spec_chars=len(spec), mode=mode, ks=ks
    )
    if not report.cases:
        print("No criteria with expected sections to evaluate.", file=sys.stderr)
        return 1
    print(json.dumps(report.to_dict(), indent=2) if args.json else render(report))
    failures = check_thresholds(report, min_recall, args.min_mrr)
    for failure in failures:
        print(f"FAILED: {failure}", file=sys.stderr)
    return 3 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
