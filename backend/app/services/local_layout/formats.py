"""Image formats as data: one folder per format with a manifest and its prompts.

A new design package becomes a new folder in ``assets/image_formats``; code changes only
when it needs a layout kind that does not exist yet.
"""
from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import get_args

from app.services.local_layout.types import LayoutKind, VehicleKind

logger = logging.getLogger(__name__)

FORMATS_DIR = Path(__file__).resolve().parents[2] / "assets" / "image_formats"
KEY_RE = re.compile(r"^[a-z0-9_]{1,64}$")
_TOKEN_RE = re.compile(r"\{[^{}]*\}")
_VEHICLE_KINDS = ("vehicle", "single_vehicle")


def _is_pos_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _is_unit_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
        and 0.0 <= float(value) <= 1.0
    )


@dataclass(frozen=True)
class ImageFormat:
    key: str
    name: str
    description: str
    version: int
    sports: tuple[str, ...]
    canvas: tuple[int, int]
    request_size: str
    geometry: dict
    finish: dict
    layouts: tuple[LayoutKind, ...]
    prompts: dict
    vehicle_blocks: dict
    short_body_block: str = ""           # added when the person's photo ends far above the lower edge
    same_person_block: str = ""          # added when the circle shows the main person again
    source_circle_block: str = ""        # added when the circle was taken whole from the source post


def _read_prompt(folder: Path, name: object) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"invalid prompt file name: {name!r}")
    folder_dir = folder.resolve()
    path = (folder / name).resolve()
    if path == folder_dir or not path.is_relative_to(folder_dir) or not path.is_file():
        raise ValueError(f"prompt file outside or missing from format folder: {name}")
    return path.read_text(encoding="utf-8").strip()


def _validate_manifest(folder: Path, raw: object) -> tuple[str, tuple[int, int], dict, dict]:
    if not isinstance(raw, dict):
        raise ValueError("manifest must be a JSON object")
    key = raw["key"]
    if not isinstance(key, str) or key != folder.name or not KEY_RE.match(key):
        raise ValueError(f"key {key!r} does not match the folder name")
    raw_canvas = raw["canvas"]
    if not isinstance(raw_canvas, list) or len(raw_canvas) != 2 or not all(_is_pos_int(v) for v in raw_canvas):
        raise ValueError("canvas needs two positive integers")
    raw_prompts = raw["prompts"]
    if not isinstance(raw_prompts, dict) or not raw_prompts:
        raise ValueError("prompts must be a non-empty mapping")
    raw_blocks = raw.get("vehicle_blocks", {})
    if not isinstance(raw_blocks, dict):
        raise ValueError("vehicle_blocks must be a mapping")
    unknown = (set(raw_prompts) - set(get_args(LayoutKind))) | (set(raw_blocks) - set(get_args(VehicleKind)))
    if unknown:
        raise ValueError(f"unknown layout or vehicle kinds: {sorted(unknown)}")
    return key, (raw_canvas[0], raw_canvas[1]), raw_prompts, raw_blocks


def _validate_geometry(geometry: dict) -> None:
    inset_top = geometry.get("inset_top")  # optional: falls back to second_top
    if inset_top is not None and not _is_pos_int(inset_top):
        raise ValueError("geometry.inset_top must be a positive integer")
    source_margin = geometry.get("source_circle_margin")  # optional: falls back to circle_margin
    if source_margin is not None and not _is_pos_int(source_margin):
        raise ValueError("geometry.source_circle_margin must be a positive integer")
    source_overlap = geometry.get("source_circle_overlap")  # optional: falls back to circle_overlap
    if source_overlap is not None:
        if (
            not isinstance(source_overlap, (list, tuple))
            or len(source_overlap) != 2
            or not all(_is_unit_number(v) for v in source_overlap)
            or float(source_overlap[0]) > float(source_overlap[1])
        ):
            raise ValueError("geometry.source_circle_overlap must be two ascending numbers from 0 to 1")


def load_format(folder: Path) -> ImageFormat:
    """Read and validate one format folder. Raises ValueError/OSError/KeyError when it is not usable."""
    raw = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    key, canvas, raw_prompts, raw_blocks = _validate_manifest(folder, raw)
    name = raw["name"]
    request_size = raw["request_size"]
    description = raw.get("description", "")
    version = raw.get("version", 1)
    sports = raw.get("sports", ())
    geometry = raw["geometry"]
    finish = raw["finish"]
    if not isinstance(name, str) or not name.strip() or not isinstance(description, str):
        raise ValueError("name and description must be strings")
    if not isinstance(request_size, str) or not request_size.strip():
        raise ValueError("request_size must be a non-empty string")
    if not _is_pos_int(version):
        raise ValueError("version must be a positive integer")
    if not isinstance(sports, (list, tuple)) or not all(isinstance(s, str) for s in sports):
        raise ValueError("sports must be a list of strings")
    if not isinstance(geometry, dict) or not isinstance(finish, dict):
        raise ValueError("geometry and finish must be objects")
    _validate_geometry(geometry)
    return ImageFormat(
        key=key,
        name=name,
        description=description,
        version=version,
        sports=tuple(sports),
        canvas=canvas,
        request_size=request_size,
        geometry=dict(geometry),
        finish=dict(finish),
        layouts=tuple(raw_prompts),
        prompts={kind: _read_prompt(folder, fname) for kind, fname in raw_prompts.items()},
        vehicle_blocks={kind: _read_prompt(folder, fname) for kind, fname in raw_blocks.items()},
        short_body_block=_read_prompt(folder, raw["short_body_block"]) if "short_body_block" in raw else "",
        same_person_block=_read_prompt(folder, raw["same_person_block"]) if "same_person_block" in raw else "",
        source_circle_block=_read_prompt(folder, raw["source_circle_block"]) if "source_circle_block" in raw else "",
    )


def load_all(root: Path) -> dict[str, ImageFormat]:
    formats: dict[str, ImageFormat] = {}
    if not root.is_dir():
        return formats
    for manifest in sorted(root.glob("*/manifest.json")):
        try:
            fmt = load_format(manifest.parent)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logger.error("Image format %s is not usable: %s", manifest.parent.name, exc)
            continue
        formats[fmt.key] = fmt
    return formats


@lru_cache(maxsize=1)
def _formats() -> dict[str, ImageFormat]:
    return load_all(FORMATS_DIR)


def list_formats() -> tuple[ImageFormat, ...]:
    return tuple(_formats().values())


def get_format(key: str) -> ImageFormat:
    return _formats()[key]


def is_known_format(key: str | None) -> bool:
    return bool(key) and key in _formats()


def build_prompt(
    fmt: ImageFormat,
    kind: LayoutKind,
    vehicle_kind: VehicleKind | None,
    *,
    is_body_short: bool = False,
    is_same_person: bool = False,
    is_source_circle: bool = False,
) -> str:
    text = fmt.prompts[kind]
    if is_body_short and fmt.short_body_block:
        text = f"{text}\n\n{fmt.short_body_block}"
    if is_same_person and kind == "inset" and fmt.same_person_block:
        text = f"{text}\n\n{fmt.same_person_block}"
    if is_source_circle and kind == "inset" and fmt.source_circle_block:
        text = f"{text}\n\n{fmt.source_circle_block}"
    if kind in _VEHICLE_KINDS:
        if vehicle_kind not in get_args(VehicleKind) or vehicle_kind not in fmt.vehicle_blocks:
            raise ValueError(f"format {fmt.key} has no text for vehicle kind {vehicle_kind!r}")
        block = fmt.vehicle_blocks[vehicle_kind]
        vehicle_word = "race car" if vehicle_kind == "car" else "motorcycle"
        text = text.replace("{vehicle_block}", block).replace("{vehicle}", vehicle_word)
    left = _TOKEN_RE.search(text)
    if left or "{" in text:
        token = left.group(0) if left else "{"
        raise ValueError(f"unknown token {token} in the {kind} prompt of {fmt.key}")
    return text
