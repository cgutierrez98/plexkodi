"""Plex.tv OAuth PIN authentication with Android background-kill recovery."""

from __future__ import annotations

import re
import time
import urllib.parse
from datetime import datetime, timezone
from typing import Any, Optional

from resources.lib.plex_direct.http_client import PlexHttpClient
from resources.lib.plex_direct.models import PinInfo, PlexHeaders

PLEX_PINS_URL = "https://plex.tv/api/v2/pins"
DEFAULT_PIN_TTL_SECONDS = 900.0
_FRACTIONAL_SECONDS_RE = re.compile(r"\.(\d+)")


def build_plex_headers(
    client_id: str,
    token: Optional[str] = None,
    version: str = "0.1.0",
    platform: str = "Android",
) -> dict[str, str]:
    """Build standard X-Plex-* headers for plex.tv and PMS API requests."""
    spec = PlexHeaders(client_id=client_id, version=version, platform=platform)
    headers = {
        "Accept": "application/json",
        "X-Plex-Client-Identifier": spec.client_id,
        "X-Plex-Product": spec.product,
        "X-Plex-Version": spec.version,
        "X-Plex-Platform": spec.platform,
        "X-Plex-Device": spec.device,
    }
    if token:
        headers["X-Plex-Token"] = token
    return headers


def _parse_iso_utc_timestamp(raw_value: Any) -> Optional[float]:
    """Parse an ISO-8601 UTC timestamp string into epoch seconds."""
    if not isinstance(raw_value, str):
        return None
    text = raw_value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    # Normalize fractional seconds to 6 digits so Python 3.8-3.10 fromisoformat accepts them.
    text = _FRACTIONAL_SECONDS_RE.sub(
        lambda match: "." + (match.group(1) + "000000")[:6],
        text,
        count=1,
    )
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _parse_expires_at(payload: dict[str, Any], now: float) -> float:
    """Resolve PIN expiration epoch seconds from expiresAt, expiresIn, or default TTL."""
    parsed_iso = _parse_iso_utc_timestamp(payload.get("expiresAt"))
    if parsed_iso is not None:
        return parsed_iso

    expires_in = payload.get("expiresIn")
    if expires_in is not None:
        try:
            return now + float(expires_in)
        except (TypeError, ValueError):
            pass

    return now + DEFAULT_PIN_TTL_SECONDS


class PlexAuthClient:
    """Client for Plex.tv 4-character PIN creation, polling, and recovery."""

    def __init__(self, http_client: PlexHttpClient, client_id: str) -> None:
        self._http_client = http_client
        self._client_id = client_id

    def create_pin(self, now: Optional[float] = None) -> PinInfo:
        """Request a new 4-character PIN from plex.tv."""
        current_now = time.time() if now is None else float(now)
        headers = build_plex_headers(self._client_id)
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        body = urllib.parse.urlencode({"strong": "false"}).encode("utf-8")

        response = self._http_client.request(
            "POST",
            PLEX_PINS_URL,
            headers=headers,
            data=body,
        )
        payload = response.json()
        raw_token = payload.get("authToken")
        auth_token = str(raw_token) if raw_token else None

        return PinInfo(
            pin_id=int(payload["id"]),
            code=str(payload["code"]),
            expires_at=_parse_expires_at(payload, current_now),
            auth_token=auth_token,
        )

    def check_pin(self, pin_id: int, code: str) -> Optional[str]:
        """Poll plex.tv for an auth token associated with an existing PIN."""
        response = self._http_client.request(
            "GET",
            f"{PLEX_PINS_URL}/{pin_id}",
            params={"code": code},
            headers=build_plex_headers(self._client_id),
        )
        payload = response.json()
        raw_token = payload.get("authToken")
        return str(raw_token) if raw_token else None

    def resolve_or_create_pin(
        self,
        pending: Optional[PinInfo],
        now: Optional[float] = None,
    ) -> tuple[Optional[str], Optional[PinInfo]]:
        """Recover a persisted pending PIN if valid, or create a fresh PIN."""
        current_now = time.time() if now is None else float(now)

        if pending is not None and pending.expires_at > current_now:
            token = self.check_pin(pending.pin_id, pending.code)
            if token is not None:
                return (token, None)
            return (None, pending)

        new_pin = self.create_pin(now=current_now)
        return (new_pin.auth_token, new_pin)
