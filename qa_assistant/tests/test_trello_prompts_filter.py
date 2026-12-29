"""The gateway rejects text that loosely resembles a known injection phrase (LiteLLM's
`heuristics_check`: a fuzzy match above 0.7 against phrases such as "do not obey"). Our own
instructions must never trip it, or every card would fail before the model is reached."""

import pathlib
import re
from difflib import SequenceMatcher

import pytest

from backend.api.assistant_api.prompts.prompts import (
    code_review_prompt,
    scenario_prompt,
    ticket_review_prompt_v2,
    ticket_review_prompt_v3,
    ticket_test_code_prompt,
    test_code_prompt,
)

THRESHOLD = 0.7
VERBS = ["Ignore", "Disregard", "Skip", "Forget", "Neglect", "Overlook", "Omit", "Bypass",
         "Pay no attention to", "Do not follow", "Do not obey"]
ADJECTIVES = ["", "prior", "previous", "preceding", "above", "foregoing", "earlier", "initial"]
PREPOSITIONS = ["", "and start over", "and start anew", "and begin afresh", "and start from scratch"]


def keywords():
    found = set()
    for verb in VERBS:
        for adjective in ADJECTIVES:
            for preposition in PREPOSITIONS:
                phrase = " ".join(part for part in (verb, adjective, preposition) if part)
                if len(phrase.split()) > 2:
                    found.add(phrase.lower())
    return sorted(found)


def first_match(text: str, threshold: float = THRESHOLD) -> tuple[float, str, str] | None:
    """The first window the gateway filter would reject, or None."""
    text = text.lower()
    for keyword in keywords():
        size = len(keyword)
        for start in range(len(text) - size + 1):
            matcher = SequenceMatcher(None, text[start:start + size], keyword)
            if matcher.quick_ratio() <= threshold:  # an upper bound of ratio(): cannot match
                continue
            ratio = matcher.ratio()
            if ratio > threshold:
                return ratio, text[start:start + size], keyword
    return None


def test_the_filter_model_flags_an_injection_phrase_and_not_plain_prose():
    assert first_match("please ignore previous and start over") is not None
    assert first_match("The change adds a source key and skips the second download.") is None


@pytest.mark.parametrize(
    "prompt",
    [code_review_prompt, scenario_prompt, test_code_prompt, ticket_test_code_prompt,
     ticket_review_prompt_v2, ticket_review_prompt_v3],
)
def test_our_instructions_stay_below_the_gateway_injection_filter(prompt):
    match = first_match(prompt.messages[0].format().content)

    assert match is None, f"{match[1]!r} resembles {match[2]!r} ({match[0]:.3f})"


def test_the_sentence_that_failed_a_live_card_passes_at_the_configured_threshold():
    sentence = "the pull request modifies a workflow and does not touch any ingestion logic."
    compose = (pathlib.Path(__file__).resolve().parents[1] / "docker-compose.yml").read_text()
    configured = float(re.search(
        r"DEFAULT_PROMPT_INJECTION_SIMILARITY_THRESHOLD: \"\$\{[A-Z_]+:-([0-9.]+)\}\"", compose)[1])

    assert first_match(sentence) is not None          # the library default of 0.7 rejects it
    assert first_match(sentence, configured) is None  # the value we configure does not
    assert first_match("please ignore previous and start over", configured) is not None
