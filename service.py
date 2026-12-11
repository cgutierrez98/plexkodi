"""Background Kodi playback sync service for Plex timeline and scrobble."""

from __future__ import annotations

import os
import sys
import time as time_mod
from typing import Any, Callable, Optional

_ADDON_ROOT = os.path.dirname(os.path.abspath(__file__))
if _ADDON_ROOT not in sys.path:
    sys.path.insert(0, _ADDON_ROOT)

import xbmc

from resources.lib.kodi_settings import KodiSettings
from resources.lib.plex_direct.auth import build_plex_headers
from resources.lib.plex_direct.http_client import PlexHttpClient
from resources.lib.plex_direct.playback_tracker import PlaybackAction, PlaybackTracker
from resources.lib.plex_direct.plex_client import PLEX_LIBRARY_IDENTIFIER


class PlexPlayer(xbmc.Player):
    """xbmc.Player subclass forwarding Plex Direct playback events to PlaybackTracker."""

    def __init__(
        self,
        settings: Optional[KodiSettings] = None,
        tracker: Optional[PlaybackTracker] = None,
        http_client: Optional[PlexHttpClient] = None,
        now_fn: Optional[Callable[[], float]] = None,
    ) -> None:
        super().__init__()
        self._settings = settings if settings is not None else KodiSettings()
        self._client_id = self._settings.get_client_id()
        self._tracker = (
            tracker
            if tracker is not None
            else PlaybackTracker(
                sync_interval_s=float(self._settings.get_sync_interval_s()),
                scrobble_threshold_pct=self._settings.get_scrobble_threshold_pct(),
            )
        )
        self._http_client = (
            http_client
            if http_client is not None
            else PlexHttpClient(
                default_headers=build_plex_headers(self._client_id),
                timeout_s=5.0,
            )
        )
        self._now = now_fn if now_fn is not None else time_mod.time
        self._is_paused = False

    def _execute_action(self, action: PlaybackAction) -> None:
        base = action.base_url.rstrip("/")
        headers = build_plex_headers(self._client_id, token=action.token)
        if action.kind == "timeline":
            resp = self._http_client.request(
                "POST",
                f"{base}/:/timeline",
                params={
                    "ratingKey": action.rating_key,
                    "key": action.key,
                    "state": action.state,
                    "time": action.time_ms,
                    "duration": action.duration_ms,
                    "X-Plex-Token": action.token,
                },
                headers=headers,
                verify_ssl=action.verify_ssl,
            )
        elif action.kind == "scrobble":
            resp = self._http_client.request(
                "PUT",
                f"{base}/:/scrobble",
                params={
                    "key": action.rating_key,
                    "identifier": PLEX_LIBRARY_IDENTIFIER,
                },
                headers=headers,
                verify_ssl=action.verify_ssl,
            )
        else:
            return

        if not (200 <= resp.status_code < 300):
            xbmc.log(
                f"[Plex Direct Service] Sync {action.kind} returned HTTP {resp.status_code}",
                xbmc.LOGWARNING,
            )

    def _dispatch_actions(self, actions: list[PlaybackAction]) -> None:
        for action in actions:
            try:
                self._execute_action(action)
            except Exception as exc:
                xbmc.log(
                    f"[Plex Direct Service] Sync {action.kind} failed: {exc}",
                    xbmc.LOGWARNING,
                )

    def _handle_playback_start(self) -> None:
        try:
            pending_json = self._settings.get_pending_playback()
            if not pending_json:
                return
            playing_file = str(self.getPlayingFile() or "")
            if not playing_file:
                return
            actions = self._tracker.try_claim(
                pending_json=pending_json,
                playing_file=playing_file,
                now=self._now(),
            )
            if actions:
                self._is_paused = False
                self._settings.clear_pending_playback()
                self._dispatch_actions(actions)
        except Exception as exc:
            xbmc.log(f"[Plex Direct Service] Playback start error: {exc}", xbmc.LOGWARNING)

    def onAVStarted(self) -> None:
        """Handle AV stream initialization in Kodi."""
        self._handle_playback_start()

    def onPlayBackStarted(self) -> None:
        """Fallback playback-started hook when Kodi emits it before or after AV start."""
        self._handle_playback_start()

    def onPlayBackPaused(self) -> None:
        """Handle player pause by emitting an immediate paused timeline."""
        try:
            self._is_paused = True
            self._dispatch_actions(self._tracker.on_pause(now=self._now()))
        except Exception as exc:
            xbmc.log(f"[Plex Direct Service] Pause sync error: {exc}", xbmc.LOGWARNING)

    def onPlayBackResumed(self) -> None:
        """Handle player resume by emitting an immediate playing timeline."""
        try:
            self._is_paused = False
            self._dispatch_actions(self._tracker.on_resume(now=self._now()))
        except Exception as exc:
            xbmc.log(f"[Plex Direct Service] Resume sync error: {exc}", xbmc.LOGWARNING)

    def onPlayBackSeek(self, time: int, seekOffset: int = 0) -> None:
        """Handle seek events (Kodi supplies target time in milliseconds)."""
        _ = seekOffset
        try:
            position_ms = int(time) if time is not None else -1
            self._dispatch_actions(
                self._tracker.on_seek(position_ms=position_ms, now=self._now())
            )
        except Exception as exc:
            xbmc.log(f"[Plex Direct Service] Seek sync error: {exc}", xbmc.LOGWARNING)

    def onPlayBackStopped(self) -> None:
        """Handle user-initiated stop by flushing timeline and conditional scrobble."""
        try:
            self._is_paused = False
            self._dispatch_actions(self._tracker.on_stop(ended=False, now=self._now()))
        except Exception as exc:
            xbmc.log(f"[Plex Direct Service] Stop sync error: {exc}", xbmc.LOGWARNING)

    def onPlayBackEnded(self) -> None:
        """Handle natural end of playback by flushing timeline and scrobble."""
        try:
            self._is_paused = False
            self._dispatch_actions(self._tracker.on_stop(ended=True, now=self._now()))
        except Exception as exc:
            xbmc.log(f"[Plex Direct Service] End sync error: {exc}", xbmc.LOGWARNING)

    def onPlayBackError(self) -> None:
        """Handle playback errors by resetting tracker and flushing stopped timeline."""
        self.onPlayBackStopped()

    def poll_tick(self) -> None:
        """Sample current playback position and emit periodic timeline updates."""
        if not self._tracker.is_active:
            return
        try:
            if not self.isPlayingVideo():
                return
            position_ms = int(float(self.getTime()) * 1000)
            actions = self._tracker.on_tick(
                position_ms=position_ms,
                is_paused=self._is_paused,
                now=self._now(),
            )
            if actions:
                self._dispatch_actions(actions)
        except Exception as exc:
            xbmc.log(f"[Plex Direct Service] Tick poll error: {exc}", xbmc.LOGWARNING)


def run_service(
    monitor: Optional[Any] = None,
    player: Optional[PlexPlayer] = None,
) -> None:
    """Run the Kodi background monitor loop until shutdown abort is requested."""
    active_monitor = monitor if monitor is not None else xbmc.Monitor()
    active_player = player if player is not None else PlexPlayer()

    while not active_monitor.waitForAbort(1):
        try:
            active_player.poll_tick()
        except Exception as exc:
            xbmc.log(f"[Plex Direct Service] Loop tick error: {exc}", xbmc.LOGWARNING)


if __name__ == "__main__":
    run_service()
