"""Tests for translate.py."""

from __future__ import annotations

import base64
from types import SimpleNamespace

import pytest

import translate


def _cfg(**overrides):
    defaults = {
        "max_images": 6,
        "forward_models": ("cx/gpt-6-luna", "special-model"),
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _b64_uri(mime: str, payload: bytes = b"fake-img-bytes") -> str:
    return f"data:image/{mime};base64,{base64.b64encode(payload).decode('ascii')}"


def test_is_eligible_accepts_basic_text_and_data_images():
    body = {
        "model": "ag/gemini-3.8-flash",
        "messages": [
            {"role": "system", "content": "You are terse."},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Inspect this"},
                    {"type": "image_url", "image_url": {"url": _b64_uri("jpeg")}},
                ],
            },
        ],
    }
    ok, reason = translate.is_eligible(body, _cfg())
    assert ok is True
    assert reason == "ok"


@pytest.mark.parametrize(
    ("patch", "expected_reason"),
    [
        ({"stream": True}, "stream"),
        ({"tools": [{"type": "function", "function": {"name": "f"}}]}, "tools"),
        ({"functions": [{"name": "f"}]}, "functions"),
        ({"tool_choice": "auto"}, "tool_choice"),
        ({"n": 2}, "n"),
        ({"n": 0}, "n"),
        ({"n": True}, "n"),
        ({"model": "gpt-image-1"}, "image_model"),
        ({"model": "gemini-2.5-flash-IMAGE"}, "image_model"),
        ({"model": "cx/gpt-6-luna"}, "forward_model"),
        ({"messages": []}, "no_messages"),
        ({"messages": None}, "no_messages"),
        (
            {
                "messages": [
                    {"role": "user", "content": [{"type": "input_audio", "data": "..."}]}
                ]
            },
            "unsupported_part_type",
        ),
        (
            {
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "image_url", "image_url": {"url": "https://example.com/a.jpg"}}
                        ],
                    }
                ]
            },
            "non_data_image_url",
        ),
        (
            {
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "image_url", "image_url": {"url": _b64_uri("svg+xml")}}
                        ],
                    }
                ]
            },
            "unsupported_image_type",
        ),
    ],
)
def test_is_eligible_rejections(patch, expected_reason):
    body = {
        "model": "ag/gemini-3.8-flash",
        "messages": [{"role": "user", "content": "Hello"}],
    }
    body.update(patch)
    ok, reason = translate.is_eligible(body, _cfg())
    assert ok is False
    assert reason == expected_reason


def test_is_eligible_allows_n_one_and_max_images_boundary():
    imgs = [
        {"type": "image_url", "image_url": {"url": _b64_uri("png")}}
        for _ in range(3)
    ]
    body = {"model": "flash", "n": 1, "messages": [{"role": "user", "content": imgs}]}
    assert translate.is_eligible(body, _cfg(max_images=3)) == (True, "ok")
    assert translate.is_eligible(body, _cfg(max_images=2)) == (False, "too_many_images")


def test_build_job_transcript_images_and_exact_rules(tmp_path):
    jpg_bytes = b"\xff\xd8\xff\xe0jpeg"
    png_bytes = b"\x89PNG\r\n\x1a\npng"
    webp_bytes = b"RIFFwebp"
    gif_bytes = b"GIF89agif"

    body = {
        "model": "flash",
        "messages": [
            {"role": "system", "content": "System instructions."},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Compare these two:"},
                    {"type": "image_url", "image_url": {"url": _b64_uri("jpeg", jpg_bytes)}},
                    {"type": "image_url", "image_url": {"url": _b64_uri("png", png_bytes)}},
                ],
            },
            {"role": "assistant", "content": "They differ."},
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": _b64_uri("webp", webp_bytes)}},
                    {"type": "image_url", "image_url": {"url": _b64_uri("gif", gif_bytes)}},
                    {"type": "text", "text": "What about these?"},
                ],
            },
        ],
    }

    job = translate.build_job(body, tmp_path)

    assert job.image_files == ["img_1.jpg", "img_2.png", "img_3.webp", "img_4.gif"]
    assert (tmp_path / "img_1.jpg").read_bytes() == jpg_bytes
    assert (tmp_path / "img_2.png").read_bytes() == png_bytes
    assert (tmp_path / "img_3.webp").read_bytes() == webp_bytes
    assert (tmp_path / "img_4.gif").read_bytes() == gif_bytes
    assert job.wants_json is False

    expected_prompt = """\
You are a stateless completion backend behind an API. The conversation below is the complete request.

Rules:
- Reply with only the assistant message that the conversation asks for. No preamble, no explanation, no sign-off.
- If the request asks for JSON, output only valid JSON, with no markdown fences.
- Use only the information in the conversation and the attached images. If something is not visible or not stated, say so as the request instructs; never guess names, numbers or facts.
- Do not create, edit or delete files. Do not run commands. The only files you may open are the image files listed below.
- Attached image files in the current folder, in the order they appear in the conversation: img_1.jpg, img_2.png, img_3.webp, img_4.gif. Open and look at every one of them before answering.

=== CONVERSATION ===
[SYSTEM]
System instructions.

[USER]
Compare these two:
(image: img_1.jpg)
(image: img_2.png)

[ASSISTANT]
They differ.

[USER]
(image: img_3.webp)
(image: img_4.gif)
What about these?
=== END OF CONVERSATION ===

Now write the assistant's reply."""
    assert job.prompt == expected_prompt


def test_build_job_no_images_template_line(tmp_path):
    body = {"messages": [{"role": "user", "content": "Say hi"}]}
    job = translate.build_job(body, tmp_path)
    assert job.image_files == []
    assert "- There are no attached images." in job.prompt
    assert "[USER]\nSay hi" in job.prompt


def test_build_job_offloads_long_prompt_to_request_md(tmp_path):
    big_text = "x" * 100_005
    body = {"messages": [{"role": "user", "content": big_text}]}
    job = translate.build_job(body, tmp_path)
    assert job.prompt == (
        "Read the file request.md in the current folder and follow it exactly. "
        "It is the complete request."
    )
    req_md = (tmp_path / "request.md").read_text(encoding="utf-8")
    assert big_text in req_md
    assert "=== CONVERSATION ===" in req_md


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            {"response_format": {"type": "json_object"}, "messages": [{"role": "user", "content": "hi"}]},
            True,
        ),
        (
            {"response_format": {"type": "json_schema"}, "messages": [{"role": "user", "content": "hi"}]},
            True,
        ),
        (
            {"messages": [{"role": "user", "content": "Please reply in JSON."}]},
            True,
        ),
        (
            {
                "messages": [
                    {"role": "system", "content": "Always answer in json."},
                    {"role": "user", "content": "Summarize"},
                ]
            },
            True,
        ),
        (
            {
                "messages": [
                    {"role": "user", "content": "Old JSON"},
                    {"role": "assistant", "content": "{}"},
                    {"role": "user", "content": "Now write plain prose for Jason"},
                ]
            },
            False,
        ),
        (
            {"messages": [{"role": "user", "content": "Use jsonl format"}]},
            False,
        ),
    ],
)
def test_build_job_wants_json_detection(tmp_path, body, expected):
    job = translate.build_job(body, tmp_path)
    assert job.wants_json is expected


def test_build_job_rejects_unsupported_image_mime(tmp_path):
    body = {
        "messages": [
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": _b64_uri("tiff")}}]}
        ]
    }
    with pytest.raises(ValueError, match="unsupported_image_type"):
        translate.build_job(body, tmp_path)


def test_build_job_offloads_multibyte_prompt_over_100k_utf8_bytes(tmp_path):
    # 40,000 emoji chars <= 100,000 chars, but 160,000 UTF-8 bytes > 100,000.
    multibyte_text = "\U0001f525" * 40_000
    assert len(multibyte_text) < translate.MAX_INLINE_PROMPT_CHARS
    assert len(multibyte_text.encode("utf-8")) > translate.MAX_INLINE_PROMPT_CHARS

    body = {"messages": [{"role": "user", "content": multibyte_text}]}
    job = translate.build_job(body, tmp_path)

    assert job.prompt == translate._OFFLOAD_PROMPT
    req_md = (tmp_path / "request.md").read_text(encoding="utf-8")
    assert multibyte_text in req_md


@pytest.mark.parametrize(
    "bad_url",
    [
        "data:image/png;base64,",
        "data:image/png;base64,   \n  ",
        "data:image/jpeg;base64,not!valid*base64",
        "data:image/webp;base64,abc",
    ],
)
def test_is_eligible_rejects_broken_or_empty_base64_image(bad_url):
    body = {
        "model": "ag/gemini-3.8-flash",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Inspect"},
                    {"type": "image_url", "image_url": {"url": bad_url}},
                ],
            }
        ],
    }
    ok, reason = translate.is_eligible(body, _cfg())
    assert ok is False
    assert reason == "bad_image"


def test_is_eligible_accepts_valid_base64_with_line_breaks():
    raw_b64 = base64.b64encode(b"fake-png-bytes").decode("ascii")
    wrapped_b64 = f"{raw_b64[:8]}\n{raw_b64[8:]}"
    body = {
        "model": "ag/gemini-3.8-flash",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{wrapped_b64}"}}
                ],
            }
        ],
    }
    assert translate.is_eligible(body, _cfg()) == (True, "ok")
