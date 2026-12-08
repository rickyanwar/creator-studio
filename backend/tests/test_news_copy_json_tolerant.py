"""Tests for tolerant JSON parsing in news_copywriter (strict=False)."""
from __future__ import annotations

from app.services.news_copywriter import (
    _parse_discussion_copy,
    _parse_discussion_factcheck,
    _parse_news_copy,
    _parse_pinterest_hashtags,
    _parse_pinterest_keyword,
)


def test_parse_news_copy_raw_newline_in_string():
    raw = (
        '{"type": "news", "is_breaking": false, '
        '"title": "Verstappen takes pole in Suzuka", '
        '"subtitle": "Red Bull", '
        '"caption": "First paragraph.\nSecond paragraph with\ttab."}'
    )
    category, is_breaking, title, subtitle, caption = _parse_news_copy(raw)
    assert category == "news"
    assert is_breaking is False
    assert title == "Verstappen takes pole in Suzuka"
    assert subtitle == "Red Bull"
    assert caption == "First paragraph.\nSecond paragraph with\ttab."


def test_other_copywriter_parsers_tolerate_raw_newlines():
    valid, reason = _parse_discussion_factcheck('{"valid": true, "reason": "Line 1\nLine 2"}')
    assert valid is True
    assert reason == "Line 1\nLine 2"

    label, question, subject, caption = _parse_discussion_copy(
        '{"label": "DISCUSSION", "question": "Who\nwins?", "subject": "F1", "caption": "Debate\nhere"}'
    )
    assert label == "DISCUSSION"
    assert question == "Who\nwins?"
    assert caption == "Debate\nhere"

    kw = _parse_pinterest_keyword('{"keyword": "Senna\nLotus"}')
    assert kw == "Senna\nLotus"

    tags = _parse_pinterest_hashtags('{"hashtags": "#f1\n#senna"}')
    assert tags == "#f1\n#senna"
