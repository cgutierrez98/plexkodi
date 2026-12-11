from __future__ import annotations

import importlib
import json
import re
import struct
import sys
import time
import types
import urllib.parse
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from resources.lib.plex_direct.http_client import HttpError, HttpResponse
from resources.lib.plex_direct.models import (
    MediaItem,
    MediaPart,
    MediaStream,
    MediaVersion,
    PendingPlayback,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
KODI_MODULES = (
    "addon",
    "service",
    "resources.lib.kodi_settings",
    "resources.lib.kodi_ui",
)


def _parse_po_entries(po_path: Path) -> tuple[dict[str, tuple[str, str]], list[str]]:
    """Parse Kodi strings.po entries keyed by msgctxt '#30xxx' -> (msgid, msgstr)."""
    text = po_path.read_text(encoding="utf-8")
    blocks = re.split(r"\r?\n\r?\n+", text.strip())
    entries: dict[str, tuple[str, str]] = {}
    empty_msgstrs: list[str] = []

    def _unquote(lines: list[str]) -> str:
        out: list[str] = []
        for raw_line in lines:
            match = re.match(r'^"(.*)"$', raw_line.strip())
            if match:
                text_seg = match.group(1)
                text_seg = text_seg.replace(r"\"", '"').replace(r"\n", "\n").replace(r"\\", "\\")
                out.append(text_seg)
        return "".join(out)

    for block in blocks:
        lines = [line.strip() for line in block.splitlines() if line.strip() and not line.strip().startswith("#")]
        if not lines:
            continue
        msgctxt: str | None = None
        msgid_lines: list[str] = []
        msgstr_lines: list[str] = []
        mode: str | None = None
        for line in lines:
            if line.startswith("msgctxt "):
                msgctxt = _unquote([line[len("msgctxt ") :]])
                mode = "msgctxt"
            elif line.startswith("msgid "):
                msgid_lines.append(line[len("msgid ") :])
                mode = "msgid"
            elif line.startswith("msgstr "):
                msgstr_lines.append(line[len("msgstr ") :])
                mode = "msgstr"
            elif line.startswith('"') and mode == "msgid":
                msgid_lines.append(line)
            elif line.startswith('"') and mode == "msgstr":
                msgstr_lines.append(line)

        msgid = _unquote(msgid_lines)
        msgstr = _unquote(msgstr_lines)
        if msgctxt is None:
            # Header entry (msgid "")
            continue
        entries[msgctxt] = (msgid, msgstr)
        if not msgstr.strip():
            empty_msgstrs.append(msgctxt)

    return entries, empty_msgstrs


def _verify_png(path: Path, expected_width: int, expected_height: int) -> None:
    data = path.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    pos = 8
    seen_ihdr = False
    seen_iend = False
    while pos < len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        chunk_type = data[pos + 4 : pos + 8]
        chunk_data = data[pos + 8 : pos + 8 + length]
        expected_crc = struct.unpack(">I", data[pos + 8 + length : pos + 12 + length])[0]
        actual_crc = zlib.crc32(chunk_type + chunk_data) & 0xFFFFFFFF
        assert actual_crc == expected_crc, f"Bad CRC in {path.name} chunk {chunk_type!r}"
        if chunk_type == b"IHDR":
            seen_ihdr = True
            width, height = struct.unpack(">II", chunk_data[:8])
            assert (width, height) == (expected_width, expected_height)
        elif chunk_type == b"IEND":
            seen_iend = True
        pos += 12 + length
    assert seen_ihdr and seen_iend


class _FakeInfoTagVideo:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def _rec(self, name: str, *args: Any) -> None:
        self.calls.append((name, args))

    def setTitle(self, val: str) -> None:
        self._rec("setTitle", val)

    def setOriginalTitle(self, val: str) -> None:
        self._rec("setOriginalTitle", val)

    def setYear(self, val: int) -> None:
        self._rec("setYear", val)

    def setPlot(self, val: str) -> None:
        self._rec("setPlot", val)

    def setGenres(self, val: list[str]) -> None:
        self._rec("setGenres", val)

    def setDuration(self, val: int) -> None:
        self._rec("setDuration", val)

    def setMediaType(self, val: str) -> None:
        self._rec("setMediaType", val)

    def setTvShowTitle(self, val: str) -> None:
        self._rec("setTvShowTitle", val)

    def setSeason(self, val: int) -> None:
        self._rec("setSeason", val)

    def setEpisode(self, val: int) -> None:
        self._rec("setEpisode", val)

    def setPlaycount(self, val: int) -> None:
        self._rec("setPlaycount", val)

    def setResumePoint(self, time_s: float, total_time_s: float | None = None) -> None:
        if total_time_s is None:
            self._rec("setResumePoint", time_s)
        else:
            self._rec("setResumePoint", time_s, total_time_s)


class _FakeListItem:
    def __init__(self, label: str = "", label2: str = "", path: str = "", offscreen: bool = False) -> None:
        self.label = label
        self.label2 = label2
        self.path = path
        self.offscreen = offscreen
        self.properties: dict[str, str] = {}
        self.art: dict[str, str] = {}
        self.subtitles: list[str] = []
        self.context_items: list[tuple[str, str]] = []
        self.info_tag = _FakeInfoTagVideo()
        self.set_info_calls: list[tuple[Any, ...]] = []

    def setPath(self, path: str) -> None:
        self.path = path

    def setProperty(self, key: str, value: str) -> None:
        self.properties[key] = str(value)

    def getProperty(self, key: str) -> str:
        return self.properties.get(key, "")

    def setArt(self, values: dict[str, str]) -> None:
        self.art.update(values)

    def setSubtitles(self, subtitle_files: list[str]) -> None:
        self.subtitles = list(subtitle_files)

    def addContextMenuItems(self, items: list[tuple[str, str]]) -> None:
        self.context_items.extend(items)

    def getVideoInfoTag(self) -> _FakeInfoTagVideo:
        return self.info_tag

    def setInfo(self, *args: Any, **kwargs: Any) -> None:
        self.set_info_calls.append((args, kwargs))


class _FakeWindow:
    def __init__(self, window_id: int = 10000) -> None:
        self.window_id = window_id
        self.props: dict[str, str] = {}

    def getProperty(self, key: str) -> str:
        return self.props.get(key, "")

    def setProperty(self, key: str, value: str) -> None:
        self.props[key] = str(value)

    def clearProperty(self, key: str) -> None:
        self.props.pop(key, None)


class _KodiEnv:
    def __init__(self, strings_map: dict[int, str], settings: dict[str, str] | None = None) -> None:
        self.strings_map = strings_map
        self.settings: dict[str, str] = {
            "client_id": "test-client-uuid",
            "plex_account_token": "",
            "manual_token": "",
            "preferred_server_id": "",
            "preferred_server_name": "",
            "manual_server_url": "",
            "connection_timeout_s": "3",
            "ssl_mode": "auto",
            "allow_relay": "true",
            "page_size": "100",
            "scrobble_threshold_pct": "90",
            "sync_interval_s": "20",
            "load_external_subtitles": "true",
            "pending_pin_id": "",
            "pending_pin_code": "",
            "pending_pin_expires": "",
        }
        if settings:
            self.settings.update(settings)
        self.windows: dict[int, _FakeWindow] = {10000: _FakeWindow(10000)}
        self.directory_items: list[tuple[int, str, _FakeListItem, bool]] = []
        self.end_of_directory_calls: list[tuple[int, bool]] = []
        self.resolved_urls: list[tuple[int, bool, _FakeListItem]] = []
        self.content_types: list[tuple[int, str]] = []
        self.notifications: list[tuple[str, str, str, int]] = []
        self.select_calls: list[tuple[str, list[str]]] = []
        self.select_result: int = 0
        self.keyboard_text: str = ""
        self.keyboard_confirmed: bool = True
        self.progress_canceled: bool = False
        self.progress_updates: list[tuple[int, str]] = []
        self.executebuiltins: list[str] = []
        self.logs: list[tuple[str, int]] = []
        self.open_settings_calls: int = 0
        self.monitor_aborts: list[bool] = [True]
        self.player_playing_file: str = ""
        self.player_is_playing_video: bool = True
        self.player_time_s: float = 0.0


def _build_kodi_modules(env: _KodiEnv) -> dict[str, types.ModuleType]:
    xbmc = types.ModuleType("xbmc")
    xbmc.LOGDEBUG = 0
    xbmc.LOGINFO = 1
    xbmc.LOGWARNING = 2
    xbmc.LOGERROR = 3

    def _log(msg: str, level: int = 0) -> None:
        env.logs.append((str(msg), int(level)))

    def _executebuiltin(cmd: str) -> None:
        env.executebuiltins.append(str(cmd))

    class _Keyboard:
        def __init__(self, default: str = "", heading: str = "") -> None:
            self._text = default
            self._heading = heading

        def doModal(self) -> None:
            pass

        def isConfirmed(self) -> bool:
            return env.keyboard_confirmed

        def getText(self) -> str:
            return env.keyboard_text

    class _Monitor:
        def __init__(self) -> None:
            self._idx = 0

        def abortRequested(self) -> bool:
            return False

        def waitForAbort(self, timeout: float = 0) -> bool:
            if self._idx < len(env.monitor_aborts):
                val = env.monitor_aborts[self._idx]
                self._idx += 1
                return val
            return True

    class _Player:
        def __init__(self) -> None:
            pass

        def isPlayingVideo(self) -> bool:
            return env.player_is_playing_video

        def getPlayingFile(self) -> str:
            return env.player_playing_file

        def getTime(self) -> float:
            return env.player_time_s

    xbmc.log = _log
    xbmc.executebuiltin = _executebuiltin
    xbmc.Keyboard = _Keyboard
    xbmc.Monitor = _Monitor
    xbmc.Player = _Player

    xbmcgui = types.ModuleType("xbmcgui")
    xbmcgui.NOTIFICATION_INFO = "info"
    xbmcgui.NOTIFICATION_WARNING = "warning"
    xbmcgui.NOTIFICATION_ERROR = "error"
    xbmcgui.ListItem = _FakeListItem

    def _window(window_id: int = 10000) -> _FakeWindow:
        if window_id not in env.windows:
            env.windows[window_id] = _FakeWindow(window_id)
        return env.windows[window_id]

    class _Dialog:
        def notification(
            self,
            heading: str,
            message: str,
            icon: str = "",
            time: int = 5000,
        ) -> None:
            env.notifications.append((heading, message, str(icon), int(time)))

        def ok(self, heading: str, message: str) -> bool:
            env.notifications.append((heading, message, "ok", 0))
            return True

        def select(self, heading: str, options: list[str]) -> int:
            env.select_calls.append((heading, list(options)))
            return env.select_result

    class _DialogProgress:
        def create(self, heading: str, message: str = "") -> None:
            env.progress_updates.append((0, message))

        def update(self, percent: int, message: str = "") -> None:
            env.progress_updates.append((int(percent), message))

        def iscanceled(self) -> bool:
            return env.progress_canceled

        def close(self) -> None:
            pass

    xbmcgui.Window = _window
    xbmcgui.Dialog = _Dialog
    xbmcgui.DialogProgress = _DialogProgress

    xbmcplugin = types.ModuleType("xbmcplugin")

    def _add_directory_item(
        handle: int,
        url: str,
        listitem: _FakeListItem,
        isFolder: bool = False,
    ) -> bool:
        env.directory_items.append((int(handle), url, listitem, bool(isFolder)))
        return True

    def _end_of_directory(handle: int, succeeded: bool = True) -> None:
        env.end_of_directory_calls.append((int(handle), bool(succeeded)))

    def _set_resolved_url(handle: int, succeeded: bool, listitem: _FakeListItem) -> None:
        env.resolved_urls.append((int(handle), bool(succeeded), listitem))

    def _set_content(handle: int, content: str) -> None:
        env.content_types.append((int(handle), str(content)))

    xbmcplugin.addDirectoryItem = _add_directory_item
    xbmcplugin.endOfDirectory = _end_of_directory
    xbmcplugin.setResolvedUrl = _set_resolved_url
    xbmcplugin.setContent = _set_content

    xbmcaddon = types.ModuleType("xbmcaddon")

    class _Addon:
        def __init__(self, id: str = "plugin.video.plex_direct") -> None:
            self._id = id

        def getSetting(self, key: str) -> str:
            return env.settings.get(key, "")

        def setSetting(self, key: str, value: str) -> None:
            env.settings[key] = str(value)

        def getLocalizedString(self, string_id: int) -> str:
            return env.strings_map.get(int(string_id), "")

        def openSettings(self) -> None:
            env.open_settings_calls += 1

        def getAddonInfo(self, info_id: str) -> str:
            if info_id == "id":
                return "plugin.video.plex_direct"
            if info_id == "version":
                return "0.1.0"
            if info_id == "icon":
                return str(REPO_ROOT / "resources" / "icon.png")
            if info_id == "fanart":
                return str(REPO_ROOT / "resources" / "fanart.png")
            return ""

    xbmcaddon.Addon = _Addon

    return {
        "xbmc": xbmc,
        "xbmcgui": xbmcgui,
        "xbmcplugin": xbmcplugin,
        "xbmcaddon": xbmcaddon,
    }


@pytest.fixture
def kodi_env(monkeypatch: pytest.MonkeyPatch) -> _KodiEnv:
    es_po = REPO_ROOT / "resources" / "language" / "resource.language.es_es" / "strings.po"
    strings_map: dict[int, str] = {}
    if es_po.exists():
        entries, _ = _parse_po_entries(es_po)
        for ctx, (_, msgstr) in entries.items():
            if ctx.startswith("#") and ctx[1:].isdigit():
                strings_map[int(ctx[1:])] = msgstr

    env = _KodiEnv(strings_map=strings_map)
    modules = _build_kodi_modules(env)
    for mod_name, mod_obj in modules.items():
        monkeypatch.setitem(sys.modules, mod_name, mod_obj)
    for mod_name in KODI_MODULES:
        sys.modules.pop(mod_name, None)
    yield env
    for mod_name in KODI_MODULES:
        sys.modules.pop(mod_name, None)


def _json_response(payload: Any, status_code: int = 200) -> HttpResponse:
    return HttpResponse(
        status_code=status_code,
        body=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        elapsed_ms=42,
    )


def test_addon_manifest_and_settings_and_languages_are_valid() -> None:
    addon_xml_path = REPO_ROOT / "addon.xml"
    settings_xml_path = REPO_ROOT / "resources" / "settings.xml"
    es_po_path = REPO_ROOT / "resources" / "language" / "resource.language.es_es" / "strings.po"
    en_po_path = REPO_ROOT / "resources" / "language" / "resource.language.en_gb" / "strings.po"
    icon_path = REPO_ROOT / "resources" / "icon.png"
    fanart_path = REPO_ROOT / "resources" / "fanart.png"

    assert addon_xml_path.is_file()
    assert settings_xml_path.is_file()
    assert es_po_path.is_file()
    assert en_po_path.is_file()
    assert icon_path.is_file()
    assert fanart_path.is_file()

    # Validate PNG artwork dimensions and chunk CRCs
    _verify_png(icon_path, 512, 512)
    _verify_png(fanart_path, 1280, 720)

    # Validate addon.xml
    addon_root = ET.parse(addon_xml_path).getroot()
    assert addon_root.tag == "addon"
    assert addon_root.attrib["id"] == "plugin.video.plex_direct"
    assert addon_root.attrib["name"] == "Plex Direct"
    assert addon_root.attrib["version"] == "0.1.0"

    requires_imports = {
        imp.attrib["addon"]: imp.attrib.get("version")
        for imp in addon_root.findall("./requires/import")
    }
    assert requires_imports == {"xbmc.python": "3.0.1"}

    extensions = {ext.attrib["point"]: ext for ext in addon_root.findall("./extension")}
    assert "xbmc.python.pluginsource" in extensions
    assert extensions["xbmc.python.pluginsource"].attrib["library"] == "addon.py"
    assert extensions["xbmc.python.pluginsource"].findtext("provides") == "video"

    assert "xbmc.service" in extensions
    assert extensions["xbmc.service"].attrib["library"] == "service.py"

    metadata = extensions["xbmc.addon.metadata"]
    assert metadata.findtext("license") == "GPL-2.0-or-later"
    assert metadata.findtext("assets/icon") == "resources/icon.png"
    assert metadata.findtext("assets/fanart") == "resources/fanart.png"

    # Validate settings.xml (Kodi 21 version="1" schema)
    settings_root = ET.parse(settings_xml_path).getroot()
    assert settings_root.tag == "settings"
    assert settings_root.attrib.get("version") == "1"
    section = settings_root.find("./section")
    assert section is not None
    assert section.attrib.get("id") == "plugin.video.plex_direct"

    settings_by_id = {
        setting.attrib["id"]: setting
        for setting in settings_root.findall(".//setting")
    }
    expected_defaults = {
        "connection_timeout_s": "3",
        "ssl_mode": "auto",
        "allow_relay": "true",
        "page_size": "100",
        "scrobble_threshold_pct": "90",
        "sync_interval_s": "20",
        "load_external_subtitles": "true",
    }
    for sid in (
        "client_id",
        "plex_account_token",
        "manual_token",
        "preferred_server_id",
        "preferred_server_name",
        "manual_server_url",
        "pending_pin_id",
        "pending_pin_code",
        "pending_pin_expires",
        *expected_defaults.keys(),
    ):
        assert sid in settings_by_id, f"Missing setting {sid}"

    for sid, expected_default in expected_defaults.items():
        assert settings_by_id[sid].findtext("default") == expected_default

    ssl_options = [
        opt.text for opt in settings_by_id["ssl_mode"].findall("./constraints/options/option")
    ]
    assert ssl_options == ["auto", "strict", "insecure"]

    action_datas = [
        s.findtext("data")
        for s in settings_by_id.values()
        if s.attrib.get("type") == "action"
    ]
    assert "RunPlugin(plugin://plugin.video.plex_direct/?action=login)" in action_datas
    assert "RunPlugin(plugin://plugin.video.plex_direct/?action=logout)" in action_datas
    assert "RunPlugin(plugin://plugin.video.plex_direct/?action=switch_server)" in action_datas

    for action_id in ("action_login", "action_logout", "action_switch_server"):
        action_setting = settings_by_id[action_id]
        control = action_setting.find("./control")
        assert control is not None, f"Missing <control> on {action_id}"
        assert control.attrib.get("type") == "button"
        assert control.attrib.get("format") == "action"
        assert control.findtext("close") == "true", f"Missing <close>true</close> on {action_id}"

    # Validate es_es and en_gb strings.po
    es_entries, es_empty = _parse_po_entries(es_po_path)
    en_entries, en_empty = _parse_po_entries(en_po_path)
    assert es_empty == [], f"Empty translations in es_es: {es_empty}"
    assert en_empty == [], f"Empty translations in en_gb: {en_empty}"
    assert set(es_entries.keys()) == set(en_entries.keys())
    assert {k: v[0] for k, v in es_entries.items()} == {k: v[0] for k, v in en_entries.items()}
    assert len(es_entries) >= 20

    # Verify every numeric label in settings.xml resolves in strings.po
    for elem in settings_root.iter():
        lbl = elem.attrib.get("label", "")
        if lbl.isdigit():
            assert f"#{lbl}" in es_entries, f"Missing strings.po entry for label={lbl}"


def test_kodi_ui_populates_infotagvideo_without_setinfo(kodi_env: _KodiEnv) -> None:
    kodi_ui = importlib.import_module("resources.lib.kodi_ui")

    movie = MediaItem(
        rating_key="102",
        key="/library/metadata/102",
        item_type="movie",
        title="Rich Movie",
        original_title="Rich Movie Original",
        year=2024,
        plot="Plot line here.",
        genres=("Sci-Fi", "Drama"),
        duration_ms=7_200_000,
        view_offset_ms=120_500,
        view_count=1,
        thumb="/library/metadata/102/thumb/1",
        art="/library/metadata/102/art/2",
        grandparent_title="",
        parent_index=None,
        index=None,
        versions=(),
    )
    li = kodi_ui.build_media_listitem(
        item=movie,
        play_url="plugin://plugin.video.plex_direct/?action=play&rating_key=102",
        thumb_url="https://203.0.113.5:32400/thumb.jpg",
        fanart_url="https://203.0.113.5:32400/fanart.jpg",
        context_actions=[("Marcar como visto en Plex", "RunPlugin(plugin://plugin.video.plex_direct/?action=scrobble&rating_key=102)")],
        is_playable=True,
    )

    assert li.set_info_calls == []
    assert li.getProperty("IsPlayable") == "true"
    assert li.art["thumb"] == "https://203.0.113.5:32400/thumb.jpg"
    assert li.art["fanart"] == "https://203.0.113.5:32400/fanart.jpg"
    assert len(li.context_items) == 1

    calls = li.info_tag.calls
    assert ("setTitle", ("Rich Movie",)) in calls
    assert ("setOriginalTitle", ("Rich Movie Original",)) in calls
    assert ("setYear", (2024,)) in calls
    assert ("setPlot", ("Plot line here.",)) in calls
    assert ("setGenres", (["Sci-Fi", "Drama"],)) in calls
    assert ("setDuration", (7200,)) in calls
    assert ("setMediaType", ("movie",)) in calls
    assert ("setPlaycount", (1,)) in calls
    assert ("setResumePoint", (120.5, 7200.0)) in calls

    show = MediaItem(
        rating_key="200",
        key="/library/metadata/200/children",
        item_type="show",
        title="Test Show",
        original_title="",
        year=2022,
        plot="Show plot",
        genres=("Drama",),
        duration_ms=0,
        view_offset_ms=0,
        view_count=0,
        thumb="",
        art="",
        grandparent_title="",
        parent_index=None,
        index=None,
        versions=(),
    )
    show_li = kodi_ui.build_media_listitem(
        item=show,
        play_url="plugin://plugin.video.plex_direct/?action=children&rating_key=200",
        thumb_url="",
        fanart_url="",
        context_actions=[],
        is_playable=False,
    )
    assert show_li.set_info_calls == []
    assert show_li.getProperty("IsPlayable") != "true"
    assert ("setMediaType", ("tvshow",)) in show_li.info_tag.calls

    episode = MediaItem(
        rating_key="201",
        key="/library/metadata/201",
        item_type="episode",
        title="Pilot",
        original_title="",
        year=2022,
        plot="Episode plot",
        genres=(),
        duration_ms=2_700_000,
        view_offset_ms=0,
        view_count=0,
        thumb="",
        art="",
        grandparent_title="Test Show",
        parent_index=1,
        index=2,
        versions=(),
    )
    ep_li = kodi_ui.build_media_listitem(
        item=episode,
        play_url="plugin://plugin.video.plex_direct/?action=play&rating_key=201",
        thumb_url="",
        fanart_url="",
        context_actions=[],
        is_playable=True,
    )
    assert ("setMediaType", ("episode",)) in ep_li.info_tag.calls
    assert ("setTvShowTitle", ("Test Show",)) in ep_li.info_tag.calls
    assert ("setSeason", (1,)) in ep_li.info_tag.calls
    assert ("setEpisode", (2,)) in ep_li.info_tag.calls


def test_addon_router_unauthenticated_and_authenticated_flows(
    kodi_env: _KodiEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    addon = importlib.import_module("addon")

    # 1. Unauthenticated root shows Login + Settings only
    addon.run(["plugin://plugin.video.plex_direct/", "1", ""])
    unauth_urls = [url for _, url, _, _ in kodi_env.directory_items]
    assert unauth_urls == [
        "plugin://plugin.video.plex_direct/?action=login",
        "plugin://plugin.video.plex_direct/?action=settings",
    ]
    assert kodi_env.end_of_directory_calls[-1] == (1, True)

    # 2. PIN login recovers from stale 404 pending PIN cleanly
    kodi_env.settings["pending_pin_id"] = "999"
    kodi_env.settings["pending_pin_code"] = "OLD1"
    kodi_env.settings["pending_pin_expires"] = str(time.time() + 600.0)
    kodi_env.monitor_aborts = [False]

    pin_requests: list[tuple[str, str]] = []

    def _pin_request(
        self: Any,
        method: str,
        url: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        data: bytes | None = None,
        timeout_s: float | None = None,
        verify_ssl: bool = True,
    ) -> HttpResponse:
        pin_requests.append((method, url))
        if method == "GET" and url.endswith("/999"):
            raise HttpError("Not Found", status_code=404, is_network_error=False)
        if method == "POST" and url == "https://plex.tv/api/v2/pins":
            return _json_response({"id": 777, "code": "AB12", "expiresIn": 900, "authToken": None})
        if method == "GET" and url.endswith("/777"):
            return _json_response({"id": 777, "code": "AB12", "authToken": "fresh-account-token"})
        raise AssertionError(f"Unexpected request: {method} {url}")

    monkeypatch.setattr(addon.PlexHttpClient, "request", _pin_request)
    addon.run(["plugin://plugin.video.plex_direct/", "-1", "?action=login"])
    assert kodi_env.settings["plex_account_token"] == "fresh-account-token"
    assert kodi_env.settings["pending_pin_id"] == ""
    assert kodi_env.settings["pending_pin_code"] == ""
    assert kodi_env.settings["pending_pin_expires"] == ""
    assert "Container.Refresh" in kodi_env.executebuiltins

    # 3. Authenticated root & paginated section & hubs/children/search/switch_server
    kodi_env.directory_items.clear()
    kodi_env.end_of_directory_calls.clear()

    def _authed_request(
        self: Any,
        method: str,
        url: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        data: bytes | None = None,
        timeout_s: float | None = None,
        verify_ssl: bool = True,
    ) -> HttpResponse:
        if url == "https://plex.tv/api/v2/resources":
            return _json_response(
                [
                    {
                        "name": "HomeServer",
                        "clientIdentifier": "srv-1",
                        "accessToken": "fake-srv-token",
                        "owned": True,
                        "provides": "server",
                        "connections": [
                            {
                                "uri": "https://203-0-113-5.fakehash.plex.direct:32400",
                                "protocol": "https",
                                "address": "203.0.113.5",
                                "port": 32400,
                                "local": False,
                                "relay": False,
                            }
                        ],
                    },
                    {
                        "name": "FriendServer",
                        "clientIdentifier": "srv-2",
                        "accessToken": "fake-srv-token-2",
                        "owned": False,
                        "provides": "server",
                        "connections": [],
                    },
                ]
            )
        if url == "https://203-0-113-5.fakehash.plex.direct:32400/":
            return _json_response({"MediaContainer": {}})
        if url == "https://203-0-113-5.fakehash.plex.direct:32400/library/sections":
            return _json_response(
                {
                    "MediaContainer": {
                        "Directory": [
                            {"key": "1", "title": "Películas", "type": "movie", "thumb": "/thumb/m", "art": "/art/m"},
                            {"key": "2", "title": "Series", "type": "show"},
                        ]
                    }
                }
            )
        if url == "https://203-0-113-5.fakehash.plex.direct:32400/library/sections/1/all":
            return _json_response(
                {
                    "MediaContainer": {
                        "size": 2,
                        "totalSize": 150,
                        "offset": 0,
                        "Metadata": [
                            {"ratingKey": "10", "key": "/library/metadata/10", "type": "movie", "title": "Movie 1"},
                            {"ratingKey": "11", "key": "/library/metadata/11", "type": "movie", "title": "Movie 2"},
                        ],
                    }
                }
            )
        if url == "https://203-0-113-5.fakehash.plex.direct:32400/library/sections/2/all":
            return _json_response(
                {
                    "MediaContainer": {
                        "size": 0,
                        "totalSize": 50,
                        "offset": 0,
                        "Metadata": [],
                    }
                }
            )
        if url == "https://203-0-113-5.fakehash.plex.direct:32400/hubs/continueWatching":
            return _json_response(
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
                            }
                        ]
                    }
                }
            )
        if url == "https://203-0-113-5.fakehash.plex.direct:32400/library/recentlyAdded":
            return _json_response(
                {
                    "MediaContainer": {
                        "Metadata": [
                            {"ratingKey": "12", "key": "/library/metadata/12", "type": "movie", "title": "Recent Movie"}
                        ]
                    }
                }
            )
        if url == "https://203-0-113-5.fakehash.plex.direct:32400/library/metadata/200/children":
            return _json_response(
                {
                    "MediaContainer": {
                        "Metadata": [
                            {"ratingKey": "201", "key": "/library/metadata/201/children", "type": "season", "title": "Season 1", "index": 1}
                        ]
                    }
                }
            )
        if url == "https://203-0-113-5.fakehash.plex.direct:32400/hubs/search":
            return _json_response(
                {
                    "MediaContainer": {
                        "Hub": [
                            {
                                "type": "show",
                                "Metadata": [
                                    {"ratingKey": "200", "key": "/library/metadata/200/children", "type": "show", "title": "Test Show"}
                                ],
                            }
                        ]
                    }
                }
            )
        raise AssertionError(f"Unexpected request: {method} {url}")

    monkeypatch.setattr(addon.PlexHttpClient, "request", _authed_request)
    addon.run(["plugin://plugin.video.plex_direct/", "2", ""])

    labels = [li.label for _, _, li, _ in kodi_env.directory_items]
    urls = [url for _, url, _, _ in kodi_env.directory_items]
    assert labels[0].startswith("[Remoto directo · ")
    assert "HomeServer" in labels[0]
    assert "Reconectar" in labels[0]
    assert "Seguir viendo" in labels
    assert "Añadido recientemente" in labels
    assert "Películas" in labels
    assert "Series" in labels
    assert "Buscar" in labels
    assert "Cambiar servidor" in labels
    assert "Ajustes" in labels
    assert "plugin://plugin.video.plex_direct/?action=reconnect" in urls
    assert "plugin://plugin.video.plex_direct/?action=continue_watching" in urls
    assert "plugin://plugin.video.plex_direct/?action=recently_added" in urls
    assert "plugin://plugin.video.plex_direct/?action=section&section_id=1&offset=0" in urls
    assert "plugin://plugin.video.plex_direct/?action=search" in urls
    assert kodi_env.end_of_directory_calls[-1] == (2, True)

    # Paginated section appends "Siguiente página"
    kodi_env.directory_items.clear()
    addon.run(["plugin://plugin.video.plex_direct/", "3", "?action=section&section_id=1&offset=0"])
    sec_labels = [li.label for _, _, li, _ in kodi_env.directory_items]
    sec_urls = [url for _, url, _, _ in kodi_env.directory_items]
    assert sec_labels == ["Movie 1", "Movie 2", "Siguiente página"]
    assert sec_urls[-1] == "plugin://plugin.video.plex_direct/?action=section&section_id=1&offset=2"

    # Empty page (items=(), total_size=50, offset=0) does NOT emit "Siguiente página"
    kodi_env.directory_items.clear()
    addon.run(["plugin://plugin.video.plex_direct/", "8", "?action=section&section_id=2&offset=0"])
    assert kodi_env.directory_items == []
    assert kodi_env.end_of_directory_calls[-1] == (8, True)

    # Continue Watching, Recently Added, Children, and Search routes
    kodi_env.directory_items.clear()
    addon.run(["plugin://plugin.video.plex_direct/", "4", "?action=continue_watching"])
    assert len(kodi_env.directory_items) == 1
    assert kodi_env.directory_items[0][1] == "plugin://plugin.video.plex_direct/?action=play&rating_key=55"

    kodi_env.directory_items.clear()
    addon.run(["plugin://plugin.video.plex_direct/", "5", "?action=recently_added"])
    assert [li.label for _, _, li, _ in kodi_env.directory_items] == ["Recent Movie"]

    kodi_env.directory_items.clear()
    addon.run(["plugin://plugin.video.plex_direct/", "6", "?action=children&rating_key=200"])
    assert kodi_env.directory_items[0][1] == "plugin://plugin.video.plex_direct/?action=children&rating_key=201"
    assert kodi_env.directory_items[0][3] is True

    kodi_env.directory_items.clear()
    kodi_env.keyboard_confirmed = True
    kodi_env.keyboard_text = "Test"
    addon.run(["plugin://plugin.video.plex_direct/", "7", "?action=search"])
    assert [li.label for _, _, li, _ in kodi_env.directory_items] == ["Test Show"]
    assert kodi_env.directory_items[0][3] is True

    # Switch Server selects FriendServer and updates settings
    kodi_env.select_result = 1
    addon.run(["plugin://plugin.video.plex_direct/", "-1", "?action=switch_server"])
    assert kodi_env.settings["preferred_server_id"] == "srv-2"
    assert kodi_env.settings["preferred_server_name"] == "FriendServer"

    # Settings & Logout actions
    addon.run(["plugin://plugin.video.plex_direct/", "-1", "?action=settings"])
    assert kodi_env.open_settings_calls == 1
    addon.run(["plugin://plugin.video.plex_direct/", "-1", "?action=logout"])
    assert kodi_env.settings["plex_account_token"] == ""
    assert "Container.Refresh" in kodi_env.executebuiltins


def test_addon_play_single_and_multiversion_sets_pending_and_subtitles(
    kodi_env: _KodiEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    addon = importlib.import_module("addon")
    kodi_settings = importlib.import_module("resources.lib.kodi_settings")

    kodi_env.settings["plex_account_token"] = "fake-account-token"
    cached_json = json.dumps(
        {
            "base_url": "https://203.0.113.5:32400",
            "token": "fake-srv-token",
            "verify_ssl": False,
            "kind": "remote_ip",
            "latency_ms": 25,
            "server_name": "HomeServer",
            "machine_id": "srv-1",
            "resolved_at": time.time(),
        }
    )
    kodi_env.windows[10000].setProperty(kodi_settings.PROP_CONNECTION_CACHE, cached_json)

    single_version_payload = {
        "MediaContainer": {
            "Metadata": [
                {
                    "ratingKey": "102",
                    "key": "/library/metadata/102",
                    "type": "movie",
                    "title": "Single Version Movie",
                    "duration": 5_400_000,
                    "Media": [
                        {
                            "id": "1",
                            "videoResolution": "1080",
                            "videoCodec": "h264",
                            "bitrate": 8000,
                            "Part": [
                                {
                                    "id": "11",
                                    "key": "/library/parts/11/file.mkv",
                                    "file": "/movies/Single.mkv",
                                    "duration": 5_400_000,
                                    "Stream": [
                                        {"streamType": 3, "key": "/library/streams/91", "language": "spa", "codec": "srt"},
                                        {"streamType": 3, "language": "eng", "codec": "pgs"},
                                    ],
                                }
                            ],
                        }
                    ],
                }
            ]
        }
    }
    multi_version_payload = {
        "MediaContainer": {
            "Metadata": [
                {
                    "ratingKey": "103",
                    "key": "/library/metadata/103",
                    "type": "movie",
                    "title": "Multi Version Movie",
                    "duration": 6_000_000,
                    "Media": [
                        {
                            "id": "1",
                            "videoResolution": "4k",
                            "videoCodec": "hevc",
                            "bitrate": 24000,
                            "Part": [{"id": "21", "key": "/library/parts/21/4k.mkv", "file": "/movies/4k.mkv", "duration": 6_000_000}],
                        },
                        {
                            "id": "2",
                            "videoResolution": "1080",
                            "videoCodec": "h264",
                            "bitrate": 8500,
                            "Part": [
                                {
                                    "id": "22",
                                    "key": "/library/parts/22/1080.mkv",
                                    "file": "/movies/1080.mkv",
                                    "duration": 6_000_000,
                                    "Stream": [{"streamType": 3, "key": "/library/streams/99", "language": "spa", "codec": "srt"}],
                                }
                            ],
                        },
                    ],
                }
            ]
        }
    }

    responses = [
        _json_response(single_version_payload),
        _json_response(multi_version_payload),
        _json_response(multi_version_payload),
    ]
    monkeypatch.setattr(addon.PlexHttpClient, "request", lambda *args, **kwargs: responses.pop(0))

    # 1. Single-version auto-play
    addon.run(["plugin://plugin.video.plex_direct/", "10", "?action=play&rating_key=102"])
    assert kodi_env.select_calls == []
    assert len(kodi_env.resolved_urls) == 1
    handle, ok, resolved_li = kodi_env.resolved_urls[0]
    assert (handle, ok) == (10, True)
    assert resolved_li.path == "https://203.0.113.5:32400/library/parts/11/file.mkv?X-Plex-Token=fake-srv-token|verifypeer=false"
    assert resolved_li.subtitles == [
        "https://203.0.113.5:32400/library/streams/91?X-Plex-Token=fake-srv-token|verifypeer=false"
    ]
    assert resolved_li.getProperty("IsPlayable") == "true"

    pending_raw = kodi_env.windows[10000].getProperty(kodi_settings.PROP_PENDING_PLAYBACK)
    pending = PendingPlayback.from_json(pending_raw)
    assert pending.rating_key == "102"
    assert pending.part_key == "/library/parts/11/file.mkv"
    assert pending.verify_ssl is False

    # 2. Multi-version selection with external subtitles disabled
    kodi_env.settings["load_external_subtitles"] = "false"
    kodi_env.select_result = 1
    addon.run(["plugin://plugin.video.plex_direct/", "11", "?action=play&rating_key=103"])
    assert len(kodi_env.select_calls) == 1
    assert len(kodi_env.select_calls[0][1]) == 2
    handle2, ok2, resolved_li2 = kodi_env.resolved_urls[1]
    assert (handle2, ok2) == (11, True)
    assert resolved_li2.path == "https://203.0.113.5:32400/library/parts/22/1080.mkv?X-Plex-Token=fake-srv-token|verifypeer=false"
    assert resolved_li2.subtitles == []

    # 3. Cancelled multi-version selection calls setResolvedUrl(..., False, ...)
    kodi_env.select_result = -1
    addon.run(["plugin://plugin.video.plex_direct/", "12", "?action=play&rating_key=103"])
    handle3, ok3, _ = kodi_env.resolved_urls[2]
    assert (handle3, ok3) == (12, False)


def test_addon_scrobble_context_and_reconnect(
    kodi_env: _KodiEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    addon = importlib.import_module("addon")
    kodi_settings = importlib.import_module("resources.lib.kodi_settings")

    kodi_env.settings["plex_account_token"] = "fake-account-token"
    stale_cache = json.dumps(
        {
            "base_url": "http://192.0.2.10:32400",
            "token": "fake-srv-token",
            "verify_ssl": True,
            "kind": "local",
            "latency_ms": 5,
            "server_name": "HomeServer",
            "machine_id": "srv-1",
            "resolved_at": time.time(),
        }
    )
    kodi_env.windows[10000].setProperty(kodi_settings.PROP_CONNECTION_CACHE, stale_cache)

    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def _fake_request(
        self: Any,
        method: str,
        url: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        data: bytes | None = None,
        timeout_s: float | None = None,
        verify_ssl: bool = True,
    ) -> HttpResponse:
        calls.append((method, url, params))
        if url == "https://plex.tv/api/v2/resources":
            return _json_response(
                [
                    {
                        "name": "HomeServer",
                        "clientIdentifier": "srv-1",
                        "accessToken": "fake-srv-token",
                        "owned": True,
                        "provides": "server",
                        "connections": [
                            {
                                "uri": "https://203-0-113-5.fakehash.plex.direct:32400",
                                "protocol": "https",
                                "address": "203.0.113.5",
                                "port": 32400,
                                "local": False,
                                "relay": False,
                            }
                        ],
                    }
                ]
            )
        return _json_response({})

    monkeypatch.setattr(addon.PlexHttpClient, "request", _fake_request)

    addon.run(["plugin://plugin.video.plex_direct/", "-1", "?action=scrobble&rating_key=102"])
    addon.run(["plugin://plugin.video.plex_direct/", "-1", "?action=unscrobble&rating_key=102"])
    assert calls[0][:2] == ("PUT", "http://192.0.2.10:32400/:/scrobble")
    assert calls[0][2] == {"key": "102", "identifier": "com.plexapp.plugins.library"}
    assert calls[1][:2] == ("PUT", "http://192.0.2.10:32400/:/unscrobble")
    assert calls[1][2] == {"key": "102", "identifier": "com.plexapp.plugins.library"}
    assert kodi_env.executebuiltins.count("Container.Refresh") == 2

    calls.clear()
    kodi_env.notifications.clear()
    addon.run(["plugin://plugin.video.plex_direct/", "-1", "?action=reconnect"])
    assert any(url == "https://plex.tv/api/v2/resources" for _, url, _ in calls)
    assert any(url == "https://203-0-113-5.fakehash.plex.direct:32400/" for _, url, _ in calls)
    new_cache_raw = kodi_env.windows[10000].getProperty(kodi_settings.PROP_CONNECTION_CACHE)
    assert json.loads(new_cache_raw)["base_url"] == "https://203-0-113-5.fakehash.plex.direct:32400"
    assert len(kodi_env.notifications) == 1
    assert "HomeServer" in kodi_env.notifications[0][1]
    assert kodi_env.executebuiltins.count("Container.Refresh") == 3


def test_service_player_forwards_actions_and_swallows_network_errors(
    kodi_env: _KodiEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = importlib.import_module("service")
    kodi_settings = importlib.import_module("resources.lib.kodi_settings")
    xbmc = sys.modules["xbmc"]

    pending = PendingPlayback(
        rating_key="42",
        key="/library/metadata/42",
        duration_ms=100_000,
        base_url="https://203.0.113.5:32400",
        token="fake-srv-token",
        verify_ssl=False,
        part_key="/library/parts/420/file.mkv",
        created_at=1_000.0,
    )
    kodi_env.windows[10000].setProperty(kodi_settings.PROP_PENDING_PLAYBACK, pending.to_json())
    kodi_env.player_playing_file = (
        "https://203.0.113.5:32400/library/parts/420/file.mkv?X-Plex-Token=fake-srv-token|verifypeer=false"
    )

    clock = {"now": 1_000.0}
    sent_requests: list[tuple[str, str, dict[str, Any] | None, bool]] = []

    def _service_request(
        self: Any,
        method: str,
        url: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        data: bytes | None = None,
        timeout_s: float | None = None,
        verify_ssl: bool = True,
    ) -> HttpResponse:
        sent_requests.append((method, url, params, verify_ssl))
        if params and params.get("state") == "stopped":
            raise HttpError("Network unreachable", is_network_error=True)
        return HttpResponse(status_code=200, body=b"", headers={}, elapsed_ms=5)

    monkeypatch.setattr(service.PlexHttpClient, "request", _service_request)

    player = service.PlexPlayer(now_fn=lambda: clock["now"])

    # Unrelated playback is ignored when playing file does not match pending part_key
    saved_file = kodi_env.player_playing_file
    kodi_env.player_playing_file = "/storage/emulated/0/Movies/Local.mkv"
    player.onAVStarted()
    assert sent_requests == []
    assert kodi_env.windows[10000].getProperty(kodi_settings.PROP_PENDING_PLAYBACK) != ""

    # Matching playback claims pending payload and clears Window(10000) property
    kodi_env.player_playing_file = saved_file
    player.onAVStarted()
    assert len(sent_requests) == 1
    assert sent_requests[0][1] == "https://203.0.113.5:32400/:/timeline"
    assert sent_requests[0][2]["state"] == "playing"
    assert sent_requests[0][3] is False
    assert kodi_env.windows[10000].getProperty(kodi_settings.PROP_PENDING_PLAYBACK) == ""

    # Second onPlayBackStarted doesn't double-claim
    player.onPlayBackStarted()
    assert len(sent_requests) == 1

    # Simulate run_service tick at +25s, pause, resume, seek to 92%, stop (with network error swallowed)
    class _ScriptedMonitor:
        def __init__(self) -> None:
            self._step = 0

        def waitForAbort(self, timeout: float = 0) -> bool:
            self._step += 1
            if self._step == 1:
                clock["now"] = 1_025.0
                kodi_env.player_time_s = 25.0
                return False
            if self._step == 2:
                clock["now"] = 1_026.0
                player.onPlayBackPaused()
                clock["now"] = 1_027.0
                player.onPlayBackResumed()
                clock["now"] = 1_028.0
                player.onPlayBackSeek(92_000, 67_000)
                clock["now"] = 1_029.0
                player.onPlayBackStopped()
                return True
            return True

    service.run_service(monitor=_ScriptedMonitor(), player=player)

    states = [
        (method, urllib.parse.urlsplit(url).path, params.get("state"), params.get("time"))
        for method, url, params, _ in sent_requests
        if params is not None
    ]
    assert states == [
        ("POST", "/:/timeline", "playing", 0),
        ("POST", "/:/timeline", "playing", 25_000),
        ("POST", "/:/timeline", "paused", 25_000),
        ("POST", "/:/timeline", "playing", 25_000),
        ("POST", "/:/timeline", "playing", 92_000),
        ("POST", "/:/timeline", "stopped", 92_000),
        ("PUT", "/:/scrobble", None, None),
    ]
    # Network error on stopped timeline was logged with LOGWARNING and never showed a popup
    assert any(level == xbmc.LOGWARNING for _, level in kodi_env.logs)
    assert kodi_env.notifications == []

    # Second session ending naturally via onPlayBackEnded() emits stopped + scrobble
    sent_requests.clear()
    pending2 = PendingPlayback(
        rating_key="43",
        key="/library/metadata/43",
        duration_ms=50_000,
        base_url="https://203.0.113.5:32400",
        token="fake-srv-token",
        verify_ssl=False,
        part_key="/library/parts/430/ep.mkv",
        created_at=2_000.0,
    )
    kodi_env.windows[10000].setProperty(kodi_settings.PROP_PENDING_PLAYBACK, pending2.to_json())
    kodi_env.player_playing_file = "https://203.0.113.5:32400/library/parts/430/ep.mkv?X-Plex-Token=fake-srv-token"
    clock["now"] = 2_000.0
    player.onPlayBackStarted()
    clock["now"] = 2_010.0
    kodi_env.player_time_s = 10.0
    player.poll_tick()
    clock["now"] = 2_015.0
    player.onPlayBackEnded()

    ended_paths = [
        (method, urllib.parse.urlsplit(url).path, params.get("state"))
        for method, url, params, _ in sent_requests
        if params is not None
    ]
    assert ended_paths == [
        ("POST", "/:/timeline", "playing"),
        ("POST", "/:/timeline", "stopped"),
        ("PUT", "/:/scrobble", None),
    ]

    # Third session failing via onPlayBackError() flushes stopped timeline and resets tracker
    sent_requests.clear()
    pending3 = PendingPlayback(
        rating_key="44",
        key="/library/metadata/44",
        duration_ms=100_000,
        base_url="https://203.0.113.5:32400",
        token="fake-srv-token",
        verify_ssl=False,
        part_key="/library/parts/440/err.mkv",
        created_at=3_000.0,
    )
    kodi_env.windows[10000].setProperty(kodi_settings.PROP_PENDING_PLAYBACK, pending3.to_json())
    kodi_env.player_playing_file = "https://203.0.113.5:32400/library/parts/440/err.mkv?X-Plex-Token=fake-srv-token"
    clock["now"] = 3_000.0
    player.onPlayBackStarted()
    assert player._tracker.is_active is True
    clock["now"] = 3_010.0
    kodi_env.player_time_s = 10.0
    player.poll_tick()
    clock["now"] = 3_015.0
    player.onPlayBackError()

    assert player._tracker.is_active is False
    error_paths = [
        (method, urllib.parse.urlsplit(url).path, params.get("state"), params.get("time"))
        for method, url, params, _ in sent_requests
        if params is not None
    ]
    assert error_paths == [
        ("POST", "/:/timeline", "playing", 0),
        ("POST", "/:/timeline", "stopped", 10_000),
    ]
