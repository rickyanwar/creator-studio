"""Shared data contracts of the local layout pipeline (roles -> layout -> one AI edit -> finish)."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Any, Literal

LayoutKind = Literal["inset", "vehicle", "single_person", "single_vehicle"]
VehicleKind = Literal["motorcycle", "car"]
Side = Literal["left", "right"]

# File name start of a circle cut from a source post (`source_inset`); kept until all callers use `is_source_circle`.
SOURCE_CIRCLE_PREFIX = "c2_"
SOURCE_CIRCLE_LABEL = "source circle"
_SOURCE_CIRCLE_RE = re.compile(r"^c2[lr]?_")


def is_source_circle(path: str) -> bool:
    """True when `path` is a circle cut from a source post (`c2_`, `c2l_`, or `c2r_`)."""
    return bool(path and _SOURCE_CIRCLE_RE.match(Path(path).name))


def source_circle_side(path: str) -> Side | None:
    """Side of the source picture the circle came from, or None when unknown or not a source circle."""
    if not path:
        return None
    name = Path(path).name
    if name.startswith("c2l_"):
        return "left"
    if name.startswith("c2r_"):
        return "right"
    return None


class LocalLayoutError(Exception):
    """Base error. Callers fall back to the current way of making the image."""


class LayoutRejected(LocalLayoutError):
    """No candidate photo is suitable (hard photo). `reason` is short and safe to log."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class LayoutBusy(LocalLayoutError):
    """The server has no memory for a layout within the waiting time."""


@dataclass(frozen=True)
class SourcePhoto:
    path: str
    subject: str = ""                    # verified person, or the owner of the vehicle
    gallery_image_id: int | None = None


@dataclass(frozen=True)
class LayoutRequest:
    kind: LayoutKind
    main: tuple[SourcePhoto, ...]        # candidates, best first; for single_vehicle the vehicle photos
    second: tuple[SourcePhoto, ...]      # candidates for the circle (inset) or the vehicle (vehicle); empty for single_*
    vehicle_kind: VehicleKind | None
    format_key: str
    out_dir: str


@dataclass(frozen=True)
class LayoutResult:
    kind: LayoutKind
    layout_path: str
    closeups_path: str
    main: SourcePhoto
    second: SourcePhoto | None
    side: Side | None                    # where the main person stands; None for single_*
    info: dict[str, Any] = field(default_factory=dict)
    skipped: tuple[str, ...] = ()        # reasons of the candidates that were not used


@dataclass(frozen=True)
class LocalEdit:
    """Everything the image engine needs."""
    format_key: str
    kind: LayoutKind
    refs: tuple[str, ...]                # layout, main photo, second photo (when any), close-up sheet
    prompt: str
    size: str
    main: SourcePhoto
    second: SourcePhoto | None
