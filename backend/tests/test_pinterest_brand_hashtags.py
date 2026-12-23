"""Tests for brand hashtags extracted from Must Include and merged into Pinterest captions."""

from app.services.fanpage_caption import CaptionSettings, brand_hashtags, caption_hashtags, merge_hashtags


def test_brand_hashtags_extracts_hash_entries_and_dedupes():
    cs = CaptionSettings(must_include=["#F1History", " #F1Legends ", "Senna", "#", "#f1history"])
    assert brand_hashtags(cs) == ["#F1History", "#F1Legends"]


def test_merge_hashtags_preserves_order_and_drops_case_insensitive_dupes():
    assert (
        merge_hashtags(["#F1History", "#F1Legends"], "#F1 #f1legends #AlainProst")
        == "#F1History #F1Legends #F1 #AlainProst"
    )


def test_merge_hashtags_empty_returns_empty_string():
    assert merge_hashtags([], "") == ""


def test_brand_hashtags_come_last():
    assert (
        caption_hashtags(["#F1History", "#F1Legends"], "#F1 #AlainProst #McLarenHonda")
        == "#F1 #AlainProst #McLarenHonda #F1History #F1Legends"
    )
    assert (
        caption_hashtags(["#F1History", "#F1Legends"], "#f1history #F1")
        == "#F1 #F1History #F1Legends"
    )
    assert caption_hashtags(["#F1History", "#F1Legends"], "") == "#F1History #F1Legends"
    assert caption_hashtags([], "#F1 #Senna") == "#F1 #Senna"
