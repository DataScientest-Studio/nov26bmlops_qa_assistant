"""Report what reviewers made of the assistant's output.

Reviewers vote helpful or not helpful on a spec passage a report cites and on the passages
that back a model finding. This report groups the votes that still match their review by
spec section, so a section that is cited often and voted down shows up as a candidate to
inspect: a chunking problem, a wrong retrieval, or a dev-set case to add.

Votes are reviewer opinions, not ground truth. The report reads them and changes nothing;
a human decides what becomes a dev-set case.

It also counts what happened to the manual test cases proposed on Trello cards: approved
as written, approved after an edit, linked as a duplicate, or not approved.

    python -m backend.api.assistant_api.evaluation.feedback [--min-votes N] [--json]
"""

import argparse
import json
from collections import defaultdict
from dataclasses import asdict, dataclass

DEFAULT_MIN_VOTES = 3


@dataclass(frozen=True)
class SectionVotes:
    section: str
    helpful: int
    not_helpful: int

    @property
    def total(self) -> int:
        return self.helpful + self.not_helpful

    @property
    def helpful_rate(self) -> float:
        return self.helpful / self.total


def by_section(votes: list[dict]) -> list[SectionVotes]:
    """Votes per spec section, most voted first. A passage without a section is "(none)"."""
    counts: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for vote in votes:
        counts[vote["section"] or "(none)"][0 if vote["helpful"] else 1] += 1
    rows = [SectionVotes(section, *pair) for section, pair in counts.items()]
    return sorted(rows, key=lambda row: (-row.total, row.section))


def unhelpful_cases(votes: list[dict]) -> list[dict]:
    """Where a reviewer voted against a passage, with the ticket and criterion it was for."""
    seen: dict[tuple, int] = defaultdict(int)
    for vote in votes:
        if not vote["helpful"]:
            key = (vote["ticket_id"], vote["criterion_id"], vote["section"], vote["target_type"])
            seen[key] += 1
    return [
        {
            "ticket_id": ticket,
            "criterion_id": criterion,
            "section": section,
            "target_type": target,
            "not_helpful_votes": count,
        }
        for (ticket, criterion, section, target), count in sorted(
            seen.items(), key=lambda item: (-item[1], str(item[0]))
        )
    ]


def build_report(votes: list[dict], min_votes: int = DEFAULT_MIN_VOTES) -> dict:
    sections = by_section(votes)
    helpful = sum(row.helpful for row in sections)
    flagged = [row for row in sections if row.total >= min_votes and row.helpful_rate < 0.5]
    return {
        "votes": len(votes),
        "helpful": helpful,
        "not_helpful": len(votes) - helpful,
        "min_votes_for_attention": min_votes,
        "sections": [
            {**asdict(row), "total": row.total, "helpful_rate": round(row.helpful_rate, 3)}
            for row in sections
        ],
        "needs_attention": [row.section for row in flagged],
        "unhelpful_cases": unhelpful_cases(votes),
    }


def render(report: dict) -> str:
    if not report["votes"]:
        return "No votes recorded yet."
    lines = [
        f"{report['votes']} votes still matching their review: "
        f"{report['helpful']} helpful, {report['not_helpful']} not helpful",
        "",
        "| Section | Helpful | Not helpful | Helpful rate |",
        "|---|---|---|---|",
    ]
    lines += [
        f"| {row['section']} | {row['helpful']} | {row['not_helpful']} | {row['helpful_rate']:.2f} |"
        for row in report["sections"]
    ]
    attention = report["needs_attention"]
    lines += [
        "",
        f"Sections with at least {report['min_votes_for_attention']} votes and a helpful rate "
        "below 0.5: " + (", ".join(attention) if attention else "none"),
    ]
    if report["unhelpful_cases"]:
        lines += ["", "Passages voted down (candidates to inspect, not labels):"]
        lines += [
            f"- {case['ticket_id']}"
            + (f"/{case['criterion_id']}" if case["criterion_id"] else "")
            + f": section {case['section']} ({case['target_type']}), "
            f"{case['not_helpful_votes']} vote(s)"
            for case in report["unhelpful_cases"]
        ]
    return "\n".join(lines)


def render_cases(counts: dict[str, int]) -> str:
    if not counts["proposed"]:
        return "Manual test cases: none generated yet."
    return (
        f"Manual test cases: {counts['proposed']} proposed; "
        f"{counts['approved_unchanged']} approved unchanged, "
        f"{counts['approved_edited']} approved after an edit, "
        f"{counts['linked_duplicate']} linked as duplicate, "
        f"{counts['rejected']} rejected, "
        f"{counts['not_approved']} not approved."
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Report reviewer votes by spec section")
    parser.add_argument("--min-votes", type=int, default=DEFAULT_MIN_VOTES)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    from backend.api.assistant_api.core.config import Settings
    from backend.api.assistant_api.store.database import Database
    from backend.api.assistant_api.store.manual_test_cases import ManualTestCaseStore
    from backend.api.assistant_api.store.reviews import ReviewStore

    settings = Settings.from_env()
    database = Database(settings.database_path)
    report = build_report(ReviewStore(database).feedback_votes(), args.min_votes)
    cases = ManualTestCaseStore(database).outcome_counts()
    if args.json:
        print(json.dumps({**report, "manual_test_cases": cases}, indent=2))
    else:
        print(f"{render(report)}\n\n{render_cases(cases)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
