"""Unit tests for Facebook photo source logic (S8 quote truncation detection).

pytest -q backend/tests/test_facebook_photo_source.py
"""

import pytest
from app.services.facebook_photo_source import is_incomplete_quote

class TestIsIncompleteQuote:
    def test_example_vasseur(self):
        # job 9595: ends with a connector ("what") and no punctuation
        assert is_incomplete_quote("…everybody knows, everywhere, but what") is True

    def test_example_leclerc(self):
        # job 9582: ends with a connector ("but") and no punctuation
        assert is_incomplete_quote("…something I wasn't supposed to say, but") is True
        
    def test_normal_full_sentence(self):
        # Full sentence ending with punctuation
        assert is_incomplete_quote("This is a complete and good sentence.") is False
        assert is_incomplete_quote("What a great race!") is False
        assert is_incomplete_quote("Did he win?") is False

    def test_ellipsis_endings(self):
        # "…" ellipsis endings produced by _fit_quote are complete (not ending on connector)
        assert is_incomplete_quote("This is a long sentence that got truncated…") is False
        
    def test_ellipsis_on_connector(self):
        # If the ellipsis follows a connector, it should be considered incomplete
        assert is_incomplete_quote("He was going to win but…") is True
        
    def test_missing_terminal_punctuation(self):
        # Missing terminal punctuation alone must NOT make it incomplete
        assert is_incomplete_quote("Different race weekend, same s***") is False
        assert is_incomplete_quote("We just have to keep pushing") is False

    def test_trailing_punctuation(self):
        # Ends with a trailing comma/dash/colon/semicolon -> incomplete
        assert is_incomplete_quote("He was pushing,") is True
        assert is_incomplete_quote("They won the race -") is True
        assert is_incomplete_quote("It is because:") is True
        assert is_incomplete_quote("It is because;") is True
        
    def test_quotes(self):
        # Ends with a quote mark
        assert is_incomplete_quote('He said "hello"') is False 
        assert is_incomplete_quote('He said "hello."') is False

    def test_indonesian_connectors(self):
        assert is_incomplete_quote("Balapan yang sangat seru tapi") is True
        assert is_incomplete_quote("Dia menang karena") is True
from unittest.mock import MagicMock, patch
from app.services.facebook_photo_source import build_idea_from_candidate, FacebookPhotoCandidate, _DownloadedPhoto

class TestBuildIdeaSkips:
    @patch("app.services.facebook_photo_source._download_photo")
    @patch("app.services.facebook_content_classifier.classify_facebook_photo")
    @patch("app.services.facebook_photo_source._record_seen")
    @patch("app.services.facebook_photo_source._seen_fbids", return_value=set())
    def test_skips_when_raw_quote_incomplete(self, mock_seen, mock_record, mock_classify, mock_download):
        mock_db = MagicMock()
        mock_fanpage = MagicMock()
        
        # Candidate with alt_text that seems complete
        candidate = FacebookPhotoCandidate(
            fbid="123", image_url="http://x.jpg", alt_text="May be an image of 1 person and text that says 'This is complete'"
        )
        
        mock_item = MagicMock()
        mock_item.local_path = "/tmp/fake.jpg"
        mock_download.return_value = mock_item
        
        mock_record.return_value = MagicMock() # gi
        
        with patch("pathlib.Path.read_bytes", return_value=b"fake"):
            with patch("pathlib.Path.unlink"):
                mock_classify.return_value = {
                    "type": "quote",
                    "quote": "He was going to win but",  # Incomplete!
                    "speaker": "Driver",
                    "on_topic": True
                }
                
                idea = build_idea_from_candidate(mock_db, mock_fanpage, candidate, source_id=1)
                
                # Should skip unconditionally when raw quote is incomplete
                assert idea is None
                mock_record.assert_called_once()


def test_localize_title_keeps_the_source_headline(monkeypatch):
    """News photos keep the source headline word for word, only highlight marks are added (owner 2026-12-18)."""
    from types import SimpleNamespace

    from app.services import facebook_photo_source as svc

    prompts = []

    def fake_caption(prompt):
        prompts.append(prompt)
        return '{"source_language": "en", "headline": "**Hamilton** wants **Horner at Ferrari**"}', "test"

    monkeypatch.setattr("app.services.ai_caption.generate_caption", fake_caption)
    fanpage = SimpleNamespace(name="Sector One", mode2_title_max_chars=80, caption_language="en", mode2_caption_language="en")

    assert svc._localize_title("news", "Hamilton wants Horner at Ferrari", fanpage) == "**Hamilton** wants **Horner at Ferrari**"
    assert 'HEADLINE: "Hamilton wants Horner at Ferrari"' in prompts[0]
    assert "Sector One" in prompts[0]


_VIEWER_URL = "https://scontent.example.fbcdn.net/full.jpg?stp=dst-jpg_tt6&oh=sig"


def _compact_grid_html(fbid: str = "101") -> str:
    import json

    payload = [
        {
            "__typename": "TimelineAppCollectionPhotosRenderer",
            "collection": {
                "pageItems": {
                    "edges": [
                        {
                            "node": {
                                "node": {
                                    "__typename": "Photo",
                                    "id": fbid,
                                    "accessibility_caption": "Driver shot",
                                    "viewer_image": {"uri": _VIEWER_URL, "width": 1080, "height": 1920},
                                }
                            }
                        }
                    ]
                }
            },
        }
    ]
    return f'<html><body><pre id="studio-compact-reader-result">{json.dumps({"payload": payload})}</pre></body></html>'


def _walled_grid_html() -> str:
    return '<html><body><pre id="studio-compact-reader-result">{"error":"Expected public Facebook payload not available"}</pre></body></html>'


def _grid_http_status_error(status_code: int):
    import httpx

    req = httpx.Request("POST", "http://r")
    return httpx.HTTPStatusError("x", request=req, response=httpx.Response(status_code, request=req))


def test_fetch_photo_candidates_retries_walled_envelope_and_succeeds(monkeypatch):
    from app.services import facebook_photo_source as svc

    fetch = MagicMock(side_effect=[_walled_grid_html(), _walled_grid_html(), _compact_grid_html("101")])
    monkeypatch.setattr("app.services.image_downloader._9router_fetch", fetch)

    candidates = svc.fetch_photo_candidates("gpfansglobal", limit=5)
    assert candidates == [
        FacebookPhotoCandidate(fbid="101", image_url=_VIEWER_URL, alt_text="Driver shot", viewer_size=(1080, 1920))
    ]
    assert fetch.call_count == 3


def test_fetch_photo_candidates_retries_422_and_succeeds(monkeypatch):
    from app.services import facebook_photo_source as svc

    fetch = MagicMock(side_effect=[_grid_http_status_error(422), _compact_grid_html("102")])
    monkeypatch.setattr("app.services.image_downloader._9router_fetch", fetch)

    candidates = svc.fetch_photo_candidates("gpfansglobal", limit=5)
    assert candidates == [
        FacebookPhotoCandidate(fbid="102", image_url=_VIEWER_URL, alt_text="Driver shot", viewer_size=(1080, 1920))
    ]
    assert fetch.call_count == 2


def test_fetch_photo_candidates_all_422_returns_empty_after_five_attempts(monkeypatch):
    from app.services import facebook_photo_source as svc

    fetch = MagicMock(side_effect=_grid_http_status_error(422))
    monkeypatch.setattr("app.services.image_downloader._9router_fetch", fetch)

    assert svc.fetch_photo_candidates("gpfansglobal", limit=5) == []
    assert svc._FETCH_ATTEMPTS == 5
    assert fetch.call_count == svc._FETCH_ATTEMPTS


def test_fetch_photo_candidates_500_propagates_without_retry(monkeypatch):
    import httpx
    from app.services import facebook_photo_source as svc

    fetch = MagicMock(side_effect=_grid_http_status_error(500))
    monkeypatch.setattr("app.services.image_downloader._9router_fetch", fetch)

    with pytest.raises(httpx.HTTPStatusError):
        svc.fetch_photo_candidates("gpfansglobal", limit=5)
    assert fetch.call_count == 1
