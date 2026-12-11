from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Optional
from unittest.mock import MagicMock

import pytest

from resources.lib.plex_direct.auth import PlexAuthClient, build_plex_headers
from resources.lib.plex_direct.http_client import HttpResponse
from resources.lib.plex_direct.models import PinInfo


def _json_response(payload: dict[str, Any], status_code: int = 200) -> HttpResponse:
    return HttpResponse(
        status_code=status_code,
        body=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        elapsed_ms=5,
    )


def test_build_plex_headers_with_and_without_token() -> None:
    headers_without_token = build_plex_headers(client_id="client-abc-123")
    assert headers_without_token == {
        "Accept": "application/json",
        "X-Plex-Client-Identifier": "client-abc-123",
        "X-Plex-Product": "Plex Direct",
        "X-Plex-Version": "0.1.0",
        "X-Plex-Platform": "Android",
        "X-Plex-Device": "Kodi",
    }
    assert "X-Plex-Token" not in headers_without_token

    headers_with_token = build_plex_headers(
        client_id="client-abc-123",
        token="fake-user-token",
        version="0.2.0",
        platform="Linux",
    )
    assert headers_with_token["Accept"] == "application/json"
    assert headers_with_token["X-Plex-Client-Identifier"] == "client-abc-123"
    assert headers_with_token["X-Plex-Product"] == "Plex Direct"
    assert headers_with_token["X-Plex-Version"] == "0.2.0"
    assert headers_with_token["X-Plex-Platform"] == "Linux"
    assert headers_with_token["X-Plex-Device"] == "Kodi"
    assert headers_with_token["X-Plex-Token"] == "fake-user-token"


def test_create_pin_requests_short_4_char_pin() -> None:
    http_client = MagicMock()
    expires_iso = "2026-12-11T13:05:56Z"
    expected_epoch = datetime(2026, 12, 11, 13, 5, 56, tzinfo=timezone.utc).timestamp()
    http_client.request.return_value = _json_response(
        {
            "id": 42,
            "code": "AB12",
            "expiresAt": expires_iso,
            "authToken": None,
        },
        status_code=201,
    )

    auth = PlexAuthClient(http_client=http_client, client_id="client-xyz")
    pin = auth.create_pin(now=1700000000.0)

    assert pin == PinInfo(
        pin_id=42,
        code="AB12",
        expires_at=expected_epoch,
        auth_token=None,
    )

    http_client.request.assert_called_once()
    args, kwargs = http_client.request.call_args
    method = args[0] if len(args) > 0 else kwargs["method"]
    url = args[1] if len(args) > 1 else kwargs["url"]
    assert method.upper() == "POST"
    assert url == "https://plex.tv/api/v2/pins"

    req_headers = kwargs.get("headers") or {}
    assert req_headers["Accept"] == "application/json"
    assert req_headers["X-Plex-Client-Identifier"] == "client-xyz"

    data = kwargs.get("data")
    params = kwargs.get("params")
    if data is not None:
        assert b"strong=false" in data
    else:
        assert params == {"strong": "false"}


def test_check_pin_returns_none_then_token() -> None:
    http_client = MagicMock()
    http_client.request.side_effect = [
        _json_response({"id": 42, "code": "AB12", "authToken": None}),
        _json_response({"id": 42, "code": "AB12", "authToken": "authorized-tok"}),
    ]

    auth = PlexAuthClient(http_client=http_client, client_id="client-xyz")

    first = auth.check_pin(42, "AB12")
    second = auth.check_pin(42, "AB12")

    assert first is None
    assert second == "authorized-tok"

    assert http_client.request.call_count == 2
    for call in http_client.request.call_args_list:
        args, kwargs = call
        method = args[0] if len(args) > 0 else kwargs["method"]
        url = args[1] if len(args) > 1 else kwargs["url"]
        assert method.upper() == "GET"
        assert url == "https://plex.tv/api/v2/pins/42"
        assert kwargs.get("params") == {"code": "AB12"}
        assert kwargs.get("headers", {})["Accept"] == "application/json"


def test_resolve_or_create_pin_recovers_authorized_pending_pin() -> None:
    http_client = MagicMock()
    http_client.request.return_value = _json_response(
        {"id": 42, "code": "AB12", "authToken": "recovered-tok"}
    )

    auth = PlexAuthClient(http_client=http_client, client_id="client-xyz")
    pending = PinInfo(pin_id=42, code="AB12", expires_at=2000.0, auth_token=None)

    token, next_pin = auth.resolve_or_create_pin(pending, now=1500.0)

    assert token == "recovered-tok"
    assert next_pin is None
    http_client.request.assert_called_once()
    args, kwargs = http_client.request.call_args
    assert (args[0] if args else kwargs["method"]).upper() == "GET"
    assert (args[1] if len(args) > 1 else kwargs["url"]) == "https://plex.tv/api/v2/pins/42"


def test_resolve_or_create_pin_reuses_valid_unauthorized_pending_pin() -> None:
    http_client = MagicMock()
    http_client.request.return_value = _json_response(
        {"id": 42, "code": "AB12", "authToken": None}
    )

    auth = PlexAuthClient(http_client=http_client, client_id="client-xyz")
    pending = PinInfo(pin_id=42, code="AB12", expires_at=2000.0, auth_token=None)

    token, next_pin = auth.resolve_or_create_pin(pending, now=1500.0)

    assert token is None
    assert next_pin == pending
    http_client.request.assert_called_once()
    args, kwargs = http_client.request.call_args
    assert (args[0] if args else kwargs["method"]).upper() == "GET"


def test_resolve_or_create_pin_creates_new_pin_when_missing_or_expired() -> None:
    http_client = MagicMock()
    http_client.request.side_effect = [
        _json_response({"id": 101, "code": "CD34", "expiresIn": 900, "authToken": None}),
        _json_response({"id": 102, "code": "EF56", "expiresIn": 900, "authToken": None}),
        _json_response({"id": 103, "code": "GH78", "expiresIn": 900, "authToken": None}),
    ]

    auth = PlexAuthClient(http_client=http_client, client_id="client-xyz")

    token_missing, pin_missing = auth.resolve_or_create_pin(None, now=1000.0)
    assert token_missing is None
    assert pin_missing == PinInfo(pin_id=101, code="CD34", expires_at=1900.0, auth_token=None)

    expired_pin = PinInfo(pin_id=42, code="AB12", expires_at=1000.0, auth_token=None)
    token_exact, pin_exact = auth.resolve_or_create_pin(expired_pin, now=1000.0)
    assert token_exact is None
    assert pin_exact == PinInfo(pin_id=102, code="EF56", expires_at=1900.0, auth_token=None)

    token_past, pin_past = auth.resolve_or_create_pin(expired_pin, now=1001.0)
    assert token_past is None
    assert pin_past == PinInfo(pin_id=103, code="GH78", expires_at=1901.0, auth_token=None)

    assert http_client.request.call_count == 3
    for call in http_client.request.call_args_list:
        args, kwargs = call
        assert (args[0] if args else kwargs["method"]).upper() == "POST"
        assert (args[1] if len(args) > 1 else kwargs["url"]) == "https://plex.tv/api/v2/pins"


def test_create_pin_expiration_fallbacks_and_fractional_iso() -> None:
    http_client = MagicMock()
    http_client.request.side_effect = [
        _json_response(
            {
                "id": 1,
                "code": "AA11",
                "expiresAt": "2026-12-11T13:05:56.123456Z",
                "authToken": None,
            }
        ),
        _json_response({"id": 2, "code": "BB22", "expiresIn": 600, "authToken": None}),
        _json_response({"id": 3, "code": "CC33", "authToken": None}),
    ]

    auth = PlexAuthClient(http_client=http_client, client_id="client-xyz")

    pin_iso = auth.create_pin(now=1000.0)
    assert pin_iso.expires_at == pytest.approx(
        datetime(2026, 12, 11, 13, 5, 56, 123456, tzinfo=timezone.utc).timestamp()
    )

    pin_expires_in = auth.create_pin(now=1000.0)
    assert pin_expires_in.expires_at == 1600.0

    pin_default = auth.create_pin(now=1000.0)
    assert pin_default.expires_at == 1900.0
