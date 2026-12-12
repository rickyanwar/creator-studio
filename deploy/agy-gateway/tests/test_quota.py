"""Tests for quota.py — usage parsing and failure classification."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from quota import QuotaSnapshot, classify_failure, parse_usage


REAL_SAMPLE = (
    "Gemini Models\tWeekly Limit Remaining\t92%\t2026-12-15T05:11:32Z\n"
    "Gemini Models\tFive Hour Limit Remaining\t100%\t2026-12-10T08:50:40Z\n"
)


class TestParseUsage:
    def test_real_sample(self):
        now = 1796880000.0
        snap = parse_usage(REAL_SAMPLE, now=now)
        assert snap == QuotaSnapshot(
            five_hour_remaining_pct=100.0,
            five_hour_reset_epoch=datetime(2026, 12, 10, 8, 50, 40, tzinfo=timezone.utc).timestamp(),
            weekly_remaining_pct=92.0,
            weekly_reset_epoch=datetime(2026, 12, 15, 5, 11, 32, tzinfo=timezone.utc).timestamp(),
            fetched_at=now,
        )

    def test_multiple_groups_lowest_wins_with_matching_reset(self):
        text = (
            "Group A\tWeekly Limit Remaining\t80%\t2026-12-15T05:00:00Z\n"
            "Group B\tWeekly Limit Remaining\t35.5%\t2026-12-16T10:00:00Z\n"
            "Group C\tWeekly Limit Remaining\t60%\t2026-12-17T12:00:00Z\n"
            "Group A\tFive Hour Limit Remaining\t20%\t2026-12-10T07:00:00Z\n"
            "Group B\tFive Hour Limit Remaining\t90%\t2026-12-10T09:00:00Z\n"
        )
        snap = parse_usage(text, now=1000.0)
        assert snap is not None
        assert snap.weekly_remaining_pct == 35.5
        assert snap.weekly_reset_epoch == datetime(2026, 12, 16, 10, 0, 0, tzinfo=timezone.utc).timestamp()
        assert snap.five_hour_remaining_pct == 20.0
        assert snap.five_hour_reset_epoch == datetime(2026, 12, 10, 7, 0, 0, tzinfo=timezone.utc).timestamp()
        assert snap.fetched_at == 1000.0

    def test_case_insensitive_and_partial(self):
        text = "claude models\tfive hour limit\t45%\t2026-12-10T08:00:00Z\n"
        snap = parse_usage(text, now=500.0)
        assert snap is not None
        assert snap.five_hour_remaining_pct == 45.0
        assert snap.weekly_remaining_pct is None
        assert snap.weekly_reset_epoch is None

    def test_garbage_returns_none(self):
        for bad in ("", "   \n\n", "hello world\nno quota here", "Weekly Limit\tnotapct\tbadtime", None):
            assert parse_usage(bad, now=123.0) is None  # type: ignore[arg-type]


class TestClassifyFailure:
    @pytest.mark.parametrize(
        "marker",
        [
            "403 Forbidden",
            "HTTP 403 Forbidden",
            "Account SUSPENDED by policy",
            "Account disabled",
            "Your account has been disabled",
            "Violation of Terms of Service",
            "violated guidelines",
            "Your account has been terminated",
            "User is not eligible for this feature",
            "Your account is not eligible",
        ],
    )
    def test_banned_markers(self, marker: str):
        assert classify_failure(1, "", marker) == "banned"
        assert classify_failure(1, marker, "") == "banned"

    @pytest.mark.parametrize(
        "marker",
        [
            "You have exhausted your quota",
            "You have exhausted your quota for today",
            "quota exhausted",
            "insufficient_quota",
            "insufficient quota",
            "Daily quota reached",
            "Daily quota exceeded",
            "Weekly quota reached",
            "Weekly quota exhausted",
            "Five-hour quota exhausted",
            "five hour quota exceeded",
            "5-hour quota depleted",
            "Account quota exhausted",
            "Quota exceeded for today",
            "Your quota has been depleted",
        ],
    )
    def test_explicit_quota_markers(self, marker: str):
        assert classify_failure(1, "", marker) == "quota"
        assert classify_failure(1, marker, "") == "quota"

    @pytest.mark.parametrize(
        "marker",
        [
            "HTTP 429",
            "status: 429",
            "429 Too Many Requests",
            "RESOURCE_EXHAUSTED",
            "Rate limit reached",
            "Too many requests, slow down",
            "quota",
            "Quota exceeded",
            "Quota has been exceeded",
            "429 daily quota used: 25%",
            "429 daily quota limit is 100",
            "Quota exceeded for quota metric 'Generate Content API requests per minute' and limit 'GenerateContent request limit per minute for a region'",
            "Quota exceeded for quota metric 'Tokens per minute'",
            "Quota exceeded for quota metric 'Generate Content API requests per day'",
            "Requests per minute quota exceeded",
            "Tokens per second quota exhausted",
            "Per-minute quota reached",
            "Per-second rate limit exceeded",
            "RPM limit exceeded",
            "TPM quota reached",
        ],
    )
    def test_ambiguous_and_transient_rate_limit_markers(self, marker: str):
        assert classify_failure(1, "", marker) == "rate_limit"
        assert classify_failure(1, marker, "") == "rate_limit"

    def test_banned_takes_precedence_over_quota(self):
        assert classify_failure(1, "HTTP 403 Forbidden", "status: 429 quota") == "banned"
        assert (
            classify_failure(
                1,
                '{"status": "FAILED", "error": {"code": 429, "message": "You have exhausted your quota"}}',
                "Account disabled",
            )
            == "banned"
        )
        assert (
            classify_failure(
                1,
                '{"status": "FAILED", "code": 429, "error": {"message": "HTTP 403 Forbidden"}}',
                "",
            )
            == "banned"
        )

    def test_bare_structured_403_not_treated_as_banned(self):
        assert classify_failure(1, '{"status": "FAILED", "code": 403}', "") == "error"
        assert (
            classify_failure(
                1,
                '{"status": "FAILED", "error": {"code": 403, "message": "caller lacks permission"}}',
                "",
            )
            == "error"
        )
        assert (
            classify_failure(
                1,
                '{"status": "FAILED", "error": {"code": "403", "message": "permission denied"}}',
                "",
            )
            == "error"
        )

    def test_generic_error(self):
        assert classify_failure(1, "connection reset", "timeout") == "error"
        assert classify_failure(None, "", "unexpected failure") == "error"

    def test_disabled_in_json_success_not_classified_as_banned(self):
        stdout = '{"status": "SUCCESS", "response": "The button is disabled in CSS."}'
        assert classify_failure(0, stdout, "") == "error"

    def test_disabled_in_json_failure_is_classified(self):
        stdout = '{"status": "FAILED", "error": "account disabled"}'
        assert classify_failure(0, stdout, "") == "banned"

    def test_bare_disabled_and_uncontextual_digits_are_error(self):
        assert classify_failure(1, "Feature is disabled in config", "") == "error"
        assert classify_failure(1, "duration 1.403s, tokens 4290, id 403", "") == "error"

    def test_json_stdout_ignores_usage_ids_durations_and_keys(self):
        stdout = (
            '{"status": "FAILED", '
            '"conversation_id": "conv-429-403", '
            '"duration_seconds": 1.403, '
            '"usage": {"input_tokens": 403, "output_tokens": 429}, '
            '"quota_remaining": 0, '
            '"error": "upstream gateway error"}'
        )
        assert classify_failure(1, stdout, "") == "error"

    def test_json_stdout_inspects_nested_error_fields(self):
        banned_stdout = (
            '{"status": "FAILED", '
            '"error": {"status": "PERMISSION_DENIED", "message": "HTTP 403 Forbidden"}}'
        )
        assert classify_failure(1, banned_stdout, "") == "banned"

        rate_limit_stdout = (
            '{"status": "FAILED", '
            '"error": {"status": "RESOURCE_EXHAUSTED", "message": "slow down"}}'
        )
        assert classify_failure(1, rate_limit_stdout, "") == "rate_limit"

        quota_stdout = (
            '{"status": "FAILED", '
            '"error": {"status": "RESOURCE_EXHAUSTED", "message": "Quota exceeded for today"}}'
        )
        assert classify_failure(1, quota_stdout, "") == "quota"

    def test_json_stdout_exact_insufficient_quota_code_and_transient_precedence(self):
        assert (
            classify_failure(1, '{"status": "FAILED", "code": "insufficient_quota"}', "")
            == "quota"
        )
        assert (
            classify_failure(
                1,
                '{"status": "FAILED", "error": {"code": "insufficient_quota", "message": "upstream failure"}}',
                "",
            )
            == "quota"
        )
        assert (
            classify_failure(
                1,
                '{"status": "FAILED", "error": {"code": "insufficient_quota", "message": "Quota exceeded for quota metric \'Requests per minute\'"}}',
                "",
            )
            == "rate_limit"
        )
        # Non-exact code values (e.g. prefix/suffix or arbitrary field) do not match
        assert (
            classify_failure(
                1,
                '{"status": "FAILED", "code": "insufficient_quota_info"}',
                "",
            )
            == "error"
        )

    @pytest.mark.parametrize(
        "stdout",
        [
            '{"status": "FAILED", "code": 429, "message": "upstream failure"}',
            '{"status": "FAILED", "code": "429", "message": "upstream failure"}',
            '{"status": 429}',
            '{"status": "429"}',
            '{"status": "FAILED", "status_code": 429}',
            '{"status": "FAILED", "http_status": "429"}',
            '{"status": "FAILED", "error": {"code": 429, "message": "upstream failure"}}',
            '{"status": "FAILED", "error": {"code": "429", "message": "Quota exceeded"}}',
            '{"status": "FAILED", "error": {"error": {"code": 429}}}',
            '{"status": "FAILED", "detail": {"code": "429"}}',
            '{"status": "FAILED", "error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "Quota exceeded for quota metric \'Generate Content API requests per minute\'"}}',
        ],
    )
    def test_json_stdout_detects_structured_429_and_metric_throttle_as_rate_limit(self, stdout: str):
        assert classify_failure(1, stdout, "") == "rate_limit"

    def test_json_stdout_ignores_success_response_and_arbitrary_fields(self):
        success_with_code = (
            '{"status": "SUCCESS", "code": 429, '
            '"response": "You have exhausted your quota"}'
        )
        assert classify_failure(0, success_with_code, "") == "error"

        success_nonzero_exit = (
            '{"status": "SUCCESS", '
            '"response": "HTTP 429 code 429 Quota exceeded You have exhausted your quota"}'
        )
        assert classify_failure(1, success_nonzero_exit, "") == "error"

        arbitrary_fields = (
            '{"status": "FAILED", '
            '"id": 429, '
            '"tokens": 429, '
            '"code": true, '
            '"metadata": {"code": 429, "status": "429"}, '
            '"usage": {"input_tokens": 403, "output_tokens": 429}, '
            '"quota_remaining": 0, '
            '"error": {"code": 4290, "message": "upstream gateway error"}}'
        )
        assert classify_failure(1, arbitrary_fields, "") == "error"
