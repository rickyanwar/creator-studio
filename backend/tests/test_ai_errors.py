"""Tests for ai_errors classification."""

import pytest

from app.services.ai_errors import VisionAccountError, is_account_error


class FakeHttpError(Exception):
    def __init__(self, message: str, status_code: int):
        super().__init__(message)
        self.status_code = status_code


def test_vision_account_error_is_runtime_error():
    err = VisionAccountError("account banned")
    assert isinstance(err, RuntimeError)


@pytest.mark.parametrize(
    "exc_or_text,status_code",
    [
        ("This feature has been disabled in this account due to Terms of Service violation", 403),
        ("User error: disabled in this account", None),
        ("RESOURCE HAS BEEN EXHAUSTED for project 123", 429),
        ("resource has been exhausted", None),
        ("permission_denied: not allowed", None),
        ("token expired and refresh failed", None),
        ("503 Server Error: [403] Forbidden from upstream", 503),
        (FakeHttpError("Unauthorized", 401), None),
        ("Unauthorized", 401),
        ("Forbidden", 403),
        ("Too Many Requests", 429),
        (FakeHttpError("Rate limited", 429), None),
    ],
)
def test_is_account_error_true(exc_or_text, status_code):
    assert is_account_error(exc_or_text, status_code) is True


@pytest.mark.parametrize(
    "exc_or_text,status_code",
    [
        ("No capacity available for model gemini-3.8-flash-medium", 503),
        ("Request timed out.", None),
        ("Request timed out.", 504),
        ("", None),
        ("   ", None),
        (None, None),
        (Exception("Connection reset by peer"), None),
        ("Internal server error", 500),
    ],
)
def test_is_account_error_false(exc_or_text, status_code):
    assert is_account_error(exc_or_text, status_code) is False
