"""Kodi 21.2 video plugin source router for plugin.video.plex_direct."""

from __future__ import annotations

import os
import sys
import time
import urllib.parse
from typing import Any, Optional

_ADDON_ROOT = os.path.dirname(os.path.abspath(__file__))
if _ADDON_ROOT not in sys.path:
    sys.path.insert(0, _ADDON_ROOT)

import xbmc
import xbmcgui
import xbmcplugin

from resources.lib.kodi_settings import KodiSettings
from resources.lib.kodi_ui import (
    ADDON_TITLE,
    build_directory_listitem,
    build_media_listitem,
    create_progress_dialog,
    format_connection_status,
    localize,
    notify,
    prompt_search,
    select_media_version,
    select_option,
)
from resources.lib.plex_direct.auth import PlexAuthClient, build_plex_headers
from resources.lib.plex_direct.connection import ConnectionCache, ConnectionResolver
from resources.lib.plex_direct.http_client import HttpError, PlexHttpClient
from resources.lib.plex_direct.models import MediaItem, PendingPlayback
from resources.lib.plex_direct.plex_client import PlexClient

PIN_POLL_TIMEOUT_S = 300.0
PIN_POLL_INTERVAL_S = 2.0

_CONTENT_MAP = {
    "movie": "movies",
    "show": "tvshows",
    "season": "seasons",
    "episode": "episodes",
}


def _plugin_url(base_url: str, **params: Any) -> str:
    clean_base = base_url.split("?", 1)[0]
    filtered = {k: str(v) for k, v in params.items() if v is not None}
    return f"{clean_base}?{urllib.parse.urlencode(filtered)}"


def _parse_query(raw_query: str) -> dict[str, str]:
    parsed = urllib.parse.parse_qs(raw_query.lstrip("?"), keep_blank_values=False)
    return {key: values[0] for key, values in parsed.items() if values}


def _build_client(settings: KodiSettings) -> tuple[PlexClient, ConnectionCache, ConnectionResolver]:
    client_id = settings.get_client_id()
    http_client = PlexHttpClient(
        default_headers=build_plex_headers(client_id),
        timeout_s=10.0,
    )
    resolver = ConnectionResolver(
        http_client=http_client,
        client_id=client_id,
        timeout_s=settings.get_connection_timeout_s(),
        ssl_mode=settings.get_ssl_mode(),
        allow_relay=settings.get_allow_relay(),
    )
    cache = settings.get_connection_cache()
    client = PlexClient(
        http_client=http_client,
        resolver=resolver,
        cache=cache,
        account_token=settings.get_effective_account_token(),
        preferred_machine_id=settings.get_preferred_server_id(),
        manual_url=settings.get_manual_server_url(),
        manual_token=settings.get_manual_token(),
        client_id=client_id,
    )
    return client, cache, resolver


def _infer_content_type(items: list[MediaItem]) -> str:
    types = {item.item_type for item in items if item.item_type}
    if len(types) == 1:
        only_type = next(iter(types))
        return _CONTENT_MAP.get(only_type, "videos")
    return "videos"


def _add_directory_entry(
    handle: int,
    url: str,
    label: str,
    thumb_url: str = "",
    fanart_url: str = "",
    is_folder: bool = True,
) -> None:
    li = build_directory_listitem(
        label=label,
        thumb_url=thumb_url,
        fanart_url=fanart_url,
        is_playable=False,
    )
    xbmcplugin.addDirectoryItem(handle, url, li, isFolder=is_folder)


def _render_media_items(
    handle: int,
    base_url: str,
    client: PlexClient,
    cache: ConnectionCache,
    settings: KodiSettings,
    items: list[MediaItem],
    show_prefix: bool = False,
) -> None:
    conn = client.get_connection()
    settings.save_connection_cache(cache)

    xbmcplugin.setContent(handle, _infer_content_type(items))
    scrobble_label = localize(settings, 30108)
    unscrobble_label = localize(settings, 30109)

    for item in items:
        thumb_url = client.build_art_url(conn, item.thumb, 500, 750)
        fanart_url = client.build_art_url(conn, item.art, 1280, 720)
        if item.item_type in ("movie", "episode"):
            is_playable = True
            is_folder = False
            item_url = _plugin_url(base_url, action="play", rating_key=item.rating_key)
            context_actions = [
                (
                    scrobble_label,
                    f"RunPlugin({_plugin_url(base_url, action='scrobble', rating_key=item.rating_key)})",
                ),
                (
                    unscrobble_label,
                    f"RunPlugin({_plugin_url(base_url, action='unscrobble', rating_key=item.rating_key)})",
                ),
            ]
        else:
            is_playable = False
            is_folder = True
            item_url = _plugin_url(base_url, action="children", rating_key=item.rating_key)
            context_actions = None

        li = build_media_listitem(
            item=item,
            play_url=item_url,
            thumb_url=thumb_url,
            fanart_url=fanart_url,
            context_actions=context_actions,
            is_playable=is_playable,
            show_prefix=show_prefix,
        )
        xbmcplugin.addDirectoryItem(handle, item_url, li, isFolder=is_folder)


def _handle_root(handle: int, base_url: str, settings: KodiSettings) -> None:
    icon = settings.get_icon()
    fanart = settings.get_fanart()

    if not settings.is_authenticated():
        xbmcplugin.setContent(handle, "files")
        _add_directory_entry(
            handle,
            _plugin_url(base_url, action="login"),
            localize(settings, 30100),
            thumb_url=icon,
            fanart_url=fanart,
            is_folder=False,
        )
        _add_directory_entry(
            handle,
            _plugin_url(base_url, action="settings"),
            localize(settings, 30101),
            thumb_url=icon,
            fanart_url=fanart,
            is_folder=False,
        )
        xbmcplugin.endOfDirectory(handle, succeeded=True)
        return

    client, cache, _ = _build_client(settings)
    try:
        sections = client.get_sections()
        conn = client.get_connection()
        settings.save_connection_cache(cache)
    except (HttpError, RuntimeError) as exc:
        xbmc.log(f"[Plex Direct] Root connection failed: {exc}", xbmc.LOGWARNING)
        notify(
            localize(settings, 30126).format(error=exc),
            icon=xbmcgui.NOTIFICATION_WARNING,
        )
        xbmcplugin.setContent(handle, "files")
        _add_directory_entry(
            handle,
            _plugin_url(base_url, action="reconnect"),
            localize(settings, 30131),
            thumb_url=icon,
            fanart_url=fanart,
            is_folder=False,
        )
        _add_directory_entry(
            handle,
            _plugin_url(base_url, action="switch_server"),
            localize(settings, 30105),
            thumb_url=icon,
            fanart_url=fanart,
            is_folder=False,
        )
        _add_directory_entry(
            handle,
            _plugin_url(base_url, action="settings"),
            localize(settings, 30101),
            thumb_url=icon,
            fanart_url=fanart,
            is_folder=False,
        )
        xbmcplugin.endOfDirectory(handle, succeeded=True)
        return

    xbmcplugin.setContent(handle, "videos")
    status_prefix = format_connection_status(
        conn.kind,
        conn.latency_ms,
        conn.server_name,
        settings=settings,
    )
    status_label = f"{status_prefix} — {localize(settings, 30106)}"
    _add_directory_entry(
        handle,
        _plugin_url(base_url, action="reconnect"),
        status_label,
        thumb_url=icon,
        fanart_url=fanart,
        is_folder=False,
    )
    _add_directory_entry(
        handle,
        _plugin_url(base_url, action="continue_watching"),
        localize(settings, 30102),
        thumb_url=icon,
        fanart_url=fanart,
        is_folder=True,
    )
    _add_directory_entry(
        handle,
        _plugin_url(base_url, action="recently_added"),
        localize(settings, 30103),
        thumb_url=icon,
        fanart_url=fanart,
        is_folder=True,
    )
    for sec in sections:
        sec_thumb = client.build_art_url(conn, sec.thumb, 500, 750) or icon
        sec_fanart = client.build_art_url(conn, sec.art, 1280, 720) or fanart
        _add_directory_entry(
            handle,
            _plugin_url(base_url, action="section", section_id=sec.section_id, offset="0"),
            sec.title,
            thumb_url=sec_thumb,
            fanart_url=sec_fanart,
            is_folder=True,
        )
    _add_directory_entry(
        handle,
        _plugin_url(base_url, action="search"),
        localize(settings, 30104),
        thumb_url=icon,
        fanart_url=fanart,
        is_folder=True,
    )
    _add_directory_entry(
        handle,
        _plugin_url(base_url, action="switch_server"),
        localize(settings, 30105),
        thumb_url=icon,
        fanart_url=fanart,
        is_folder=False,
    )
    _add_directory_entry(
        handle,
        _plugin_url(base_url, action="settings"),
        localize(settings, 30101),
        thumb_url=icon,
        fanart_url=fanart,
        is_folder=False,
    )
    xbmcplugin.endOfDirectory(handle, succeeded=True)


def _complete_login(settings: KodiSettings, token: str) -> None:
    settings.set_account_token(token)
    settings.clear_pending_pin()
    settings.clear_connection_cache()
    notify(localize(settings, 30120))
    xbmc.executebuiltin("Container.Refresh")


def _handle_login(settings: KodiSettings) -> None:
    client_id = settings.get_client_id()
    http_client = PlexHttpClient(
        default_headers=build_plex_headers(client_id),
        timeout_s=10.0,
    )
    auth_client = PlexAuthClient(http_client=http_client, client_id=client_id)
    pending = settings.get_pending_pin()

    try:
        try:
            token, active_pin = auth_client.resolve_or_create_pin(pending)
        except HttpError as err:
            if err.status_code == 404 and pending is not None:
                settings.clear_pending_pin()
                token, active_pin = auth_client.resolve_or_create_pin(None)
            else:
                raise
    except (HttpError, RuntimeError) as exc:
        xbmc.log(f"[Plex Direct] PIN login failed: {exc}", xbmc.LOGWARNING)
        notify(
            localize(settings, 30126).format(error=exc),
            icon=xbmcgui.NOTIFICATION_ERROR,
        )
        return

    if token:
        _complete_login(settings, token)
        return

    if active_pin is None:
        return

    settings.set_pending_pin(active_pin)
    message = localize(settings, 30122).format(code=active_pin.code)
    progress = create_progress_dialog(ADDON_TITLE, message)
    monitor = xbmc.Monitor()
    started = time.monotonic()

    try:
        while True:
            if progress.iscanceled() or monitor.abortRequested():
                if time.time() >= active_pin.expires_at:
                    settings.clear_pending_pin()
                notify(localize(settings, 30123))
                return

            elapsed = time.monotonic() - started
            if elapsed >= PIN_POLL_TIMEOUT_S or time.time() >= active_pin.expires_at:
                settings.clear_pending_pin()
                notify(localize(settings, 30124), icon=xbmcgui.NOTIFICATION_WARNING)
                return

            percent = min(99, int((elapsed / PIN_POLL_TIMEOUT_S) * 100))
            progress.update(percent, message)

            if monitor.waitForAbort(PIN_POLL_INTERVAL_S):
                return

            try:
                polled_token = auth_client.check_pin(active_pin.pin_id, active_pin.code)
            except HttpError as err:
                if err.status_code == 404:
                    settings.clear_pending_pin()
                    notify(localize(settings, 30124), icon=xbmcgui.NOTIFICATION_WARNING)
                    return
                xbmc.log(f"[Plex Direct] PIN poll error: {err}", xbmc.LOGWARNING)
                continue

            if polled_token:
                _complete_login(settings, polled_token)
                return
    finally:
        progress.close()


def _handle_logout(settings: KodiSettings) -> None:
    settings.clear_auth()
    notify(localize(settings, 30121))
    xbmc.executebuiltin("Container.Refresh")


def _handle_reconnect(settings: KodiSettings) -> None:
    if not settings.is_authenticated():
        notify(localize(settings, 30130), icon=xbmcgui.NOTIFICATION_WARNING)
        return
    client, cache, _ = _build_client(settings)
    try:
        conn = client.get_connection(force_refresh=True)
        settings.save_connection_cache(cache)
    except (HttpError, RuntimeError) as exc:
        xbmc.log(f"[Plex Direct] Reconnect failed: {exc}", xbmc.LOGWARNING)
        notify(
            localize(settings, 30126).format(error=exc),
            icon=xbmcgui.NOTIFICATION_ERROR,
        )
        return

    status = format_connection_status(
        conn.kind,
        conn.latency_ms,
        conn.server_name,
        settings=settings,
    )
    notify(localize(settings, 30125).format(status=status))
    xbmc.executebuiltin("Container.Refresh")


def _handle_switch_server(settings: KodiSettings) -> None:
    account_token = settings.get_effective_account_token()
    if not account_token:
        notify(localize(settings, 30130), icon=xbmcgui.NOTIFICATION_WARNING)
        return

    _, _, resolver = _build_client(settings)
    try:
        servers = resolver.discover_servers(account_token)
    except (HttpError, RuntimeError) as exc:
        xbmc.log(f"[Plex Direct] Server discovery failed: {exc}", xbmc.LOGWARNING)
        notify(
            localize(settings, 30126).format(error=exc),
            icon=xbmcgui.NOTIFICATION_ERROR,
        )
        return

    if not servers:
        notify(localize(settings, 30128), icon=xbmcgui.NOTIFICATION_WARNING)
        return

    owned_label = localize(settings, 30117)
    shared_label = localize(settings, 30118)
    options = [
        f"{srv.name} ({owned_label if srv.owned else shared_label})"
        for srv in servers
    ]
    selected = select_option(localize(settings, 30116), options)
    if selected < 0 or selected >= len(servers):
        return

    chosen = servers[selected]
    settings.set_preferred_server(chosen.machine_id, chosen.name)
    settings.clear_connection_cache()
    notify(localize(settings, 30127).format(name=chosen.name))
    xbmc.executebuiltin("Container.Refresh")


def _handle_listing(
    handle: int,
    base_url: str,
    settings: KodiSettings,
    action: str,
    params: dict[str, str],
) -> None:
    if not settings.is_authenticated():
        notify(localize(settings, 30130), icon=xbmcgui.NOTIFICATION_WARNING)
        xbmcplugin.endOfDirectory(handle, succeeded=False)
        return

    client, cache, _ = _build_client(settings)
    try:
        if action == "continue_watching":
            items = client.get_continue_watching()
            _render_media_items(handle, base_url, client, cache, settings, items, show_prefix=True)
        elif action == "recently_added":
            items = client.get_recently_added(size=settings.get_page_size())
            _render_media_items(handle, base_url, client, cache, settings, items, show_prefix=True)
        elif action == "section":
            section_id = params.get("section_id", "")
            try:
                offset = max(0, int(params.get("offset", "0")))
            except ValueError:
                offset = 0
            page = client.get_section_items(
                section_id=section_id,
                start=offset,
                size=settings.get_page_size(),
            )
            items = list(page.items)
            _render_media_items(handle, base_url, client, cache, settings, items, show_prefix=False)
            if items and page.total_size > page.offset + len(items):
                next_offset = page.offset + len(items)
                _add_directory_entry(
                    handle,
                    _plugin_url(
                        base_url,
                        action="section",
                        section_id=section_id,
                        offset=next_offset,
                    ),
                    localize(settings, 30107),
                    thumb_url=settings.get_icon(),
                    fanart_url=settings.get_fanart(),
                    is_folder=True,
                )
        elif action == "children":
            rating_key = params.get("rating_key", "")
            items = client.get_children(rating_key)
            _render_media_items(handle, base_url, client, cache, settings, items, show_prefix=False)
        elif action == "search":
            query = prompt_search(localize(settings, 30119))
            if not query:
                xbmcplugin.endOfDirectory(handle, succeeded=False)
                return
            items = client.search(query)
            _render_media_items(handle, base_url, client, cache, settings, items, show_prefix=True)
    except (HttpError, RuntimeError) as exc:
        xbmc.log(f"[Plex Direct] Listing '{action}' failed: {exc}", xbmc.LOGWARNING)
        notify(
            localize(settings, 30126).format(error=exc),
            icon=xbmcgui.NOTIFICATION_ERROR,
        )
        xbmcplugin.endOfDirectory(handle, succeeded=False)
        return

    xbmcplugin.endOfDirectory(handle, succeeded=True)


def _handle_play(handle: int, settings: KodiSettings, params: dict[str, str]) -> None:
    rating_key = params.get("rating_key", "")
    if not rating_key or not settings.is_authenticated():
        xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem())
        return

    client, cache, _ = _build_client(settings)
    try:
        item = client.get_metadata(rating_key)
        conn = client.get_connection()
        settings.save_connection_cache(cache)
    except (HttpError, RuntimeError) as exc:
        xbmc.log(f"[Plex Direct] Playback resolution failed: {exc}", xbmc.LOGWARNING)
        notify(
            localize(settings, 30126).format(error=exc),
            icon=xbmcgui.NOTIFICATION_ERROR,
        )
        xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem())
        return

    if not item.versions:
        notify(localize(settings, 30129), icon=xbmcgui.NOTIFICATION_WARNING)
        xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem())
        return

    if len(item.versions) == 1:
        chosen_version = item.versions[0]
    else:
        chosen_version = select_media_version(
            item.versions,
            heading=localize(settings, 30115),
        )
        if chosen_version is None:
            xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem())
            return

    if not chosen_version.parts:
        notify(localize(settings, 30129), icon=xbmcgui.NOTIFICATION_WARNING)
        xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem())
        return

    part = chosen_version.parts[0]
    play_url = client.build_play_url(conn, part)
    if not play_url:
        notify(localize(settings, 30129), icon=xbmcgui.NOTIFICATION_WARNING)
        xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem())
        return

    subtitle_urls = (
        client.build_subtitle_urls(conn, part)
        if settings.get_load_external_subtitles()
        else []
    )
    duration_ms = part.duration_ms if part.duration_ms > 0 else item.duration_ms
    pending = PendingPlayback(
        rating_key=item.rating_key,
        key=item.key,
        duration_ms=duration_ms,
        base_url=conn.base_url,
        token=conn.token,
        verify_ssl=conn.verify_ssl,
        part_key=part.key,
        created_at=time.time(),
    )
    settings.set_pending_playback(pending)

    thumb_url = client.build_art_url(conn, item.thumb, 500, 750)
    fanart_url = client.build_art_url(conn, item.art, 1280, 720)
    li = build_media_listitem(
        item=item,
        play_url=play_url,
        thumb_url=thumb_url,
        fanart_url=fanart_url,
        is_playable=True,
    )
    if subtitle_urls:
        li.setSubtitles(subtitle_urls)

    xbmcplugin.setResolvedUrl(handle, True, li)


def _handle_scrobble_action(
    settings: KodiSettings,
    action: str,
    params: dict[str, str],
) -> None:
    rating_key = params.get("rating_key", "")
    if not rating_key or not settings.is_authenticated():
        return
    client, cache, _ = _build_client(settings)
    try:
        if action == "scrobble":
            client.scrobble(rating_key)
            notify(localize(settings, 30132))
        else:
            client.unscrobble(rating_key)
            notify(localize(settings, 30133))
        settings.save_connection_cache(cache)
    except (HttpError, RuntimeError) as exc:
        xbmc.log(f"[Plex Direct] {action} failed: {exc}", xbmc.LOGWARNING)
        notify(
            localize(settings, 30134).format(error=exc),
            icon=xbmcgui.NOTIFICATION_ERROR,
        )
        return
    xbmc.executebuiltin("Container.Refresh")


def run(argv: list[str]) -> None:
    """Dispatch a Kodi plugin invocation from sys.argv."""
    base_url = argv[0] if argv else "plugin://plugin.video.plex_direct/"
    try:
        handle = int(argv[1]) if len(argv) > 1 else -1
    except (TypeError, ValueError):
        handle = -1
    params = _parse_query(argv[2] if len(argv) > 2 else "")
    action = params.get("action", "root")

    settings = KodiSettings()

    if action == "root":
        _handle_root(handle, base_url, settings)
    elif action == "login":
        _handle_login(settings)
    elif action == "logout":
        _handle_logout(settings)
    elif action == "reconnect":
        _handle_reconnect(settings)
    elif action == "switch_server":
        _handle_switch_server(settings)
    elif action in ("continue_watching", "recently_added", "section", "children", "search"):
        _handle_listing(handle, base_url, settings, action, params)
    elif action == "play":
        _handle_play(handle, settings, params)
    elif action in ("scrobble", "unscrobble"):
        _handle_scrobble_action(settings, action, params)
    elif action == "settings":
        settings.open_settings()
    else:
        _handle_root(handle, base_url, settings)


if __name__ == "__main__":
    run(sys.argv)
