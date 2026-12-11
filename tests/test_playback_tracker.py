from __future__ import annotations

from resources.lib.plex_direct.models import PendingPlayback
from resources.lib.plex_direct.playback_tracker import PlaybackAction, PlaybackTracker


def _make_pending_json(
    rating_key: str = "42",
    key: str = "/library/metadata/42",
    duration_ms: int = 100_000,
    base_url: str = "https://203-0-113-5.fakehash.plex.direct:32400",
    token: str = "fake-server-token",
    verify_ssl: bool = True,
    part_key: str = "/library/parts/420/1700000000/movie.mkv",
    created_at: float = 1_000.0,
) -> str:
    return PendingPlayback(
        rating_key=rating_key,
        key=key,
        duration_ms=duration_ms,
        base_url=base_url,
        token=token,
        verify_ssl=verify_ssl,
        part_key=part_key,
        created_at=created_at,
    ).to_json()


def test_try_claim_matches_part_key_and_rejects_stale_or_unrelated() -> None:
    tracker = PlaybackTracker()
    playing_url = (
        "https://203-0-113-5.fakehash.plex.direct:32400"
        "/library/parts/420/1700000000/movie.mkv?X-Plex-Token=fake-server-token|verifypeer=true"
    )

    # Malformed JSON -> inactive, returns []
    assert tracker.try_claim("{not-valid-json", playing_url, now=1_005.0) == []
    assert tracker.is_active is False

    # Missing required fields -> inactive, returns []
    assert tracker.try_claim('{"rating_key": "42"}', playing_url, now=1_005.0) == []
    assert tracker.is_active is False

    # Unrelated playing file -> inactive, returns []
    pending_json = _make_pending_json(created_at=1_000.0)
    assert (
        tracker.try_claim(
            pending_json,
            "https://example.invalid/other/video.mkv",
            now=1_005.0,
        )
        == []
    )
    assert tracker.is_active is False

    # Stale payload (older than 60s) -> inactive, returns []
    assert tracker.try_claim(pending_json, playing_url, now=1_060.1) == []
    assert tracker.is_active is False

    # Valid payload within 60s matching part_key -> activates and emits initial playing timeline
    actions = tracker.try_claim(pending_json, playing_url, now=1_010.0)
    assert tracker.is_active is True
    assert actions == [
        PlaybackAction(
            kind="timeline",
            state="playing",
            time_ms=0,
            duration_ms=100_000,
            rating_key="42",
            key="/library/metadata/42",
            base_url="https://203-0-113-5.fakehash.plex.direct:32400",
            token="fake-server-token",
            verify_ssl=True,
        )
    ]


def test_tick_updates_position_and_emits_timeline_every_20s() -> None:
    tracker = PlaybackTracker()
    playing_url = (
        "https://203-0-113-5.fakehash.plex.direct:32400"
        "/library/parts/420/1700000000/movie.mkv?X-Plex-Token=fake-server-token"
    )
    tracker.try_claim(_make_pending_json(created_at=1_000.0), playing_url, now=1_000.0)

    assert tracker.on_tick(position_ms=5_000, is_paused=False, now=1_005.0) == []
    assert tracker.last_position_ms == 5_000

    assert tracker.on_tick(position_ms=19_000, is_paused=False, now=1_019.0) == []
    assert tracker.last_position_ms == 19_000

    # Paused tick even past 20s must not emit playing timeline
    assert tracker.on_tick(position_ms=19_500, is_paused=True, now=1_025.0) == []
    assert tracker.last_position_ms == 19_500

    # Next unpaused tick at >= 20s emits playing timeline
    actions = tracker.on_tick(position_ms=20_000, is_paused=False, now=1_020.0)
    assert len(actions) == 1
    assert actions[0].kind == "timeline"
    assert actions[0].state == "playing"
    assert actions[0].time_ms == 20_000
    assert tracker.last_position_ms == 20_000

    # Negative positions from player glitches do not clobber last_position_ms
    assert tracker.on_tick(position_ms=-1, is_paused=False, now=1_025.0) == []
    assert tracker.last_position_ms == 20_000


def test_pause_resume_and_seek_emit_immediate_timeline() -> None:
    tracker = PlaybackTracker()
    playing_url = "https://203-0-113-5.fakehash.plex.direct:32400/library/parts/420/1700000000/movie.mkv"

    # Inactive tracker ignores events cleanly
    assert tracker.on_pause(now=1_001.0) == []
    assert tracker.on_resume(now=1_002.0) == []
    assert tracker.on_seek(position_ms=45_000, now=1_003.0) == []

    tracker.try_claim(_make_pending_json(created_at=1_000.0), playing_url, now=1_000.0)
    tracker.on_tick(position_ms=12_000, is_paused=False, now=1_012.0)

    pause_actions = tracker.on_pause(now=1_013.0)
    assert len(pause_actions) == 1
    assert pause_actions[0].kind == "timeline"
    assert pause_actions[0].state == "paused"
    assert pause_actions[0].time_ms == 12_000

    resume_actions = tracker.on_resume(now=1_015.0)
    assert len(resume_actions) == 1
    assert resume_actions[0].kind == "timeline"
    assert resume_actions[0].state == "playing"
    assert resume_actions[0].time_ms == 12_000

    seek_actions = tracker.on_seek(position_ms=45_000, now=1_016.0)
    assert tracker.last_position_ms == 45_000
    assert len(seek_actions) == 1
    assert seek_actions[0].kind == "timeline"
    assert seek_actions[0].state == "playing"
    assert seek_actions[0].time_ms == 45_000


def test_stop_at_92_percent_uses_last_position_and_scrobbles() -> None:
    tracker = PlaybackTracker()
    playing_url = "https://203-0-113-5.fakehash.plex.direct:32400/library/parts/420/1700000000/movie.mkv"
    tracker.try_claim(
        _make_pending_json(duration_ms=100_000, created_at=1_000.0),
        playing_url,
        now=1_000.0,
    )
    tracker.on_tick(position_ms=92_000, is_paused=False, now=1_010.0)

    actions = tracker.on_stop(ended=False, now=1_011.0)
    assert tracker.is_active is False
    assert actions == [
        PlaybackAction(
            kind="timeline",
            state="stopped",
            time_ms=92_000,
            duration_ms=100_000,
            rating_key="42",
            key="/library/metadata/42",
            base_url="https://203-0-113-5.fakehash.plex.direct:32400",
            token="fake-server-token",
            verify_ssl=True,
        ),
        PlaybackAction(
            kind="scrobble",
            state=None,
            time_ms=92_000,
            duration_ms=100_000,
            rating_key="42",
            key="/library/metadata/42",
            base_url="https://203-0-113-5.fakehash.plex.direct:32400",
            token="fake-server-token",
            verify_ssl=True,
        ),
    ]
    # Subsequent stop on inactive tracker emits nothing
    assert tracker.on_stop(ended=False, now=1_012.0) == []


def test_stop_at_50_percent_does_not_scrobble() -> None:
    tracker = PlaybackTracker()
    playing_url = "https://203-0-113-5.fakehash.plex.direct:32400/library/parts/420/1700000000/movie.mkv"
    tracker.try_claim(
        _make_pending_json(duration_ms=100_000, created_at=1_000.0),
        playing_url,
        now=1_000.0,
    )
    tracker.on_tick(position_ms=50_000, is_paused=False, now=1_010.0)

    actions = tracker.on_stop(ended=False, now=1_011.0)
    assert tracker.is_active is False
    assert len(actions) == 1
    assert actions[0].kind == "timeline"
    assert actions[0].state == "stopped"
    assert actions[0].time_ms == 50_000


def test_ended_past_start_scrobbles_and_zero_duration_is_safe() -> None:
    playing_url = "https://203-0-113-5.fakehash.plex.direct:32400/library/parts/420/1700000000/movie.mkv"

    # Zero duration with ended=False must not raise ZeroDivisionError and must not scrobble
    tracker = PlaybackTracker()
    tracker.try_claim(
        _make_pending_json(duration_ms=0, created_at=1_000.0),
        playing_url,
        now=1_000.0,
    )
    tracker.on_tick(position_ms=15_000, is_paused=False, now=1_005.0)
    stopped_actions = tracker.on_stop(ended=False, now=1_006.0)
    assert len(stopped_actions) == 1
    assert stopped_actions[0].kind == "timeline"
    assert stopped_actions[0].state == "stopped"
    assert stopped_actions[0].time_ms == 15_000

    # Zero duration with ended=True and last_position_ms > 0 emits stopped + scrobble safely
    tracker.try_claim(
        _make_pending_json(duration_ms=0, created_at=2_000.0),
        playing_url,
        now=2_000.0,
    )
    tracker.on_tick(position_ms=15_000, is_paused=False, now=2_005.0)
    ended_actions = tracker.on_stop(ended=True, now=2_006.0)
    assert [a.kind for a in ended_actions] == ["timeline", "scrobble"]
    assert ended_actions[0].state == "stopped"
    assert ended_actions[0].time_ms == 15_000

    # ended=True at 0ms (never progressed past start) should not scrobble
    tracker.try_claim(
        _make_pending_json(duration_ms=100_000, created_at=3_000.0),
        playing_url,
        now=3_000.0,
    )
    zero_pos_ended = tracker.on_stop(ended=True, now=3_001.0)
    assert len(zero_pos_ended) == 1
    assert zero_pos_ended[0].kind == "timeline"
    assert zero_pos_ended[0].state == "stopped"
