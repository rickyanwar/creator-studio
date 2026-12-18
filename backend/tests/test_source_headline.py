"""Recreate cards keep the source headline (owner 2026-12-18)."""
from types import SimpleNamespace

import pytest

from app.services import source_headline as sh

PAGE_EN = SimpleNamespace(name="Sector One", caption_language="en")
PAGE_DE = SimpleNamespace(name="Formula Archives", caption_language="de")
SOURCE = "FERRARI'S TWO DRIVER CONCERNS OVER HIRING HORNER"


def _answers(monkeypatch, *replies):
    calls = []

    def fake(prompt):
        calls.append(prompt)
        return replies[min(len(calls), len(replies)) - 1], "test"

    monkeypatch.setattr("app.services.ai_caption.generate_caption", fake)
    return calls


def test_same_words_with_marks_is_kept(monkeypatch):
    _answers(monkeypatch, '{"source_language": "en", "headline": "**Ferrari\\u2019s** two **driver concerns** over hiring Horner"}')
    assert sh.source_headline(SOURCE, PAGE_EN) == "**Ferrari\u2019s** two **driver concerns** over hiring Horner"


def test_reworded_headline_is_refused_and_source_kept(monkeypatch):
    # 28174/28175: the model reworded and even added names that the source never had.
    calls = _answers(
        monkeypatch,
        '{"source_language": "en", "headline": "**Ferrari** face **two driver concerns** over hiring Horner"}',
        '{"source_language": "en", "headline": "**Ferrari** weighs Horner despite concerns about Hamilton and Verstappen"}',
    )
    assert sh.source_headline(SOURCE, PAGE_EN) == SOURCE
    assert len(calls) == 2


def test_a_lie_about_the_language_does_not_let_a_rewrite_through(monkeypatch):
    _answers(monkeypatch, '{"source_language": "it", "headline": "**Ferrari** face **two driver concerns** over hiring Horner"}')
    assert sh.source_headline(SOURCE, PAGE_EN) == SOURCE


def test_faithful_translation_is_accepted_for_another_language(monkeypatch):
    _answers(monkeypatch, '{"source_language": "en", "headline": "**Ferraris** zwei **Fahrer-Bedenken** bei einer Verpflichtung von Horner"}')
    assert sh.source_headline(SOURCE, PAGE_DE).startswith("**Ferraris** zwei")


def test_translation_that_drops_a_number_is_refused(monkeypatch):
    _answers(monkeypatch, '{"source_language": "en", "headline": "**Verstappen** gewinnt wieder"}')
    assert sh.source_headline("Verstappen wins his 66th race since 2021", PAGE_DE) == "Verstappen wins his 66th race since 2021"


@pytest.mark.parametrize("reply", ["not json", '{"source_language": "en", "headline": "**Ferrari\'s two"}', '{"headline": ""}'])
def test_unusable_answers_fall_back_to_the_source(monkeypatch, reply):
    _answers(monkeypatch, reply)
    assert sh.source_headline(SOURCE, PAGE_EN) == SOURCE


def test_marks_and_line_breaks_in_the_source_are_cleaned():
    assert sh.plain("**Max**  Verstappen\nwins") == "Max Verstappen wins"
    assert sh.same_words("max VERSTAPPEN wins!", "Max Verstappen wins")
