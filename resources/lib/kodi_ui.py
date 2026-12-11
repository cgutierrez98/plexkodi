"""Kodi 21 InfoTagVideo ListItem builders and UI dialog helpers."""

from __future__ import annotations

import posixpath
from typing import Iterable, Optional, Sequence

import xbmc
import xbmcgui

from resources.lib.kodi_settings import KodiSettings
from resources.lib.plex_direct.models import MediaItem, MediaVersion

ADDON_TITLE = "Plex Direct"

_MEDIA_TYPE_MAP = {
    "movie": "movie",
    "show": "tvshow",
    "tvshow": "tvshow",
    "season": "season",
    "episode": "episode",
}

_KIND_STRING_IDS = {
    "local": 30110,
    "remote_direct": 30111,
    "remote_ip": 30112,
    "relay": 30113,
    "manual": 30114,
}

_DEFAULT_STRINGS: dict[int, str] = {
    30100: "Iniciar sesión en Plex (código PIN)",
    30101: "Ajustes",
    30102: "Seguir viendo",
    30103: "Añadido recientemente",
    30104: "Buscar",
    30105: "Cambiar servidor",
    30106: "Reconectar",
    30107: "Siguiente página",
    30108: "Marcar como visto en Plex",
    30109: "Marcar como no visto en Plex",
    30110: "Local",
    30111: "Remoto directo",
    30112: "IP remota",
    30113: "Relay lento",
    30114: "Manual",
    30115: "Seleccionar versión de vídeo",
    30116: "Seleccionar servidor Plex",
    30117: "Propio",
    30118: "Compartido",
    30119: "Buscar en Plex",
    30120: "Sesión iniciada en Plex",
    30121: "Sesión cerrada",
    30122: "Ve a https://plex.tv/link e introduce el código: {code}",
    30123: "Inicio de sesión cancelado",
    30124: "El código PIN ha expirado. Inténtalo de nuevo.",
    30125: "Conectado: {status}",
    30126: "Error de conexión: {error}",
    30127: "Servidor seleccionado: {name}",
    30128: "No se encontraron servidores Plex",
    30129: "No se encontró un flujo reproducible",
    30130: "Se requiere iniciar sesión en Plex",
    30131: "Sin conexión al servidor — Reconectar",
    30132: "Marcado como visto en Plex",
    30133: "Marcado como no visto en Plex",
    30134: "Error al ejecutar la acción: {error}",
}


def localize(settings: Optional[KodiSettings], string_id: int) -> str:
    """Resolve a localized string via KodiSettings with built-in fallback."""
    fallback = _DEFAULT_STRINGS.get(string_id, "")
    if settings is None:
        return fallback
    return settings.get_string(string_id, default=fallback)


def format_connection_status(
    kind: str,
    latency_ms: int,
    server_name: str,
    settings: Optional[KodiSettings] = None,
) -> str:
    """Format human-readable connection badge such as '[Remoto directo · 42 ms] Server'."""
    kind_id = _KIND_STRING_IDS.get(kind)
    kind_label = localize(settings, kind_id) if kind_id is not None else (kind or "Plex")
    display_server = server_name or "Plex"
    return f"[{kind_label} · {int(latency_ms)} ms] {display_server}"


def _format_item_label(item: MediaItem, show_prefix: bool = False) -> str:
    if item.item_type == "episode" and item.parent_index is not None and item.index is not None:
        ep_code = f"{item.parent_index}x{item.index:02d}"
        if show_prefix and item.grandparent_title:
            return f"{item.grandparent_title} — {ep_code} {item.title}"
        return f"{ep_code} {item.title}"
    return item.title


def _apply_artwork(li: xbmcgui.ListItem, thumb_url: str, fanart_url: str) -> None:
    art: dict[str, str] = {}
    if thumb_url:
        art["thumb"] = thumb_url
        art["poster"] = thumb_url
    if fanart_url:
        art["fanart"] = fanart_url
    if art:
        li.setArt(art)


def build_directory_listitem(
    label: str,
    thumb_url: str = "",
    fanart_url: str = "",
    is_playable: bool = False,
) -> xbmcgui.ListItem:
    """Build a lightweight Kodi ListItem for menu entries, sections, and pagination."""
    li = xbmcgui.ListItem(label=label, offscreen=True)
    li.setProperty("IsPlayable", "true" if is_playable else "false")
    _apply_artwork(li, thumb_url=thumb_url, fanart_url=fanart_url)
    return li


def build_media_listitem(
    item: MediaItem,
    play_url: str,
    thumb_url: str = "",
    fanart_url: str = "",
    context_actions: Optional[Iterable[tuple[str, str]]] = None,
    is_playable: bool = True,
    label: Optional[str] = None,
    show_prefix: bool = False,
) -> xbmcgui.ListItem:
    """Build a Kodi 21 ListItem populated exclusively via InfoTagVideo (getVideoInfoTag)."""
    display_label = label if label is not None else _format_item_label(item, show_prefix=show_prefix)
    li = xbmcgui.ListItem(label=display_label, offscreen=True)
    if play_url:
        li.setPath(play_url)
    li.setProperty("IsPlayable", "true" if is_playable else "false")
    _apply_artwork(li, thumb_url=thumb_url, fanart_url=fanart_url)

    tag = li.getVideoInfoTag()
    tag.setTitle(item.title)
    if item.original_title:
        tag.setOriginalTitle(item.original_title)
    if item.year is not None:
        tag.setYear(int(item.year))
    if item.plot:
        tag.setPlot(item.plot)
    if item.genres:
        tag.setGenres(list(item.genres))

    duration_s = int(item.duration_ms // 1000) if item.duration_ms > 0 else 0
    if duration_s > 0:
        tag.setDuration(duration_s)

    media_type = _MEDIA_TYPE_MAP.get(item.item_type)
    if media_type:
        tag.setMediaType(media_type)

    if item.grandparent_title:
        tag.setTvShowTitle(item.grandparent_title)

    if item.item_type == "season":
        if item.index is not None:
            tag.setSeason(int(item.index))
    elif item.item_type == "episode":
        if item.parent_index is not None:
            tag.setSeason(int(item.parent_index))
        if item.index is not None:
            tag.setEpisode(int(item.index))

    if item.view_count > 0:
        tag.setPlaycount(int(item.view_count))

    if item.view_offset_ms > 0:
        resume_s = float(item.view_offset_ms) / 1000.0
        if duration_s > 0:
            tag.setResumePoint(resume_s, float(duration_s))
        else:
            tag.setResumePoint(resume_s)

    if context_actions:
        actions = list(context_actions)
        if actions:
            li.addContextMenuItems(actions)

    return li


def _format_version_label(version: MediaVersion) -> str:
    tokens: list[str] = []
    if version.video_resolution:
        res = version.video_resolution.strip()
        tokens.append(f"{res}p" if res.isdigit() else res.upper())
    if version.video_codec:
        tokens.append(version.video_codec.strip().upper())
    if version.bitrate_kbps > 0:
        if version.bitrate_kbps >= 1000:
            tokens.append(f"{version.bitrate_kbps / 1000.0:.1f} Mbps")
        else:
            tokens.append(f"{version.bitrate_kbps} kbps")
    if version.parts and version.parts[0].file:
        filename = posixpath.basename(version.parts[0].file.replace("\\", "/"))
        if filename:
            tokens.append(filename)
    return " · ".join(tokens) if tokens else f"Media {version.media_id}"


def select_media_version(
    versions: Sequence[MediaVersion],
    heading: str = "Seleccionar versión de vídeo",
) -> Optional[MediaVersion]:
    """Prompt the user to pick a MediaVersion when multiple encodings exist."""
    if not versions:
        return None
    if len(versions) == 1:
        return versions[0]
    labels = [_format_version_label(version) for version in versions]
    selected = xbmcgui.Dialog().select(heading, labels)
    if selected < 0 or selected >= len(versions):
        return None
    return versions[selected]


def select_option(heading: str, options: list[str]) -> int:
    """Show a Kodi selection dialog and return the chosen index (or -1 if cancelled)."""
    return int(xbmcgui.Dialog().select(heading, options))


def notify(
    message: str,
    heading: str = ADDON_TITLE,
    icon: str = xbmcgui.NOTIFICATION_INFO,
    time_ms: int = 4000,
) -> None:
    """Display a non-blocking Kodi toast notification."""
    xbmcgui.Dialog().notification(heading, message, icon, time_ms)


def show_ok(message: str, heading: str = ADDON_TITLE) -> None:
    """Display a modal OK dialog."""
    xbmcgui.Dialog().ok(heading, message)


def prompt_search(heading: str) -> Optional[str]:
    """Show Kodi's on-screen keyboard and return trimmed query or None if cancelled."""
    kb = xbmc.Keyboard("", heading)
    kb.doModal()
    if not kb.isConfirmed():
        return None
    query = str(kb.getText() or "").strip()
    return query or None


def create_progress_dialog(heading: str, message: str) -> xbmcgui.DialogProgress:
    """Create and open a Kodi progress dialog."""
    dialog = xbmcgui.DialogProgress()
    dialog.create(heading, message)
    return dialog
