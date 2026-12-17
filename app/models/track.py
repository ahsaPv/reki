"""Track metadata model shared across provider layers.

The ``availability`` field is intentionally included from day one: later a P2P
storage layer may return tracks that are not physically present locally yet, and
Subsonic responses need to be able to reflect that without a schema change.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

Availability = Literal["local", "remote", "remote_pending"]


@dataclass
class TrackMetadata:
    track_id: int | str
    title: str
    artist: str
    path: str
    duration: float = 0.0
    has_embedding: bool = False
    availability: Availability = "local"
    file_size: int = 0
    bit_rate: int = 0
    cover_art_id: str | None = None
    album: str | None = None
    genre: str | None = None
    created: str | None = None
    # extra fields captured when available (disc number, track number, year...)
    extra: dict = field(default_factory=dict)
