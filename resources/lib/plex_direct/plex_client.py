"""Plex Media Server API client, Kodi URL builders, and auto-reconnect retry."""

from __future__ import annotations

import urllib.parse
from typing import Any, Optional

from resources.lib.plex_direct.auth import build_plex_headers
from resources.lib.plex_direct.connection import ConnectionCache, ConnectionResolver
from resources.lib.plex_direct.http_client import HttpError, HttpResponse, PlexHttpClient
from resources.lib.plex_direct.models import (
    LibrarySection,
    MediaItem,
    MediaPart,
    MediaStream,
    MediaVersion,
    PageResult,
    ResolvedConnection,
)

PLEX_LIBRARY_IDENTIFIER = "com.plexapp.plugins.library"
SUPPORTED_SECTION_TYPES = frozenset({"movie", "show"})
SEARCHABLE_ITEM_TYPES = frozenset({"movie", "show", "episode"})


def decorate_kodi_url(url: str, verify_ssl: bool) -> str:
    """Append Kodi's |verifypeer=false option to unverified HTTPS URLs only."""
    if not url or verify_ssl or not url.lower().startswith("https://"):
        return url
    if "verifypeer=false" in url.lower():
        return url
    separator = "&" if "|" in url else "|"
    return f"{url}{separator}verifypeer=false"


def _append_url_params(url: str, params: dict[str, Any]) -> str:
    filtered = {k: v for k, v in params.items() if v is not None}
    if not filtered:
        return url
    encoded = urllib.parse.urlencode(filtered, doseq=True)
    parts = urllib.parse.urlsplit(url)
    query = f"{parts.query}&{encoded}" if parts.query else encoded
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path, query, parts.fragment)
    )


def _safe_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value)


def _safe_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_optional_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_genres(raw_genres: Any) -> tuple[str, ...]:
    if not isinstance(raw_genres, list):
        return ()
    genres: list[str] = []
    for entry in raw_genres:
        if isinstance(entry, dict):
            tag = _safe_str(entry.get("tag")).strip()
            if tag:
                genres.append(tag)
        elif isinstance(entry, str) and entry.strip():
            genres.append(entry.strip())
    return tuple(genres)


def _parse_stream(raw: Any) -> Optional[MediaStream]:
    if not isinstance(raw, dict):
        return None
    raw_key = raw.get("key")
    key = _safe_str(raw_key).strip() if raw_key is not None else ""
    return MediaStream(
        stream_type=_safe_int(raw.get("streamType"), 0),
        key=key or None,
        language=_safe_str(raw.get("language") or raw.get("languageCode")),
        codec=_safe_str(raw.get("codec")),
        title=_safe_str(raw.get("title") or raw.get("displayTitle")),
    )


def _parse_part(raw: Any) -> Optional[MediaPart]:
    if not isinstance(raw, dict):
        return None
    raw_streams = raw.get("Stream") or []
    streams: list[MediaStream] = []
    if isinstance(raw_streams, list):
        for entry in raw_streams:
            parsed_stream = _parse_stream(entry)
            if parsed_stream is not None:
                streams.append(parsed_stream)
    return MediaPart(
        part_id=_safe_str(raw.get("id")),
        key=_safe_str(raw.get("key")),
        file=_safe_str(raw.get("file")),
        duration_ms=_safe_int(raw.get("duration"), 0),
        streams=tuple(streams),
    )


def _parse_version(raw: Any) -> Optional[MediaVersion]:
    if not isinstance(raw, dict):
        return None
    raw_parts = raw.get("Part") or []
    parts: list[MediaPart] = []
    if isinstance(raw_parts, list):
        for entry in raw_parts:
            parsed_part = _parse_part(entry)
            if parsed_part is not None:
                parts.append(parsed_part)
    return MediaVersion(
        media_id=_safe_str(raw.get("id")),
        video_resolution=_safe_str(raw.get("videoResolution")),
        video_codec=_safe_str(raw.get("videoCodec")),
        bitrate_kbps=_safe_int(raw.get("bitrate"), 0),
        parts=tuple(parts),
    )


def _parse_media_item(raw: Any) -> Optional[MediaItem]:
    if not isinstance(raw, dict):
        return None
    raw_media = raw.get("Media") or []
    versions: list[MediaVersion] = []
    if isinstance(raw_media, list):
        for entry in raw_media:
            parsed_version = _parse_version(entry)
            if parsed_version is not None:
                versions.append(parsed_version)
    return MediaItem(
        rating_key=_safe_str(raw.get("ratingKey")),
        key=_safe_str(raw.get("key")),
        item_type=_safe_str(raw.get("type")),
        title=_safe_str(raw.get("title")),
        original_title=_safe_str(raw.get("originalTitle")),
        year=_safe_optional_int(raw.get("year")),
        plot=_safe_str(raw.get("summary") or raw.get("plot")),
        genres=_parse_genres(raw.get("Genre")),
        duration_ms=_safe_int(raw.get("duration"), 0),
        view_offset_ms=_safe_int(raw.get("viewOffset"), 0),
        view_count=_safe_int(raw.get("viewCount"), 0),
        thumb=_safe_str(raw.get("thumb")),
        art=_safe_str(raw.get("art")),
        grandparent_title=_safe_str(raw.get("grandparentTitle")),
        parent_index=_safe_optional_int(raw.get("parentIndex")),
        index=_safe_optional_int(raw.get("index")),
        versions=tuple(versions),
    )


def _parse_metadata_list(raw_list: Any) -> list[MediaItem]:
    if not isinstance(raw_list, list):
        return []
    items: list[MediaItem] = []
    for entry in raw_list:
        parsed = _parse_media_item(entry)
        if parsed is not None:
            items.append(parsed)
    return items


def _extract_container(response: HttpResponse) -> dict[str, Any]:
    payload = response.json()
    if not isinstance(payload, dict):
        return {}
    container = payload.get("MediaContainer")
    if isinstance(container, dict):
        return container
    return {}


def _extract_client_id(
    client_id: str,
    resolver: ConnectionResolver,
    http_client: PlexHttpClient,
) -> str:
    if client_id:
        return client_id
    for attr in ("client_id", "_client_id"):
        val = getattr(resolver, attr, None)
        if isinstance(val, str) and val:
            return val
    default_headers = getattr(http_client, "_default_headers", None)
    if isinstance(default_headers, dict):
        header_val = default_headers.get("X-Plex-Client-Identifier")
        if isinstance(header_val, str) and header_val:
            return header_val
    return "plex-direct"


def _is_retryable_error(err: HttpError) -> bool:
    if err.is_network_error:
        return True
    if err.status_code is None:
        return False
    return err.status_code == 401 or 500 <= err.status_code < 600


class PlexClient:
    """High-level Plex Media Server client with Kodi URL builders and single-retry recovery."""

    def __init__(
        self,
        http_client: PlexHttpClient,
        resolver: ConnectionResolver,
        cache: ConnectionCache,
        account_token: str,
        preferred_machine_id: str = "",
        manual_url: str = "",
        manual_token: str = "",
        client_id: str = "",
    ) -> None:
        self._http_client = http_client
        self._resolver = resolver
        self._cache = cache
        self._account_token = account_token
        self._preferred_machine_id = preferred_machine_id
        self._manual_url = manual_url
        self._manual_token = manual_token
        self._client_id = _extract_client_id(client_id, resolver, http_client)

    def get_connection(self, force_refresh: bool = False) -> ResolvedConnection:
        """Return a cached connection if valid, or probe and cache a fresh one."""
        if force_refresh:
            self._cache.invalidate()
        else:
            cached = self._cache.get()
            if cached is not None:
                return cached

        resolved = self._resolver.resolve(
            account_token=self._account_token,
            preferred_machine_id=self._preferred_machine_id,
            manual_url=self._manual_url,
            manual_token=self._manual_token,
        )
        self._cache.set(resolved)
        return resolved

    def _request_pms(
        self,
        method: str,
        path: str,
        params: Optional[dict[str, Any]] = None,
        conn: Optional[ResolvedConnection] = None,
    ) -> HttpResponse:
        normalized_path = path if path.startswith("/") else f"/{path}"

        def _execute(target_conn: ResolvedConnection) -> HttpResponse:
            url = f"{target_conn.base_url.rstrip('/')}{normalized_path}"
            headers = build_plex_headers(self._client_id, token=target_conn.token)
            resp = self._http_client.request(
                method,
                url,
                params=params,
                headers=headers,
                verify_ssl=target_conn.verify_ssl,
            )
            if not (200 <= resp.status_code < 300):
                raise HttpError(
                    f"HTTP {resp.status_code}",
                    status_code=resp.status_code,
                    is_network_error=False,
                )
            return resp

        active_conn = conn if conn is not None else self.get_connection()
        try:
            return _execute(active_conn)
        except HttpError as err:
            if not _is_retryable_error(err):
                raise
            self._cache.invalidate()
            refreshed_conn = self.get_connection(force_refresh=True)
            return _execute(refreshed_conn)

    def get_sections(self) -> list[LibrarySection]:
        """Fetch movie and TV show library sections from the server."""
        resp = self._request_pms("GET", "/library/sections")
        container = _extract_container(resp)
        raw_dirs = container.get("Directory") or []
        if not isinstance(raw_dirs, list):
            return []

        sections: list[LibrarySection] = []
        for entry in raw_dirs:
            if not isinstance(entry, dict):
                continue
            section_type = _safe_str(entry.get("type")).strip().lower()
            if section_type not in SUPPORTED_SECTION_TYPES:
                continue
            sections.append(
                LibrarySection(
                    section_id=_safe_str(entry.get("key")),
                    title=_safe_str(entry.get("title")),
                    section_type=section_type,
                    thumb=_safe_str(entry.get("thumb")),
                    art=_safe_str(entry.get("art")),
                )
            )
        return sections

    def get_continue_watching(self) -> list[MediaItem]:
        """Fetch items from the Continue Watching hub."""
        resp = self._request_pms("GET", "/hubs/continueWatching")
        container = _extract_container(resp)
        items = _parse_metadata_list(container.get("Metadata"))
        raw_hubs = container.get("Hub") or []
        if isinstance(raw_hubs, list):
            for hub in raw_hubs:
                if isinstance(hub, dict):
                    items.extend(_parse_metadata_list(hub.get("Metadata")))
        return items

    def get_recently_added(self, size: int = 50) -> list[MediaItem]:
        """Fetch recently added library items."""
        resp = self._request_pms(
            "GET",
            "/library/recentlyAdded",
            params={
                "X-Plex-Container-Start": 0,
                "X-Plex-Container-Size": int(size),
            },
        )
        container = _extract_container(resp)
        return _parse_metadata_list(container.get("Metadata"))

    def get_section_items(
        self,
        section_id: str,
        start: int = 0,
        size: int = 100,
    ) -> PageResult:
        """Fetch a paginated slice of items from a library section."""
        resp = self._request_pms(
            "GET",
            f"/library/sections/{urllib.parse.quote(str(section_id), safe='')}/all",
            params={
                "X-Plex-Container-Start": int(start),
                "X-Plex-Container-Size": int(size),
            },
        )
        container = _extract_container(resp)
        items = tuple(_parse_metadata_list(container.get("Metadata")))
        total_size = _safe_int(container.get("totalSize"), len(items))
        offset = _safe_int(container.get("offset"), int(start))
        actual_size = _safe_int(container.get("size"), len(items))
        return PageResult(
            items=items,
            total_size=total_size,
            offset=offset,
            size=actual_size,
        )

    def get_children(self, rating_key: str) -> list[MediaItem]:
        """Fetch child items (seasons of a show or episodes of a season)."""
        encoded_key = urllib.parse.quote(str(rating_key), safe="")
        resp = self._request_pms("GET", f"/library/metadata/{encoded_key}/children")
        container = _extract_container(resp)
        return _parse_metadata_list(container.get("Metadata"))

    def get_metadata(self, rating_key: str) -> MediaItem:
        """Fetch full metadata for a single item by rating_key."""
        encoded_key = urllib.parse.quote(str(rating_key), safe="")
        resp = self._request_pms("GET", f"/library/metadata/{encoded_key}")
        container = _extract_container(resp)
        items = _parse_metadata_list(container.get("Metadata"))
        if not items:
            raise HttpError(
                f"Metadata not found for ratingKey={rating_key}",
                status_code=404,
                is_network_error=False,
            )
        return items[0]

    def search(self, query: str) -> list[MediaItem]:
        """Search across hubs and flatten movie, show, and episode hits."""
        clean_query = query.strip()
        if not clean_query:
            return []
        resp = self._request_pms(
            "GET",
            "/hubs/search",
            params={"query": clean_query},
        )
        container = _extract_container(resp)
        candidates: list[MediaItem] = []

        raw_hubs = container.get("Hub") or []
        if isinstance(raw_hubs, list):
            for hub in raw_hubs:
                if isinstance(hub, dict):
                    candidates.extend(_parse_metadata_list(hub.get("Metadata")))

        candidates.extend(_parse_metadata_list(container.get("Metadata")))
        return [item for item in candidates if item.item_type in SEARCHABLE_ITEM_TYPES]

    def build_play_url(self, conn: ResolvedConnection, part: MediaPart) -> str:
        """Build a Kodi-ready Direct Play URL for a media part."""
        if not part.key:
            return ""
        path = part.key if part.key.startswith("/") else f"/{part.key}"
        raw_url = _append_url_params(
            f"{conn.base_url.rstrip('/')}{path}",
            {"X-Plex-Token": conn.token},
        )
        return decorate_kodi_url(raw_url, conn.verify_ssl)

    def build_subtitle_urls(self, conn: ResolvedConnection, part: MediaPart) -> list[str]:
        """Build Kodi-ready URLs for external subtitle streams (streamType == 3 with key)."""
        base = conn.base_url.rstrip("/")
        urls: list[str] = []
        for stream in part.streams:
            if stream.stream_type != 3 or not stream.key or not stream.key.strip():
                continue
            path = stream.key if stream.key.startswith("/") else f"/{stream.key}"
            raw_url = _append_url_params(
                f"{base}{path}",
                {"X-Plex-Token": conn.token},
            )
            urls.append(decorate_kodi_url(raw_url, conn.verify_ssl))
        return urls

    def build_art_url(
        self,
        conn: ResolvedConnection,
        path: str,
        width: int,
        height: int,
    ) -> str:
        """Build a Kodi-ready /photo/:/transcode URL for thumbs and fanart."""
        if not path or not path.strip():
            return ""
        raw_url = _append_url_params(
            f"{conn.base_url.rstrip('/')}/photo/:/transcode",
            {
                "width": int(width),
                "height": int(height),
                "minSize": 1,
                "upscale": 1,
                "url": path,
                "X-Plex-Token": conn.token,
            },
        )
        return decorate_kodi_url(raw_url, conn.verify_ssl)

    def send_timeline(
        self,
        conn: ResolvedConnection,
        rating_key: str,
        key: str,
        state: str,
        time_ms: int,
        duration_ms: int,
    ) -> None:
        """Report playback progress state to Plex /:/timeline."""
        self._request_pms(
            "POST",
            "/:/timeline",
            params={
                "ratingKey": str(rating_key),
                "key": str(key),
                "state": str(state),
                "time": int(time_ms),
                "duration": int(duration_ms),
                "X-Plex-Token": conn.token,
            },
            conn=conn,
        )

    def scrobble(
        self,
        rating_key: str,
        conn: Optional[ResolvedConnection] = None,
    ) -> None:
        """Mark an item as watched on Plex."""
        self._request_pms(
            "PUT",
            "/:/scrobble",
            params={
                "key": str(rating_key),
                "identifier": PLEX_LIBRARY_IDENTIFIER,
            },
            conn=conn,
        )

    def unscrobble(
        self,
        rating_key: str,
        conn: Optional[ResolvedConnection] = None,
    ) -> None:
        """Mark an item as unwatched on Plex."""
        self._request_pms(
            "PUT",
            "/:/unscrobble",
            params={
                "key": str(rating_key),
                "identifier": PLEX_LIBRARY_IDENTIFIER,
            },
            conn=conn,
        )
