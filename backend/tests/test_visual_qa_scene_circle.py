import pytest
from unittest.mock import mock_open, patch

from app.services.visual_qa import check_generated, evaluate


_SCENE_INSET_LINE = (
    '- "identity_inset": bool or null (does the circle in the generated image show the same scene as the INSET '
    "reference: the same people and the same objects in the same places? Judge the whole scene, not one face. "
    "An arm, sleeve or ring piece at the rim that was removed, and a small part covered by the main person, are fine. "
    "Answer false when a person was replaced or their face became another person, or when an object, a held photo "
    "or a person of the scene is missing or was added. null only when the generated image has no circle)"
)

_REAL_INSET_LINE = (
    '- "identity_inset": bool or null (if there is a real person inset, are they the exact same real person as in '
    "the INSET reference? null if no inset)"
)


@pytest.fixture(autouse=True)
def no_sleep_on_retry(monkeypatch):
    monkeypatch.setattr("app.services.vision_retry.time.sleep", lambda s: None)


@patch("app.services.visual_qa._vision_chat")
@patch("app.services.visual_qa._vision_datauri", return_value="data:image/png;base64,xxx")
@patch("builtins.open", new_callable=mock_open, read_data=b"img")
def test_check_generated_scene_prompt_text(mock_file, mock_uri, mock_chat):
    mock_chat.return_value = '{"identity_hero": true, "identity_inset": true, "source_branding_visible": false}'

    res = check_generated(
        b"gen",
        layout="inset",
        hero_ref_path="hero.jpg",
        inset_ref_paths=("/tmp/c2l_circle.png",),
        inset_modes=("scene",),
        source_branding=("@f1",),
    )

    assert res.passed is True
    prompt_text = mock_chat.call_args.args[0][-1]["text"]
    expected_prompt = f"""
Return STRICT JSON ONLY, no markdown formatting. The JSON must have these exact keys:
- "identity_hero": bool (is the main person/subject the exact same real person as in the HERO reference?)
{_SCENE_INSET_LINE}
- "source_branding_visible": bool (Does the image contain the source account's logo/watermark/branding, e.g. @f1, or any other watermark/overlay?)

{{
    "identity_hero": true,
    "identity_inset": null,
    "source_branding_visible": false
}}
"""
    assert prompt_text == expected_prompt
    assert _REAL_INSET_LINE not in prompt_text


@pytest.mark.parametrize("inset_modes,extra_line", [
    (("real",), ""),
    (("asset",), '\n- "inset_shows_hero": bool (does the inset image show the hero person?)'),
])
@patch("app.services.visual_qa._vision_chat")
@patch("app.services.visual_qa._vision_datauri", return_value="data:image/png;base64,xxx")
@patch("builtins.open", new_callable=mock_open, read_data=b"img")
def test_check_generated_real_and_non_scene_prompt_unchanged(mock_file, mock_uri, mock_chat, inset_modes, extra_line):
    mock_chat.return_value = '{"identity_hero": true, "identity_inset": true, "source_branding_visible": false}'

    res = check_generated(
        b"gen",
        layout="inset",
        hero_ref_path="hero.jpg",
        inset_ref_paths=("inset.jpg",),
        inset_modes=inset_modes,
        source_branding=("@f1",),
    )

    assert res.passed is True
    prompt_text = mock_chat.call_args.args[0][-1]["text"]
    expected_prompt = f"""
Return STRICT JSON ONLY, no markdown formatting. The JSON must have these exact keys:
- "identity_hero": bool (is the main person/subject the exact same real person as in the HERO reference?)
{_REAL_INSET_LINE}{extra_line}
- "source_branding_visible": bool (Does the image contain the source account's logo/watermark/branding, e.g. @f1, or any other watermark/overlay?)

{{
    "identity_hero": true,
    "identity_inset": null,
    "source_branding_visible": false
}}
"""
    assert prompt_text == expected_prompt


@pytest.mark.parametrize("identity_inset,expected", [
    (False, (False, ("identity_changed",))),
    (True, (True, ())),
    (None, (True, ())),
])
def test_evaluate_scene_mode(identity_inset, expected):
    qa_dict = {
        "identity_hero": True,
        "identity_inset": identity_inset,
        "source_branding_visible": False,
    }
    assert evaluate(qa_dict, "inset", None, inset_modes=("scene",)) == expected


@patch("app.services.visual_qa._vision_chat")
@patch("app.services.visual_qa._vision_datauri", return_value="data:image/png;base64,xxx")
@patch("builtins.open", new_callable=mock_open, read_data=b"img")
def test_check_generated_scene_fails_closed(mock_file, mock_uri, mock_chat):
    mock_chat.return_value = '{"identity_hero": true, "identity_inset": false, "source_branding_visible": false}'
    res_false = check_generated(
        b"gen",
        layout="inset",
        hero_ref_path="hero.jpg",
        inset_ref_paths=("/tmp/c2l_circle.png",),
        inset_modes=("scene",),
    )
    assert res_false.passed is False
    assert res_false.problems == ("identity_changed",)

    mock_chat.side_effect = RuntimeError("vision down")
    res_err = check_generated(
        b"gen",
        layout="inset",
        hero_ref_path="hero.jpg",
        inset_ref_paths=("/tmp/c2l_circle.png",),
        inset_modes=("scene",),
    )
    assert res_err.passed is False
    assert res_err.problems == ("qa_unavailable",)
