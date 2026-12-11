"""Thin Kodi settings and Window(10000) property adapter for Plex Direct."""

from __future__ import annotations

import uuid
from typing import Any, Optional

import xbmcaddon
import xbmcgui

from resources.lib.plex_direct.connection import ConnectionCache
from resources.lib.plex_direct.models import PendingPlayback, PinInfo

ADDON_ID = "plugin.video.plex_direct"
HOME_WINDOW_ID = 10000
PROP_CONNECTION_CACHE = "plex_direct.connection_cache"
PROP_PENDING_PLAYBACK = "plex_direct.pending_playback"
CONNECTION_CACHE_TTL_S = 300.0
VALID_SSL_MODES = ("auto", "strict", "insecure")


class KodiSettings:
    """Adapter around xbmcaddon.Addon settings and xbmcgui.Window(10000) cache properties."""

    def __init__(
        self,
        addon: Optional[Any] = None,
        window: Optional[Any] = None,
    ) -> None:
        self._addon = addon if addon is not None else xbmcaddon.Addon()
        self._window = window if window is not None else xbmcgui.Window(HOME_WINDOW_ID)

    def _get_str(self, key: str, default: str = "") -> str:
        raw = self._addon.getSetting(key)
        if raw is None:
            return default
        text = str(raw).strip()
        return text if text else default

    def _set_str(self, key: str, value: str) -> None:
        self._addon.setSetting(key, str(value))

    def _get_int(self, key: str, default: int) -> int:
        raw = self._get_str(key)
        if not raw:
            return default
        try:
            return int(float(raw))
        except (TypeError, ValueError):
            return default

    def _get_float(self, key: str, default: float) -> float:
        raw = self._get_str(key)
        if not raw:
            return default
        try:
            return float(raw)
        except (TypeError, ValueError):
            return default

    def _get_bool(self, key: str, default: bool) -> bool:
        raw = self._get_str(key).lower()
        if not raw:
            return default
        if raw in ("true", "1", "yes"):
            return True
        if raw in ("false", "0", "no"):
            return False
        return default

    def _clear_window_property(self, key: str) -> None:
        clear_fn = getattr(self._window, "clearProperty", None)
        if callable(clear_fn):
            clear_fn(key)
        else:
            self._window.setProperty(key, "")

    def get_client_id(self) -> str:
        """Return persisted client UUID4, generating and saving one on first read."""
        cid = self._get_str("client_id")
        if cid:
            return cid
        cid = str(uuid.uuid4())
        self._set_str("client_id", cid)
        return cid

    def get_account_token(self) -> str:
        """Return stored plex.tv account token."""
        return self._get_str("plex_account_token")

    def set_account_token(self, token: str) -> None:
        """Persist plex.tv account token."""
        self._set_str("plex_account_token", token.strip())

    def get_manual_token(self) -> str:
        """Return optional manual X-Plex-Token configured by the user."""
        return self._get_str("manual_token")

    def get_effective_account_token(self) -> str:
        """Return the account token, falling back to manual_token if configured."""
        return self.get_account_token() or self.get_manual_token()

    def is_authenticated(self) -> bool:
        """Whether either an OAuth account token or a manual token is available."""
        return bool(self.get_effective_account_token())

    def get_preferred_server_id(self) -> str:
        """Return saved preferred Plex server machine identifier."""
        return self._get_str("preferred_server_id")

    def get_preferred_server_name(self) -> str:
        """Return saved preferred Plex server display name."""
        return self._get_str("preferred_server_name")

    def set_preferred_server(self, machine_id: str, name: str) -> None:
        """Persist preferred server machine identifier and display name."""
        self._set_str("preferred_server_id", machine_id.strip())
        self._set_str("preferred_server_name", name.strip())

    def get_manual_server_url(self) -> str:
        """Return optional manual PMS URL."""
        return self._get_str("manual_server_url")

    def get_connection_timeout_s(self) -> float:
        """Return connection probe timeout in seconds (minimum 1.0)."""
        return max(1.0, self._get_float("connection_timeout_s", 3.0))

    def get_ssl_mode(self) -> str:
        """Return validated SSL mode ('auto', 'strict', or 'insecure')."""
        mode = self._get_str("ssl_mode", "auto").lower()
        return mode if mode in VALID_SSL_MODES else "auto"

    def get_allow_relay(self) -> bool:
        """Whether Plex Relay routes are permitted as a last resort."""
        return self._get_bool("allow_relay", True)

    def get_page_size(self) -> int:
        """Return pagination page size (minimum 1)."""
        return max(1, self._get_int("page_size", 100))

    def get_scrobble_threshold_pct(self) -> int:
        """Return watched threshold percentage clamped between 1 and 100."""
        pct = self._get_int("scrobble_threshold_pct", 90)
        return max(1, min(100, pct))

    def get_sync_interval_s(self) -> int:
        """Return playback timeline sync interval in seconds (minimum 1)."""
        return max(1, self._get_int("sync_interval_s", 20))

    def get_load_external_subtitles(self) -> bool:
        """Whether external subtitle streams should be passed to Kodi Player."""
        return self._get_bool("load_external_subtitles", True)

    def get_pending_pin(self) -> Optional[PinInfo]:
        """Load persisted pending OAuth PIN info, or None if missing/invalid."""
        raw_id = self._get_str("pending_pin_id")
        code = self._get_str("pending_pin_code")
        raw_exp = self._get_str("pending_pin_expires")
        if not raw_id or not code or not raw_exp:
            return None
        try:
            return PinInfo(
                pin_id=int(raw_id),
                code=code,
                expires_at=float(raw_exp),
                auth_token=None,
            )
        except (TypeError, ValueError):
            return None

    def set_pending_pin(self, pin: PinInfo) -> None:
        """Persist pending OAuth PIN details for Android background-kill recovery."""
        self._set_str("pending_pin_id", str(pin.pin_id))
        self._set_str("pending_pin_code", pin.code)
        self._set_str("pending_pin_expires", str(pin.expires_at))

    def clear_pending_pin(self) -> None:
        """Clear persisted pending OAuth PIN details."""
        self._set_str("pending_pin_id", "")
        self._set_str("pending_pin_code", "")
        self._set_str("pending_pin_expires", "")

    def clear_auth(self) -> None:
        """Clear account auth, preferred server, pending PIN, and connection cache."""
        self._set_str("plex_account_token", "")
        self._set_str("preferred_server_id", "")
        self._set_str("preferred_server_name", "")
        self.clear_pending_pin()
        self.clear_connection_cache()

    def get_connection_cache(self) -> ConnectionCache:
        """Hydrate ConnectionCache from Window(10000) property."""
        cache = ConnectionCache(ttl_s=CONNECTION_CACHE_TTL_S)
        raw = self._window.getProperty(PROP_CONNECTION_CACHE)
        if raw:
            cache.from_json(raw)
        return cache

    def save_connection_cache(self, cache: ConnectionCache) -> None:
        """Persist ConnectionCache JSON into Window(10000)."""
        self._window.setProperty(PROP_CONNECTION_CACHE, cache.to_json())

    def clear_connection_cache(self) -> None:
        """Clear cached connection property from Window(10000)."""
        self._clear_window_property(PROP_CONNECTION_CACHE)

    def set_pending_playback(self, pending: PendingPlayback) -> None:
        """Store pending playback context in Window(10000) for the sync service."""
        self._window.setProperty(PROP_PENDING_PLAYBACK, pending.to_json())

    def get_pending_playback(self) -> str:
        """Read raw pending playback JSON from Window(10000)."""
        return self._window.getProperty(PROP_PENDING_PLAYBACK) or ""

    def clear_pending_playback(self) -> None:
        """Remove pending playback property from Window(10000)."""
        self._clear_window_property(PROP_PENDING_PLAYBACK)

    def get_string(self, string_id: int, default: str = "") -> str:
        """Return localized string from strings.po or fallback default."""
        val = self._addon.getLocalizedString(int(string_id))
        if isinstance(val, str) and val:
            return val
        return default

    def open_settings(self) -> None:
        """Open Kodi's add-on settings dialog."""
        self._addon.openSettings()

    def get_icon(self) -> str:
        """Return add-on icon path."""
        try:
            return str(self._addon.getAddonInfo("icon") or "")
        except Exception:
            return ""

    def get_fanart(self) -> str:
        """Return add-on fanart path."""
        try:
            return str(self._addon.getAddonInfo("fanart") or "")
        except Exception:
            return ""
