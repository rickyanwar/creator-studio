"""Tests for runner.py."""

from __future__ import annotations

import json
import logging
import subprocess
from types import SimpleNamespace

import pytest

import runner
from translate import AgyJob


def _cfg():
    return SimpleNamespace(
        agy_bin="/usr/local/bin/agy",
        model="gemini-4-hydrogen-low",
        timeout_s=45,
    )


def _stub_quota(monkeypatch, classify_fn):
    stub = SimpleNamespace(classify_failure=classify_fn)
    monkeypatch.setattr(runner, "quota", stub)


def test_run_agy_success_and_command_flags(monkeypatch, tmp_path):
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        payload = {
            "conversation_id": "abc",
            "status": "SUCCESS",
            "response": "  Hello world!\n",
            "duration_seconds": 3.19,
            "num_turns": 1,
            "usage": {
                "input_tokens": 11115,
                "output_tokens": 92,
                "thinking_tokens": 52,
                "cache_read_tokens": 0,
                "total_tokens": 11207,
            },
        }
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    cfg = _cfg()
    home = str(tmp_path / "acct-home")
    job = AgyJob(prompt="Say hello", image_files=[], wants_json=False)

    res = runner.run_agy(job, tmp_path, cfg, home)

    assert res.ok is True
    assert res.text == "Hello world!"
    assert res.outcome == "ok"
    assert res.input_tokens == 11115
    assert res.output_tokens == 92
    assert res.duration_s == 3.19
    assert res.error_text == ""

    assert captured["cmd"] == [
        "/usr/local/bin/agy",
        "-p",
        "Say hello",
        "--model",
        "gemini-4-hydrogen-low",
        "--output-format",
        "json",
        "--print-timeout",
        "45s",
        "--disable-slash-commands",
    ]
    assert "--dangerously-skip-permissions" not in captured["cmd"]
    assert captured["kwargs"].get("shell") is not True
    assert captured["kwargs"]["cwd"] == str(tmp_path)
    assert captured["kwargs"]["env"]["HOME"] == home
    assert captured["kwargs"]["timeout"] == 60


def test_run_agy_strips_json_fences_when_wants_json(monkeypatch, tmp_path):
    payload = {
        "status": "SUCCESS",
        "response": '```json\n{"answer": 42}\n```\n',
        "duration_seconds": 1.2,
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr=""),
    )

    job = AgyJob(prompt="Return JSON", image_files=[], wants_json=True)
    res = runner.run_agy(job, tmp_path, _cfg(), str(tmp_path / "h1"))

    assert res.ok is True
    assert res.text == '{"answer": 42}'


def test_run_agy_non_success_status_classified(monkeypatch, tmp_path):
    calls = []

    def fake_classify(code, stdout, stderr):
        calls.append((code, stdout, stderr))
        return "quota"

    _stub_quota(monkeypatch, fake_classify)
    payload = {"status": "ERROR", "response": "", "duration_seconds": 0.5}
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(
            cmd, 1, stdout=json.dumps(payload), stderr="429 resource_exhausted"
        ),
    )

    job = AgyJob(prompt="hi", image_files=[], wants_json=False)
    res = runner.run_agy(job, tmp_path, _cfg(), str(tmp_path / "h1"))

    assert res.ok is False
    assert res.outcome == "quota"
    assert "429 resource_exhausted" in res.error_text
    assert len(calls) == 1
    assert calls[0][0] == 1


@pytest.mark.parametrize(
    ("stderr_text", "expected_outcome"),
    [
        ("HTTP 429 RESOURCE_EXHAUSTED: slow down", "rate_limit"),
        ("429 Too Many Requests", "rate_limit"),
        ("You have exhausted your quota for today", "quota"),
        ("insufficient_quota", "quota"),
    ],
)
def test_run_agy_distinguishes_ambiguous_rate_limit_from_explicit_quota(
    monkeypatch, tmp_path, stderr_text, expected_outcome
):
    import subprocess
    payload = {"status": "ERROR", "response": "", "duration_seconds": 0.2}
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(
            cmd, 1, stdout=json.dumps(payload), stderr=stderr_text
        ),
    )
    res = runner.run_agy(
        AgyJob(prompt="hi", image_files=[], wants_json=False),
        tmp_path,
        _cfg(),
        str(tmp_path / "h1"),
    )
    assert res.ok is False
    assert res.outcome == expected_outcome


def test_run_agy_timeout(monkeypatch, tmp_path):
    def fake_run(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=60, output=b"", stderr=b"hung")

    monkeypatch.setattr(subprocess, "run", fake_run)
    job = AgyJob(prompt="hi", image_files=[], wants_json=False)
    res = runner.run_agy(job, tmp_path, _cfg(), str(tmp_path / "h1"))

    assert res.ok is False
    assert res.outcome == "timeout"
    assert "hung" in res.error_text


def test_run_agy_truncates_error_text_to_last_500_chars(monkeypatch, tmp_path):
    _stub_quota(monkeypatch, lambda c, out, err: "error")
    long_err = ("A" * 700) + ("Z" * 100)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 2, stdout="", stderr=long_err),
    )

    job = AgyJob(prompt="hi", image_files=[], wants_json=False)
    res = runner.run_agy(job, tmp_path, _cfg(), str(tmp_path / "h1"))

    assert res.ok is False
    assert res.outcome == "error"
    assert len(res.error_text) == 500
    assert res.error_text.endswith("Z" * 100)


def test_fetch_usage_and_clean_conversations(monkeypatch, tmp_path):
    seen = []

    def fake_run(cmd, **kw):
        seen.append((cmd, kw))
        if cmd[1] == "usage":
            return subprocess.CompletedProcess(cmd, 0, stdout="Weekly\t90%\n", stderr="")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="clean failed")

    monkeypatch.setattr(subprocess, "run", fake_run)
    cfg = _cfg()
    home = str(tmp_path / "acct2")

    assert runner.fetch_usage(cfg, home) == "Weekly\t90%\n"
    runner.clean_conversations(cfg, home)  # must not raise on exit code 1

    assert seen[0][0] == ["/usr/local/bin/agy", "usage"]
    assert seen[0][1]["timeout"] == 60
    assert seen[0][1]["env"]["HOME"] == home
    assert seen[1][0] == [
        "/usr/local/bin/agy",
        "conversations",
        "clean",
        "--older-than",
        "1h",
        "--yes",
    ]
    assert seen[1][1]["timeout"] == 120
    assert seen[1][1]["env"]["HOME"] == home


def test_fetch_usage_failure_returns_empty_and_clean_never_raises(monkeypatch, tmp_path):
    def fake_run(cmd, **kw):
        raise OSError("missing binary")

    monkeypatch.setattr(subprocess, "run", fake_run)
    cfg = _cfg()
    home = str(tmp_path / "acct3")

    assert runner.fetch_usage(cfg, home) == ""
    runner.clean_conversations(cfg, home)


def test_build_env_strips_all_agy_keys_and_sets_home(monkeypatch, tmp_path):
    monkeypatch.setenv("AGY_GW_ALLOWED_KEYS", "sk-secret-key-999999")
    monkeypatch.setenv("AGY_MODEL", "gemini-4-hydrogen-low")
    monkeypatch.setenv("AGY_CUSTOM_FLAG", "1")
    monkeypatch.setenv("KEEP_OTHER_VAR", "keep-me")
    home = str(tmp_path / "acct-home")

    env = runner._build_env(home)

    assert env["HOME"] == home
    assert env["KEEP_OTHER_VAR"] == "keep-me"
    assert not any(k.startswith("AGY_") for k in env)


def test_redact_replaces_keys_and_bearer_tokens():
    assert runner.redact(None) == ""
    assert runner.redact("") == ""
    raw = "auth Bearer top-secret-token-123 failed with key sk-proj-AbCdEf123_45 and ok text"
    out = runner.redact(raw)
    assert out == "auth <redacted> failed with key <redacted> and ok text"
    assert "top-secret-token-123" not in out
    assert "sk-proj-AbCdEf123_45" not in out
    # Short sk- tokens (<6 suffix chars) and plain prose stay untouched.
    assert runner.redact("sk-12345 is short; the bearer only") == "sk-12345 is short; the bearer only"


def test_runner_redacts_error_text_and_logs(monkeypatch, tmp_path, caplog):
    _stub_quota(monkeypatch, lambda c, out, err: "error")

    def fake_run_fail(cmd, **kw):
        return subprocess.CompletedProcess(
            cmd,
            1,
            stdout="Authorization: Bearer secret-bearer-val",
            stderr="upstream key sk-abcDEF123456 failed",
        )

    monkeypatch.setattr(subprocess, "run", fake_run_fail)
    job = AgyJob(prompt="hi", image_files=[], wants_json=False)
    res = runner.run_agy(job, tmp_path, _cfg(), str(tmp_path / "h1"))

    assert res.ok is False
    assert "secret-bearer-val" not in res.error_text
    assert "sk-abcDEF123456" not in res.error_text
    assert "<redacted>" in res.error_text

    def fake_maint_fail(cmd, **kw):
        if cmd[1] == "usage":
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="failed with Bearer usage-secret sk-usageKey999"
            )
        return subprocess.CompletedProcess(
            cmd, 1, stdout="clean failed sk-cleanKey888", stderr=""
        )

    monkeypatch.setattr(subprocess, "run", fake_maint_fail)
    with caplog.at_level(logging.WARNING):
        assert runner.fetch_usage(_cfg(), str(tmp_path / "h1")) == ""
        runner.clean_conversations(_cfg(), str(tmp_path / "h1"))

    assert "usage-secret" not in caplog.text
    assert "sk-usageKey999" not in caplog.text
    assert "sk-cleanKey888" not in caplog.text
    assert "<redacted>" in caplog.text

    def fake_maint_raise(cmd, **kw):
        raise OSError("failed with Bearer exc-secret sk-excKey777")

    monkeypatch.setattr(subprocess, "run", fake_maint_raise)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert runner.fetch_usage(_cfg(), str(tmp_path / "h1")) == ""
        runner.clean_conversations(_cfg(), str(tmp_path / "h1"))

    assert "exc-secret" not in caplog.text
    assert "sk-excKey777" not in caplog.text
    assert "<redacted>" in caplog.text
