"""Unit tests for statistics card rejection in Facebook photo classification."""

import json
import pytest

from app.services.facebook_content_classifier import _PROMPT, _parse

_MISSING = object()


@pytest.mark.parametrize(
    ("raw_type", "stats_value", "expected_type", "expect_kept"),
    [
        ("discussion", True, "other", False),
        ("discussion", _MISSING, "other", False),
        ("discussion", "false", "other", False),
        ("discussion", False, "discussion", True),
        ("news", True, "other", False),
        ("news", _MISSING, "news", True),
        ("news", False, "news", True),
        ("quote", True, "quote", True),
    ],
)
def test_parse_statistics_card_gate(raw_type, stats_value, expected_type, expect_kept):
    """Statistics cards reject news on true and discussion unless explicitly false."""
    payload = {
        "type": raw_type,
        "headline": "Verstappen wins pole",
        "quote": "We had a great car today.",
        "speaker": "Max Verstappen",
        "question": "Who has the best pole-to-win ratio?",
        "label": "DISCUSSION",
        "subject_name": "Max Verstappen",
    }
    if stats_value is not _MISSING:
        payload["statistics_card"] = stats_value

    result = _parse(json.dumps(payload))

    assert result["type"] == expected_type
    assert result["statistics_card"] is (stats_value is True)
    if not expect_kept:
        assert result["headline"] == ""
        assert result["quote"] == ""
        assert result["speaker"] == ""
        assert result["question"] == ""
        assert result["label"] == ""
        assert result["subject_name"] == ""
    elif raw_type == "discussion":
        assert result["question"] == "Who has the best pole-to-win ratio?"
        assert result["label"] == "DISCUSSION"
        assert result["subject_name"] == "Max Verstappen"
    elif raw_type == "news":
        assert result["headline"] == "Verstappen wins pole"
    elif raw_type == "quote":
        assert result["quote"] == "We had a great car today."
        assert result["speaker"] == "Max Verstappen"


def test_prompt_formats_with_statistics_card_and_no_sprint_wins():
    """Classifier prompt formats cleanly, asks for statistics_card, and drops SPRINT WINS."""
    rendered = _PROMPT.format(niche="Formula 1")
    assert "statistics_card" in rendered
    assert "SPRINT WINS" not in rendered
