"""Score model-assisted ticket reviews against labelled criteria.

Every acceptance criterion of the catalogue carries a label in
`docs/data/review_dev_set/criterion_labels.csv`:

* `ambiguous`: the wording leaves a decision open, so a clarification is expected;
* `clear`: the wording and the cited specification section settle the behaviour.

Each ticket is reviewed under two contexts and for several runs: the passages the
workflow actually retrieves (`retrieved`), and every section of the specification in
full (`whole_spec`, the no-retrieval baseline). The labels
are only used for scoring; they are never passed to the model.

A finding on a `clear` criterion is not automatically wrong. It is a finding that a
reviewer has to read, so it is counted as a "flag on a clear criterion" and listed
with its question for manual classification.

    python -m backend.api.assistant_api.evaluation.review_quality [--runs 2] [--prompt-version v3] [--out FILE]
"""

import argparse
import csv
import json
import os
import sys
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.api.assistant_api.core.config import ASSISTANT_ROOT
from backend.api.assistant_api.domain.models import RetrievedPassage, Ticket
from backend.api.assistant_api.workflow.assessment import Assessor, apply_assessment

LABELS_PATH = ASSISTANT_ROOT / "docs" / "data" / "review_dev_set" / "criterion_labels.csv"
CONDITIONS = ("retrieved", "whole_spec")
AMBIGUOUS = "ambiguous"
CLEAR = "clear"


@dataclass(frozen=True)
class Label:
    ticket_id: str
    criterion_id: str
    label: str
    basis: str


def load_labels(path: Path = LABELS_PATH) -> dict[str, Label]:
    with path.open(encoding="utf-8", newline="") as file:
        rows = [Label(**row) for row in csv.DictReader(file)]
    labels = {row.criterion_id: row for row in rows}
    if len(labels) != len(rows):
        raise ValueError("A criterion has more than one label")
    unknown = {row.label for row in rows} - {AMBIGUOUS, CLEAR}
    if unknown:
        raise ValueError(f"Unknown label: {sorted(unknown)}")
    return labels


@dataclass
class Outcome:
    ticket_id: str
    condition: str
    run: int
    seconds: float
    input_tokens: int = 0
    output_tokens: int = 0
    error: str | None = None
    valid: bool = False
    findings: list[dict] = field(default_factory=list)


@dataclass(frozen=True)
class Context:
    ticket: Ticket
    passages: list[RetrievedPassage]


def describe_error(exc: Exception) -> str:
    """Type, HTTP status and provider error code; never the message or the request."""
    parts = [type(exc).__name__]
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        parts.append(f"HTTP {status}")
    body = getattr(exc, "body", None)
    detail = body.get("error", body) if isinstance(body, dict) else None
    code = detail.get("code") or detail.get("type") if isinstance(detail, dict) else None
    if isinstance(code, str):
        parts.append(code)
    return " ".join(parts)


def review_once(
    assessor: Assessor, context: Context, condition: str, run: int
) -> Outcome:
    """One model call. Failures are recorded, never raised, so a run can finish."""
    from langchain_core.callbacks import get_usage_metadata_callback

    start = time.monotonic()
    outcome = Outcome(context.ticket.id, condition, run, 0.0)
    try:
        with get_usage_metadata_callback() as usage:
            assessment = assessor.assess(context.ticket, context.passages)
    except Exception as exc:
        outcome.error = f"call failed: {describe_error(exc)}"
        outcome.seconds = round(time.monotonic() - start, 2)
        return outcome
    outcome.seconds = round(time.monotonic() - start, 2)
    for counts in usage.usage_metadata.values():
        outcome.input_tokens += counts.get("input_tokens", 0)
        outcome.output_tokens += counts.get("output_tokens", 0)
    try:
        checked = apply_assessment(assessment, context.ticket, context.passages)
    except ValueError as exc:
        outcome.error = str(exc)
        outcome.findings = [item.model_dump() for item in assessment.findings]
        return outcome
    outcome.valid = True
    outcome.findings = [
        {
            "category": item.category,
            "criterion_id": item.criterion_id,
            "question": item.question,
            "spec_indices": item.spec_indices,
            "evidence_sections": [p.section for p in item.spec_evidence],
        }
        for item in checked.findings
    ]
    return outcome


def evaluate(
    assessor: Assessor,
    contexts: dict[str, dict[str, Context]],
    *,
    runs: int,
    conditions: Sequence[str] = CONDITIONS,
    on_outcome: Callable[[Outcome], None] = lambda outcome: None,
) -> list[Outcome]:
    outcomes = []
    for run in range(1, runs + 1):
        for ticket_id, by_condition in contexts.items():
            for condition in conditions:
                outcome = review_once(assessor, by_condition[condition], condition, run)
                outcomes.append(outcome)
                on_outcome(outcome)
    return outcomes


def _rate(part: int, whole: int) -> float | None:
    return round(part / whole, 3) if whole else None


def score(
    outcomes: Iterable[Outcome],
    labels: dict[str, Label],
    ticket_sections: dict[str, list[str]],
) -> dict[str, dict]:
    """Per condition: validity, ambiguity recall and flags on clear criteria.

    Rates use only calls whose citations validated; invalid calls are counted apart.
    """
    by_condition: dict[str, list[Outcome]] = defaultdict(list)
    for outcome in outcomes:
        by_condition[outcome.condition].append(outcome)
    ambiguous_ids = {key for key, item in labels.items() if item.label == AMBIGUOUS}
    clear_ids = {key for key, item in labels.items() if item.label == CLEAR}
    result = {}
    for condition, items in by_condition.items():
        valid = [item for item in items if item.valid]
        ambiguous_hit = ambiguous_total = clear_flagged = clear_total = 0
        findings = contradictions = anchored = anchorable = ticket_wide = 0
        for outcome in valid:
            flagged = {f["criterion_id"] for f in outcome.findings if f["criterion_id"]}
            scope = {key for key, label in labels.items() if label.ticket_id == outcome.ticket_id}
            ambiguous_total += len(scope & ambiguous_ids)
            ambiguous_hit += len(scope & ambiguous_ids & flagged)
            clear_total += len(scope & clear_ids)
            clear_flagged += len(scope & clear_ids & flagged)
            findings += len(outcome.findings)
            ticket_wide += sum(1 for f in outcome.findings if not f["criterion_id"])
            contradictions += sum(1 for f in outcome.findings if f["category"] == "contradiction")
            wanted = set(ticket_sections.get(outcome.ticket_id, []))
            if condition == "retrieved" and wanted:
                for f in outcome.findings:
                    anchorable += 1
                    anchored += bool(wanted & set(f["evidence_sections"]))
        result[condition] = {
            "calls": len(items),
            "valid_calls": len(valid),
            "valid_rate": _rate(len(valid), len(items)),
            "failures": sorted({item.error for item in items if item.error}),
            "ambiguous_recall": _rate(ambiguous_hit, ambiguous_total),
            "ambiguous_hit_total": f"{ambiguous_hit}/{ambiguous_total}",
            "clear_flag_rate": _rate(clear_flagged, clear_total),
            "clear_flag_total": f"{clear_flagged}/{clear_total}",
            "findings_per_valid_call": round(findings / len(valid), 2) if valid else None,
            "ticket_wide_findings": ticket_wide,
            "contradiction_findings": contradictions,
            "findings_citing_own_sections": (
                _rate(anchored, anchorable) if condition == "retrieved" else None
            ),
            "avg_seconds": round(sum(i.seconds for i in items) / len(items), 1),
            "avg_input_tokens": round(sum(i.input_tokens for i in items) / len(items)),
            "avg_output_tokens": round(sum(i.output_tokens for i in items) / len(items)),
        }
    return result


def render(scores: dict[str, dict], runs: int, model: str) -> str:
    rows = [
        ("valid calls", lambda s: f"{s['valid_calls']}/{s['calls']}"),
        ("ambiguous criteria flagged", lambda s: f"{s['ambiguous_hit_total']} ({s['ambiguous_recall']})"),
        ("clear criteria flagged", lambda s: f"{s['clear_flag_total']} ({s['clear_flag_rate']})"),
        ("findings per valid call", lambda s: str(s["findings_per_valid_call"])),
        ("ticket-wide findings", lambda s: str(s["ticket_wide_findings"])),
        ("contradiction findings", lambda s: str(s["contradiction_findings"])),
        ("findings citing own sections", lambda s: str(s["findings_citing_own_sections"])),
        ("avg seconds / call", lambda s: str(s["avg_seconds"])),
        ("avg tokens in / out", lambda s: f"{s['avg_input_tokens']} / {s['avg_output_tokens']}"),
    ]
    lines = [
        f"Review quality: {model}, {runs} run(s) per ticket and condition",
        "",
        "| Measure | " + " | ".join(CONDITIONS) + " |",
        "|---|" + "---|" * len(CONDITIONS),
    ]
    for name, fmt in rows:
        cells = [fmt(scores[c]) if c in scores else "n/a" for c in CONDITIONS]
        lines.append(f"| {name} | " + " | ".join(cells) + " |")
    for condition in CONDITIONS:
        failures = scores.get(condition, {}).get("failures", [])
        if failures:
            lines.append(f"\n{condition} failures: {'; '.join(failures)}")
    return "\n".join(lines)


def whole_spec_context(ticket: Ticket, spec_text: str, content_hash_value: str) -> Context:
    """Every specification section as its own passage, in full and without retrieval.

    One passage per section keeps the passage indices meaningful, so the model can cite
    sections and its citations can be validated like those of the retrieved context.
    """
    from backend.api.assistant_api.rag.chunking import chunk_specification

    chunks = chunk_specification(
        spec_text,
        source="docs/FUNCTIONAL_SPEC.md",
        revision=1,
        content_hash=content_hash_value,
    )
    passages = [
        RetrievedPassage(
            kind="spec",
            source=chunk.source,
            version="all-sections",
            content_hash=content_hash_value,
            section=chunk.section,
            line=chunk.line,
            excerpt=chunk.text,
        )
        for chunk in chunks
    ]
    return Context(ticket, passages)


def capture_contexts(ticket_ids: Sequence[str]) -> dict[str, dict[str, Context]]:
    """The passages the workflow really attaches, plus the whole specification."""
    from backend.api.assistant_api.core.config import Settings
    from backend.api.assistant_api.domain.models import ReviewStatus
    from backend.api.assistant_api.evaluation.review import ContextCapture
    from backend.api.assistant_api.store.documents import content_hash
    from backend.api.assistant_api.workflow.factory import build_reader, build_services
    from backend.api.assistant_api.workflow.service import SPEC_SOURCE

    settings = Settings.from_env()
    if not settings.rag_enabled:
        raise RuntimeError("RAG_ENABLED=true and a filled Meilisearch index are required")
    spec_text = build_reader(settings).read_text(settings.sut_path / SPEC_SOURCE)
    digest = content_hash(spec_text)
    contexts: dict[str, dict[str, Context]] = {}
    with TemporaryDirectory(prefix="qa-review-quality-") as directory:
        isolated = settings.model_copy(
            update={"database_path": Path(directory) / "workflow.sqlite3"}
        )
        for ticket_id in ticket_ids:
            capture = ContextCapture()
            services = build_services(isolated, assessor=capture)
            ticket = services.tickets.get(ticket_id)
            if ticket is None:
                raise RuntimeError(f"Ticket not found: {ticket_id}")
            review, _ = services.reviews.request_review(ticket_id, "evaluation")
            if review.status == ReviewStatus.BLOCKED or capture.spec is None:
                raise RuntimeError(f"Unable to capture the context of {ticket_id}")
            if any("Retrieval is unavailable" in note for note in review.report.notes):
                raise RuntimeError("Retrieval is unavailable; cannot capture contexts")
            contexts[ticket_id] = {
                "retrieved": Context(ticket, capture.spec),
                "whole_spec": whole_spec_context(ticket, spec_text, digest),
            }
    return contexts


def build_assessor(args: argparse.Namespace) -> Assessor:
    from langchain_openai import ChatOpenAI

    from backend.api.assistant_api.agents.ticket_review_agent import LLMAssessor

    key = os.environ.get(args.api_key_env)
    if not key:
        raise RuntimeError(f"Environment variable {args.api_key_env} is not set")
    options = {"reasoning_effort": args.reasoning_effort} if args.reasoning_effort else {}
    model = ChatOpenAI(
        model=args.model,
        base_url=args.base_url,
        api_key=key,
        temperature=0,
        timeout=args.timeout,
        max_retries=4,
        **options,
    )
    return LLMAssessor(model, prompt_version=args.prompt_version)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="openai/gpt-oss-20b")
    parser.add_argument("--base-url", default="https://api.groq.com/openai/v1")
    parser.add_argument("--api-key-env", default="GROQ_API_KEY")
    parser.add_argument("--reasoning-effort", default="low")
    parser.add_argument("--prompt-version", choices=("v1", "v2", "v3"), default="v3")
    parser.add_argument("--runs", type=int, default=2)
    parser.add_argument("--conditions", nargs="+", choices=CONDITIONS, default=list(CONDITIONS))
    parser.add_argument("--tickets", nargs="+", help="default: every labelled ticket")
    parser.add_argument("--timeout", type=float, default=180)
    parser.add_argument("--out", type=Path, help="write the raw outcomes and scores as JSON")
    args = parser.parse_args(argv)

    labels = load_labels()
    ticket_ids = args.tickets or sorted({item.ticket_id for item in labels.values()})
    contexts = capture_contexts(ticket_ids)
    ticket_sections = {tid: c["retrieved"].ticket.spec_sections for tid, c in contexts.items()}
    assessor = build_assessor(args)

    def progress(outcome: Outcome) -> None:
        status = "ok" if outcome.valid else f"FAILED ({outcome.error})"
        print(
            f"run {outcome.run} {outcome.ticket_id} {outcome.condition}: "
            f"{status}, {outcome.seconds}s",
            file=sys.stderr,
            flush=True,
        )

    outcomes = evaluate(
        assessor, contexts, runs=args.runs, conditions=args.conditions, on_outcome=progress
    )
    scores = score(outcomes, labels, ticket_sections)
    print(render(scores, args.runs, f"{args.model}, prompt {args.prompt_version}"))
    if args.out:
        args.out.write_text(
            json.dumps(
                {
                    "model": args.model,
                    "prompt_version": args.prompt_version,
                    "runs": args.runs,
                    "scores": scores,
                    "outcomes": [asdict(item) for item in outcomes],
                },
                indent=2,
                ensure_ascii=True,
            ),
            encoding="utf-8",
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
