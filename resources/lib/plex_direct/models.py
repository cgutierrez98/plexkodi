"""Core immutable data models for Plex Direct."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import Optional


@dataclass(frozen=True)
class PlexHeaders:
    """Standard X-Plex-* client identification fields."""

    client_id: str
    product: str = "Plex Direct"
    version: str = "0.1.0"
    platform: str = "Android"
    device: str = "Kodi"


@dataclass(frozen=True)
class PinInfo:
    """Plex.tv OAuth PIN state."""

    pin_id: int
    code: str
    expires_at: float
    auth_token: Optional[str] = None


@dataclass(frozen=True)
class PlexConnection:
    """A single candidate endpoint for reaching a Plex Media Server."""

    uri: str
    protocol: str
    address: str
    port: int
    local: bool
    relay: bool
    priority: int
    kind: str


@dataclass(frozen=True)
class PlexServer:
    """A Plex Media Server resource discovered via plex.tv."""

    name: str
    machine_id: str
    access_token: str
    owned: bool
    connections: tuple[PlexConnection, ...]


@dataclass(frozen=True)
class ResolvedConnection:
    """A verified, reachable server endpoint ready for API and playback calls."""

    base_url: str
    token: str
    verify_ssl: bool
    kind: str
    latency_ms: int
    server_name: str
    machine_id: str
    resolved_at: float


@dataclass(frozen=True)
class MediaStream:
    """A video, audio, or subtitle stream within a media part."""

    stream_type: int
    key: Optional[str]
    language: str
    codec: str
    title: str


@dataclass(frozen=True)
class MediaPart:
    """A playable file part belonging to a media version."""

    part_id: str
    key: str
    file: str
    duration_ms: int
    streams: tuple[MediaStream, ...]


@dataclass(frozen=True)
class MediaVersion:
    """An available media encoding/version of a library item."""

    media_id: str
    video_resolution: str
    video_codec: str
    bitrate_kbps: int
    parts: tuple[MediaPart, ...]


@dataclass(frozen=True)
class MediaItem:
    """Normalized Plex library item metadata."""

    rating_key: str
    key: str
    item_type: str
    title: str
    original_title: str
    year: Optional[int]
    plot: str
    genres: tuple[str, ...]
    duration_ms: int
    view_offset_ms: int
    view_count: int
    thumb: str
    art: str
    grandparent_title: str
    parent_index: Optional[int]
    index: Optional[int]
    versions: tuple[MediaVersion, ...]


@dataclass(frozen=True)
class LibrarySection:
    """A Plex library section such as Movies or TV Shows."""

    section_id: str
    title: str
    section_type: str
    thumb: str
    art: str


@dataclass(frozen=True)
class PageResult:
    """Paginated slice of MediaItem results."""

    items: tuple[MediaItem, ...]
    total_size: int
    offset: int
    size: int


@dataclass(frozen=True)
class PendingPlayback:
    """Serializable playback context passed to the background sync service."""

    rating_key: str
    key: str
    duration_ms: int
    base_url: str
    token: str
    verify_ssl: bool
    part_key: str
    created_at: float

    def to_json(self) -> str:
        """Serialize this pending playback record to a JSON string."""
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, raw: str) -> PendingPlayback:
        """Deserialize a pending playback record from a JSON string."""
        data = json.loads(raw)
        return cls(
            rating_key=str(data["rating_key"]),
            key=str(data["key"]),
            duration_ms=int(data["duration_ms"]),
            base_url=str(data["base_url"]),
            token=str(data["token"]),
            verify_ssl=bool(data["verify_ssl"]),
            part_key=str(data["part_key"]),
            created_at=float(data["created_at"]),
        )
