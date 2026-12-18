"""Shared data contracts of the local layout pipeline (roles -> layout -> one AI edit -> finish)."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

LayoutKind = Literal["inset", "vehicle", "single_person", "single_vehicle"]
VehicleKind = Literal["motorcycle", "car"]
Side = Literal["left", "right"]

# File name start of a circle cut from a source post (`source_inset`); the layout keeps its own composition.
SOURCE_CIRCLE_PREFIX = "c2_"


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
