"""Pure-Python playback sync state machine for Plex timeline and scrobble actions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from resources.lib.plex_direct.models import PendingPlayback


@dataclass(frozen=True)
class PlaybackAction:
    """An outbound Plex playback sync action emitted by PlaybackTracker."""

    kind: str
    state: Optional[str]
    time_ms: int
    duration_ms: int
    rating_key: str
    key: str
    base_url: str
    token: str
    verify_ssl: bool


def _build_action(
    pending: PendingPlayback,
    kind: str,
    state: Optional[str],
    time_ms: int,
) -> PlaybackAction:
    return PlaybackAction(
        kind=kind,
        state=state,
        time_ms=time_ms,
        duration_ms=pending.duration_ms,
        rating_key=pending.rating_key,
        key=pending.key,
        base_url=pending.base_url,
        token=pending.token,
        verify_ssl=pending.verify_ssl,
    )


class PlaybackTracker:
    """Deterministic state machine translating Kodi player events into Plex sync actions."""

    def __init__(
        self,
        sync_interval_s: float = 20.0,
        scrobble_threshold_pct: int = 90,
        match_window_s: float = 60.0,
    ) -> None:
        self._sync_interval_s = sync_interval_s
        self._scrobble_threshold_pct = scrobble_threshold_pct
        self._match_window_s = match_window_s
        self._pending: Optional[PendingPlayback] = None
        self._last_position_ms: int = 0
        self._last_sync_at: float = 0.0
        self._is_paused: bool = False

    @property
    def is_active(self) -> bool:
        """Whether a Plex playback session is currently being tracked."""
        return self._pending is not None

    @property
    def last_position_ms(self) -> int:
        """Most recent valid playback position in milliseconds."""
        return self._last_position_ms

    def _reset(self) -> None:
        self._pending = None
        self._last_position_ms = 0
        self._last_sync_at = 0.0
        self._is_paused = False

    def _should_scrobble(
        self,
        pending: PendingPlayback,
        position_ms: int,
        ended: bool,
    ) -> bool:
        if ended and position_ms > 0:
            return True
        if pending.duration_ms <= 0:
            return False
        return position_ms * 100 >= pending.duration_ms * self._scrobble_threshold_pct

    def try_claim(
        self,
        pending_json: str,
        playing_file: str,
        now: float,
    ) -> list[PlaybackAction]:
        """Claim a pending Plex playback payload if valid, fresh, and matching playing_file."""
        if not pending_json or not playing_file:
            return []

        try:
            pending = PendingPlayback.from_json(pending_json)
        except (ValueError, TypeError, KeyError):
            return []

        if not pending.part_key or pending.part_key not in playing_file:
            return []

        if (now - pending.created_at) > self._match_window_s:
            return []

        self._pending = pending
        self._last_position_ms = 0
        self._last_sync_at = now
        self._is_paused = False
        return [_build_action(pending, kind="timeline", state="playing", time_ms=0)]

    def on_tick(
        self,
        position_ms: int,
        is_paused: bool,
        now: float,
    ) -> list[PlaybackAction]:
        """Record current playback position and emit periodic playing timelines."""
        if self._pending is None:
            return []

        if position_ms >= 0:
            self._last_position_ms = int(position_ms)

        self._is_paused = bool(is_paused)
        if self._is_paused:
            return []

        if (now - self._last_sync_at) >= self._sync_interval_s:
            self._last_sync_at = now
            return [
                _build_action(
                    self._pending,
                    kind="timeline",
                    state="playing",
                    time_ms=self._last_position_ms,
                )
            ]
        return []

    def on_pause(self, now: float) -> list[PlaybackAction]:
        """Handle player pause by emitting an immediate paused timeline."""
        if self._pending is None:
            return []

        self._is_paused = True
        self._last_sync_at = now
        return [
            _build_action(
                self._pending,
                kind="timeline",
                state="paused",
                time_ms=self._last_position_ms,
            )
        ]

    def on_resume(self, now: float) -> list[PlaybackAction]:
        """Handle player resume by emitting an immediate playing timeline."""
        if self._pending is None:
            return []

        self._is_paused = False
        self._last_sync_at = now
        return [
            _build_action(
                self._pending,
                kind="timeline",
                state="playing",
                time_ms=self._last_position_ms,
            )
        ]

    def on_seek(self, position_ms: int, now: float) -> list[PlaybackAction]:
        """Update playback position on seek and emit an immediate timeline."""
        if self._pending is None:
            return []

        if position_ms >= 0:
            self._last_position_ms = int(position_ms)

        self._last_sync_at = now
        state = "paused" if self._is_paused else "playing"
        return [
            _build_action(
                self._pending,
                kind="timeline",
                state=state,
                time_ms=self._last_position_ms,
            )
        ]

    def on_stop(self, ended: bool, now: float) -> list[PlaybackAction]:
        """Finalize playback, emit stopped timeline (and scrobble if qualified), and reset."""
        _ = now
        if self._pending is None:
            return []

        pending = self._pending
        position_ms = self._last_position_ms
        self._reset()

        actions = [
            _build_action(
                pending,
                kind="timeline",
                state="stopped",
                time_ms=position_ms,
            )
        ]
        if self._should_scrobble(pending, position_ms, ended):
            actions.append(
                _build_action(
                    pending,
                    kind="scrobble",
                    state=None,
                    time_ms=position_ms,
                )
            )
        return actions
