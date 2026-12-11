from __future__ import annotations

import json
import time
import urllib.parse
from typing import Any
from unittest.mock import MagicMock

import pytest

from resources.lib.plex_direct.connection import ConnectionCache, ConnectionResolver
from resources.lib.plex_direct.http_client import HttpError, HttpResponse
from resources.lib.plex_direct.models import (
    LibrarySection,
    MediaItem,
    MediaPart,
    MediaStream,
    PageResult,
    ResolvedConnection,
)
from resources.lib.plex_direct.plex_client import PlexClient, decorate_kodi_url


def _json_response(payload: Any, status_code: int = 200) -> HttpResponse:
    return HttpResponse(
        status_code=status_code,
        body=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        elapsed_ms=10,
    )


def _make_conn(
    base_url: str = "https://203-0-113-5.fakehash.plex.direct:32400",
    token: str = "fake-server-token",
    verify_ssl: bool = True,
    kind: str = "remote_direct",
    resolved_at: float | None = None,
) -> ResolvedConnection:
    return ResolvedConnection(
        base_url=base_url,
        token=token,
        verify_ssl=verify_ssl,
        kind=kind,
        latency_ms=18,
        server_name="Test Server",
        machine_id="machine-1",
        resolved_at=time.time() if resolved_at is None else resolved_at,
    )


def _make_client(
    http_client: Any = None,
    resolver: Any = None,
    cache: ConnectionCache | None = None,
    account_token: str = "fake-account-token",
    preferred_machine_id: str = "machine-1",
    manual_url: str = "",
    manual_token: str = "",
) -> PlexClient:
    if http_client is None:
        http_client = MagicMock()
    if resolver is None:
        resolver = MagicMock(spec=ConnectionResolver)
        resolver._client_id = "client-test-id"
    if cache is None:
        cache = ConnectionCache(ttl_s=300.0)
    return PlexClient(
        http_client=http_client,
        resolver=resolver,
        cache=cache,
        account_token=account_token,
        preferred_machine_id=preferred_machine_id,
        manual_url=manual_url,
        manual_token=manual_token,
    )


def test_decorate_kodi_url_only_adds_verifypeer_for_unverified_https() -> None:
    https_url = "https://203.0.113.5:32400/library/parts/10/file.mkv?X-Plex-Token=fake"
    http_url = "http://192.0.2.10:32400/library/parts/10/file.mkv?X-Plex-Token=fake"

    assert decorate_kodi_url(https_url, verify_ssl=False) == f"{https_url}|verifypeer=false"
    assert decorate_kodi_url(https_url, verify_ssl=True) == https_url
    assert decorate_kodi_url(http_url, verify_ssl=False) == http_url
    assert decorate_kodi_url(http_url, verify_ssl=True) == http_url
    assert decorate_kodi_url("", verify_ssl=False) == ""


def test_build_play_and_subtitle_urls_filter_external_streams() -> None:
    client = _make_client()
    conn_unverified = _make_conn(
        base_url="https://203.0.113.5:32400",
        token="fake-srv-tok",
        verify_ssl=False,
    )
    conn_verified = _make_conn(
        base_url="https://203-0-113-5.fakehash.plex.direct:32400",
        token="fake-srv-tok",
        verify_ssl=True,
    )
    part = MediaPart(
        part_id="501",
        key="/library/parts/501/170000/file.mkv",
        file="/movies/Test.mkv",
        duration_ms=5_400_000,
        streams=(
            MediaStream(stream_type=1, key=None, language="und", codec="h264", title="Video"),
            MediaStream(stream_type=2, key=None, language="eng", codec="aac", title="Audio"),
            MediaStream(stream_type=3, key=None, language="eng", codec="pgs", title="Embedded Sub"),
            MediaStream(stream_type=3, key="/library/streams/9001", language="spa", codec="srt", title="Spanish"),
            MediaStream(stream_type=3, key="/library/streams/9002", language="eng", codec="ass", title="English"),
        ),
    )

    play_url = client.build_play_url(conn_unverified, part)
    assert play_url == (
        "https://203.0.113.5:32400/library/parts/501/170000/file.mkv"
        "?X-Plex-Token=fake-srv-tok|verifypeer=false"
    )

    play_url_verified = client.build_play_url(conn_verified, part)
    assert play_url_verified == (
        "https://203-0-113-5.fakehash.plex.direct:32400/library/parts/501/170000/file.mkv"
        "?X-Plex-Token=fake-srv-tok"
    )

    subs_unverified = client.build_subtitle_urls(conn_unverified, part)
    assert subs_unverified == [
        "https://203.0.113.5:32400/library/streams/9001?X-Plex-Token=fake-srv-tok|verifypeer=false",
        "https://203.0.113.5:32400/library/streams/9002?X-Plex-Token=fake-srv-tok|verifypeer=false",
    ]


def test_build_art_url_uses_transcode_and_handles_empty() -> None:
    client = _make_client()
    conn_unverified = _make_conn(
        base_url="https://203.0.113.5:32400",
        token="fake-srv-tok",
        verify_ssl=False,
    )
    conn_http = _make_conn(
        base_url="http://192.0.2.10:32400",
        token="fake-srv-tok",
        verify_ssl=False,
        kind="local",
    )

    assert client.build_art_url(conn_unverified, "", 500, 750) == ""
    assert client.build_art_url(conn_unverified, "   ", 500, 750) == ""

    art_url = client.build_art_url(conn_unverified, "/library/metadata/42/thumb/12345", 500, 750)
    assert art_url.endswith("|verifypeer=false")
    raw_art_url = art_url[: -len("|verifypeer=false")]
    parsed = urllib.parse.urlsplit(raw_art_url)
    assert parsed.scheme == "https"
    assert parsed.netloc == "203.0.113.5:32400"
    assert parsed.path == "/photo/:/transcode"
    qs = urllib.parse.parse_qs(parsed.query)
    assert qs == {
        "width": ["500"],
        "height": ["750"],
        "minSize": ["1"],
        "upscale": ["1"],
        "url": ["/library/metadata/42/thumb/12345"],
        "X-Plex-Token": ["fake-srv-tok"],
    }

    http_art = client.build_art_url(conn_http, "/library/metadata/42/art/99", 1280, 720)
    assert "|verifypeer=false" not in http_art
    assert http_art.startswith("http://192.0.2.10:32400/photo/:/transcode?")


def test_parse_sections_pagination_and_sparse_json() -> None:
    conn = _make_conn()
    cache = ConnectionCache(ttl_s=300.0)
    cache.set(conn)
    http_client = MagicMock()
    http_client.request.side_effect = [
        # 1. get_sections: includes movie, show, and artist (must filter to movie/show)
        _json_response(
            {
                "MediaContainer": {
                    "Directory": [
                        {
                            "key": "1",
                            "title": "Movies",
                            "type": "movie",
                            "thumb": "/:/resources/movie.png",
                            "art": "/:/resources/movie-fanart.jpg",
                        },
                        {
                            "key": "2",
                            "title": "Music",
                            "type": "artist",
                        },
                        {
                            "key": "3",
                            "title": "TV Shows",
                            "type": "show",
                        },
                    ]
                }
            }
        ),
        # 2. get_section_items: paginated + sparse item missing duration/viewOffset/Media/Stream
        _json_response(
            {
                "MediaContainer": {
                    "size": 2,
                    "totalSize": 150,
                    "offset": 100,
                    "Metadata": [
                        {
                            "ratingKey": "101",
                            "key": "/library/metadata/101",
                            "type": "movie",
                            "title": "Sparse Movie",
                        },
                        {
                            "ratingKey": "102",
                            "key": "/library/metadata/102",
                            "type": "movie",
                            "title": "Rich Movie",
                            "originalTitle": "Rich Movie Orig",
                            "year": 2024,
                            "summary": "A test summary.",
                            "Genre": [{"tag": "Sci-Fi"}, {"tag": "Drama"}],
                            "duration": 7200000,
                            "viewOffset": 120000,
                            "viewCount": 1,
                            "thumb": "/library/metadata/102/thumb/1",
                            "art": "/library/metadata/102/art/2",
                            "Media": [
                                {
                                    "id": "201",
                                    "videoResolution": "1080",
                                    "videoCodec": "hevc",
                                    "bitrate": 8500,
                                    "Part": [
                                        {
                                            "id": "301",
                                            "key": "/library/parts/301/file.mkv",
                                            "file": "/movies/Rich.mkv",
                                            "duration": 7200000,
                                        }
                                    ],
                                }
                            ],
                        },
                    ],
                }
            }
        ),
        # 3. get_continue_watching: empty MediaContainer (no Metadata, no Hub)
        _json_response({"MediaContainer": {}}),
        # 4. get_recently_added: sparse item with Media missing Part
        _json_response(
            {
                "MediaContainer": {
                    "Metadata": [
                        {
                            "ratingKey": "55",
                            "key": "/library/metadata/55",
                            "type": "episode",
                            "title": "Pilot",
                            "grandparentTitle": "Test Show",
                            "parentIndex": 1,
                            "index": 1,
                            "Media": [{"id": "9"}],
                        }
                    ]
                }
            }
        ),
        # 5. get_children
        _json_response(
            {
                "MediaContainer": {
                    "Metadata": [
                        {
                            "ratingKey": "60",
                            "key": "/library/metadata/60/children",
                            "type": "season",
                            "title": "Season 1",
                            "index": 1,
                        }
                    ]
                }
            }
        ),
        # 6. get_metadata
        _json_response(
            {
                "MediaContainer": {
                    "Metadata": [
                        {
                            "ratingKey": "102",
                            "key": "/library/metadata/102",
                            "type": "movie",
                            "title": "Rich Movie",
                        }
                    ]
                }
            }
        ),
        # 7. search (/hubs/search): mixes movie, show, episode, and actor/artist hubs
        _json_response(
            {
                "MediaContainer": {
                    "Hub": [
                        {
                            "type": "movie",
                            "Metadata": [
                                {
                                    "ratingKey": "10",
                                    "key": "/library/metadata/10",
                                    "type": "movie",
                                    "title": "Matrix",
                                }
                            ],
                        },
                        {
                            "type": "actor",
                            "Directory": [{"tag": "Keanu"}],
                        },
                        {
                            "type": "show",
                            "Metadata": [
                                {
                                    "ratingKey": "11",
                                    "key": "/library/metadata/11",
                                    "type": "show",
                                    "title": "Matrix Series",
                                }
                            ],
                        },
                        {
                            "type": "episode",
                            "Metadata": [
                                {
                                    "ratingKey": "12",
                                    "key": "/library/metadata/12",
                                    "type": "episode",
                                    "title": "Ep 1",
                                }
                            ],
                        },
                        {
                            "type": "artist",
                            "Metadata": [
                                {
                                    "ratingKey": "13",
                                    "key": "/library/metadata/13",
                                    "type": "artist",
                                    "title": "Soundtrack Artist",
                                }
                            ],
                        },
                    ]
                }
            }
        ),
    ]

    client = _make_client(http_client=http_client, cache=cache)

    sections = client.get_sections()
    assert sections == [
        LibrarySection(
            section_id="1",
            title="Movies",
            section_type="movie",
            thumb="/:/resources/movie.png",
            art="/:/resources/movie-fanart.jpg",
        ),
        LibrarySection(
            section_id="3",
            title="TV Shows",
            section_type="show",
            thumb="",
            art="",
        ),
    ]

    page = client.get_section_items("1", start=100, size=50)
    assert isinstance(page, PageResult)
    assert page.total_size == 150
    assert page.offset == 100
    assert page.size == 2
    assert len(page.items) == 2

    sparse = page.items[0]
    assert sparse.rating_key == "101"
    assert sparse.duration_ms == 0
    assert sparse.view_offset_ms == 0
    assert sparse.view_count == 0
    assert sparse.genres == ()
    assert sparse.versions == ()

    rich = page.items[1]
    assert rich.title == "Rich Movie"
    assert rich.original_title == "Rich Movie Orig"
    assert rich.year == 2024
    assert rich.plot == "A test summary."
    assert rich.genres == ("Sci-Fi", "Drama")
    assert rich.duration_ms == 7200000
    assert rich.view_offset_ms == 120000
    assert rich.view_count == 1
    assert len(rich.versions) == 1
    assert rich.versions[0].parts[0].streams == ()

    # Verify pagination query params sent on get_section_items call
    sec_call = http_client.request.call_args_list[1]
    assert sec_call.kwargs["params"] == {
        "X-Plex-Container-Start": 100,
        "X-Plex-Container-Size": 50,
    }

    assert client.get_continue_watching() == []

    recent = client.get_recently_added(size=25)
    assert len(recent) == 1
    assert recent[0].grandparent_title == "Test Show"
    assert recent[0].parent_index == 1
    assert recent[0].index == 1
    assert recent[0].versions[0].parts == ()

    children = client.get_children("55")
    assert len(children) == 1
    assert children[0].item_type == "season"

    meta = client.get_metadata("102")
    assert isinstance(meta, MediaItem)
    assert meta.rating_key == "102"

    hits = client.search("Matrix")
    assert [h.item_type for h in hits] == ["movie", "show", "episode"]
    assert [h.title for h in hits] == ["Matrix", "Matrix Series", "Ep 1"]


@pytest.mark.parametrize(
    "first_error",
    [
        HttpError("Network unreachable", is_network_error=True),
        HttpError("Unauthorized", status_code=401, is_network_error=False),
        HttpError("Service Unavailable", status_code=503, is_network_error=False),
    ],
)
def test_stale_cached_connection_invalidates_and_retries_once(first_error: HttpError) -> None:
    now = time.time()
    stale_conn = _make_conn(
        base_url="http://192.0.2.10:32400",
        token="old-token",
        verify_ssl=True,
        kind="local",
        resolved_at=now,
    )
    fresh_conn = _make_conn(
        base_url="https://203.0.113.5:32400",
        token="fresh-token",
        verify_ssl=False,
        kind="remote_ip",
        resolved_at=now + 10.0,
    )

    cache = ConnectionCache(ttl_s=300.0)
    cache.set(stale_conn)

    resolver = MagicMock(spec=ConnectionResolver)
    resolver._client_id = "client-test-id"
    resolver.resolve.return_value = fresh_conn

    http_client = MagicMock()
    http_client.request.side_effect = [
        first_error,
        _json_response(
            {
                "MediaContainer": {
                    "Directory": [{"key": "1", "title": "Movies", "type": "movie"}]
                }
            }
        ),
    ]

    client = _make_client(http_client=http_client, resolver=resolver, cache=cache)
    sections = client.get_sections()

    assert len(sections) == 1
    assert sections[0].title == "Movies"
    resolver.resolve.assert_called_once_with(
        account_token="fake-account-token",
        preferred_machine_id="machine-1",
        manual_url="",
        manual_token="",
    )
    assert cache.get(now=now + 11.0) == fresh_conn
    assert http_client.request.call_count == 2
    retry_call = http_client.request.call_args_list[1]
    assert retry_call.kwargs["verify_ssl"] is False
    assert retry_call.args[1] == "https://203.0.113.5:32400/library/sections"


def test_http_404_raises_without_reprobing() -> None:
    cached_conn = _make_conn()
    cache = ConnectionCache(ttl_s=300.0)
    cache.set(cached_conn)

    resolver = MagicMock(spec=ConnectionResolver)
    resolver._client_id = "client-test-id"
    http_client = MagicMock()
    http_client.request.side_effect = HttpError("Not Found", status_code=404, is_network_error=False)

    client = _make_client(http_client=http_client, resolver=resolver, cache=cache)

    with pytest.raises(HttpError) as exc_info:
        client.get_metadata("999999")

    assert exc_info.value.status_code == 404
    resolver.resolve.assert_not_called()
    assert http_client.request.call_count == 1
    assert cache.get() == cached_conn


def test_timeline_scrobble_and_unscrobble_endpoints() -> None:
    conn = _make_conn(
        base_url="https://203.0.113.5:32400",
        token="fake-srv-tok",
        verify_ssl=False,
    )
    cache = ConnectionCache(ttl_s=300.0)
    cache.set(conn)

    http_client = MagicMock()
    http_client.request.return_value = HttpResponse(
        status_code=200,
        body=b"",
        headers={},
        elapsed_ms=5,
    )
    client = _make_client(http_client=http_client, cache=cache)

    client.send_timeline(
        conn=conn,
        rating_key="777",
        key="/library/metadata/777",
        state="playing",
        time_ms=125_000,
        duration_ms=5_400_000,
    )
    client.scrobble("777")
    client.unscrobble("777", conn=conn)

    assert http_client.request.call_count == 3

    tl_call = http_client.request.call_args_list[0]
    assert tl_call.args[0] == "POST"
    assert tl_call.args[1] == "https://203.0.113.5:32400/:/timeline"
    assert tl_call.kwargs["verify_ssl"] is False
    assert tl_call.kwargs["params"] == {
        "ratingKey": "777",
        "key": "/library/metadata/777",
        "state": "playing",
        "time": 125_000,
        "duration": 5_400_000,
        "X-Plex-Token": "fake-srv-tok",
    }
    assert tl_call.kwargs["headers"]["X-Plex-Token"] == "fake-srv-tok"
    assert tl_call.kwargs["headers"]["X-Plex-Client-Identifier"] == "client-test-id"

    scrobble_call = http_client.request.call_args_list[1]
    assert scrobble_call.args[0] == "PUT"
    assert scrobble_call.args[1] == "https://203.0.113.5:32400/:/scrobble"
    assert scrobble_call.kwargs["verify_ssl"] is False
    assert scrobble_call.kwargs["params"] == {
        "key": "777",
        "identifier": "com.plexapp.plugins.library",
    }

    unscrobble_call = http_client.request.call_args_list[2]
    assert unscrobble_call.args[0] == "PUT"
    assert unscrobble_call.args[1] == "https://203.0.113.5:32400/:/unscrobble"
    assert unscrobble_call.kwargs["verify_ssl"] is False
    assert unscrobble_call.kwargs["params"] == {
        "key": "777",
        "identifier": "com.plexapp.plugins.library",
    }


def test_force_refresh_and_retry_exhaustion_raises_after_single_retry() -> None:
    now = time.time()
    cached_conn = _make_conn(base_url="http://192.0.2.10:32400", kind="local", resolved_at=now)
    fresh_conn = _make_conn(base_url="https://203.0.113.5:32400", kind="remote_ip", resolved_at=now + 5.0)
    cache = ConnectionCache(ttl_s=300.0)
    cache.set(cached_conn)

    resolver = MagicMock(spec=ConnectionResolver)
    resolver._client_id = "client-test-id"
    resolver.resolve.return_value = fresh_conn

    http_client = MagicMock()
    http_client.request.side_effect = [
        HttpError("Timeout", is_network_error=True),
        HttpError("Bad Gateway", status_code=502, is_network_error=False),
    ]

    client = _make_client(http_client=http_client, resolver=resolver, cache=cache)
    assert client.get_connection() == cached_conn
    assert client.get_connection(force_refresh=True) == fresh_conn
    assert resolver.resolve.call_count == 1

    resolver.resolve.reset_mock()
    with pytest.raises(HttpError) as exc_info:
        client.get_sections()

    assert exc_info.value.status_code == 502
    assert http_client.request.call_count == 2
    assert resolver.resolve.call_count == 1
