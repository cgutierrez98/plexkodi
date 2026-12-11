from __future__ import annotations

import io
import json
import ssl
import urllib.error
from dataclasses import FrozenInstanceError
from typing import Optional
from unittest.mock import patch

import pytest

from resources.lib.plex_direct.http_client import (
    HttpError,
    HttpResponse,
    PlexHttpClient,
    SslVerificationError,
)
from resources.lib.plex_direct.models import PendingPlayback, PlexHeaders


class _FakeUrlopenResponse:
    def __init__(
        self,
        body: bytes,
        status: int = 200,
        headers: Optional[dict[str, str]] = None,
    ) -> None:
        self._body = body
        self.status = status
        self.headers = headers or {"Content-Type": "application/json"}
        self.closed = False

    def read(self) -> bytes:
        return self._body

    def getcode(self) -> int:
        return self.status

    def close(self) -> None:
        self.closed = True


def test_request_merges_headers_and_query_params() -> None:
    captured_requests = []

    def fake_urlopen(req, timeout=None, context=None):
        captured_requests.append((req, timeout, context))
        return _FakeUrlopenResponse(json.dumps({"ok": True, "count": 2}).encode("utf-8"))

    client = PlexHttpClient(
        default_headers={"Accept": "application/json", "X-Plex-Product": "Plex Direct"},
        timeout_s=7.5,
    )

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        resp1 = client.request(
            "GET",
            "https://plex.example.invalid/api/v2/resources",
            params={"includeHttps": 1, "includeRelay": 1},
            headers={"X-Plex-Token": "fake-token", "Accept": "application/vnd.custom+json"},
        )
        resp2 = client.request(
            "POST",
            "https://plex.example.invalid/api/v2/pins?strong=false",
            params={"code": "AB12"},
            data=b"{}",
        )

    assert isinstance(resp1, HttpResponse)
    assert resp1.status_code == 200
    assert resp1.json() == {"ok": True, "count": 2}
    assert resp1.headers["Content-Type"] == "application/json"
    assert resp1.elapsed_ms >= 0

    req1, timeout1, context1 = captured_requests[0]
    assert req1.full_url == (
        "https://plex.example.invalid/api/v2/resources?includeHttps=1&includeRelay=1"
    )
    assert req1.get_method() == "GET"
    assert req1.get_header("X-plex-product") == "Plex Direct"
    assert req1.get_header("X-plex-token") == "fake-token"
    assert req1.get_header("Accept") == "application/vnd.custom+json"
    assert timeout1 == 7.5
    assert isinstance(context1, ssl.SSLContext)
    assert context1.verify_mode == ssl.CERT_REQUIRED

    req2, _, _ = captured_requests[1]
    assert req2.full_url == "https://plex.example.invalid/api/v2/pins?strong=false&code=AB12"
    assert req2.get_method() == "POST"
    assert req2.data == b"{}"


def test_http_error_raises_status_code() -> None:
    http_err = urllib.error.HTTPError(
        url="https://plex.example.invalid/library/sections",
        code=401,
        msg="Unauthorized",
        hdrs=None,
        fp=io.BytesIO(b"unauthorized"),
    )
    client = PlexHttpClient()

    with patch("urllib.request.urlopen", side_effect=http_err):
        with pytest.raises(HttpError) as exc_info:
            client.request("GET", "https://plex.example.invalid/library/sections")

    assert not isinstance(exc_info.value, SslVerificationError)
    assert exc_info.value.status_code == 401
    assert exc_info.value.is_network_error is False


def test_ssl_cert_error_raises_ssl_verification_error() -> None:
    cert_err = urllib.error.URLError(ssl.SSLCertVerificationError("cert failed"))
    client = PlexHttpClient()

    with patch("urllib.request.urlopen", side_effect=cert_err):
        with pytest.raises(SslVerificationError) as exc_info:
            client.request("GET", "https://plex.example.invalid/")

    assert isinstance(exc_info.value, HttpError)
    assert exc_info.value.status_code is None
    assert exc_info.value.is_network_error is True


def test_ssl_message_and_direct_ssl_error_raise_ssl_verification_error() -> None:
    client = PlexHttpClient()

    with patch(
        "urllib.request.urlopen",
        side_effect=urllib.error.URLError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed"),
    ):
        with pytest.raises(SslVerificationError):
            client.request("GET", "https://plex.example.invalid/")

    with patch(
        "urllib.request.urlopen",
        side_effect=ssl.SSLCertVerificationError("direct cert failure"),
    ):
        with pytest.raises(SslVerificationError):
            client.request("GET", "https://plex.example.invalid/")


def test_verify_ssl_false_passes_unverified_context() -> None:
    captured_contexts = []

    def fake_urlopen(req, timeout=None, context=None):
        captured_contexts.append(context)
        return _FakeUrlopenResponse(b"{}")

    client = PlexHttpClient()

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        client.request("GET", "https://plex.example.invalid/", verify_ssl=False)

    assert len(captured_contexts) == 1
    ctx = captured_contexts[0]
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.verify_mode == ssl.CERT_NONE
    assert ctx.check_hostname is False


def test_network_timeout_raises_network_error() -> None:
    timeout_err = urllib.error.URLError(TimeoutError("timed out"))
    client = PlexHttpClient()

    with patch("urllib.request.urlopen", side_effect=timeout_err):
        with pytest.raises(HttpError) as exc_info:
            client.request("GET", "https://plex.example.invalid/", timeout_s=1.5)

    assert not isinstance(exc_info.value, SslVerificationError)
    assert exc_info.value.is_network_error is True
    assert exc_info.value.status_code is None


def test_pending_playback_roundtrip() -> None:
    pending = PendingPlayback(
        rating_key="12345",
        key="/library/metadata/12345",
        duration_ms=7200000,
        base_url="https://plex.example.invalid:32400",
        token="fake-server-token",
        verify_ssl=False,
        part_key="/library/parts/678/1700000000/file.mkv",
        created_at=1700000123.45,
    )

    raw = pending.to_json()
    restored = PendingPlayback.from_json(raw)

    assert restored == pending
    assert restored.verify_ssl is False
    assert restored.duration_ms == 7200000


def test_plex_headers_defaults_and_frozen() -> None:
    headers = PlexHeaders(client_id="client-uuid-123")
    assert headers.product == "Plex Direct"
    assert headers.version == "0.1.0"
    assert headers.platform == "Android"
    assert headers.device == "Kodi"
    with pytest.raises(FrozenInstanceError):
        headers.client_id = "other"  # type: ignore[misc]
