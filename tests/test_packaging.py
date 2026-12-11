from __future__ import annotations

import ast
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN_KODI_MODULES = frozenset({"xbmc", "xbmcaddon", "xbmcgui", "xbmcplugin", "xbmcvfs"})
EXCLUDED_SEGMENTS = frozenset(
    {
        "tests",
        "docs",
        "scripts",
        ".git",
        "dist",
        "__pycache__",
        ".superpowers",
        ".worktrees",
        ".pytest_cache",
    }
)


def test_build_addon_zip_structure_and_exclusions(tmp_path: Path) -> None:
    from scripts.build_zip import build_addon_zip

    zip_path = build_addon_zip(REPO_ROOT, tmp_path)

    assert zip_path == tmp_path / "plugin.video.plex_direct-0.1.0.zip"
    assert zip_path.is_file()

    with zipfile.ZipFile(zip_path, "r") as zf:
        assert zf.testzip() is None
        names = zf.namelist()
        assert names, "Zip archive must not be empty"

        for name in names:
            assert "\\" not in name, f"Non-POSIX path separator in zip entry: {name}"
            assert name.startswith("plugin.video.plex_direct/"), (
                f"Entry does not start with add-on root folder: {name}"
            )
            rel = name[len("plugin.video.plex_direct/") :]
            parts = [part for part in rel.split("/") if part]
            assert not (set(parts) & EXCLUDED_SEGMENTS), f"Excluded path included in zip: {name}"
            assert not name.endswith((".pyc", ".pyo")), f"Compiled bytecode included in zip: {name}"

        expected_entries = {
            "plugin.video.plex_direct/addon.xml",
            "plugin.video.plex_direct/addon.py",
            "plugin.video.plex_direct/service.py",
            "plugin.video.plex_direct/resources/settings.xml",
            "plugin.video.plex_direct/resources/icon.png",
            "plugin.video.plex_direct/resources/fanart.png",
            "plugin.video.plex_direct/resources/language/resource.language.es_es/strings.po",
            "plugin.video.plex_direct/resources/language/resource.language.en_gb/strings.po",
            "plugin.video.plex_direct/resources/lib/__init__.py",
            "plugin.video.plex_direct/resources/lib/kodi_settings.py",
            "plugin.video.plex_direct/resources/lib/kodi_ui.py",
        }
        core_dir = REPO_ROOT / "resources" / "lib" / "plex_direct"
        for py_file in sorted(core_dir.glob("*.py")):
            expected_entries.add(f"plugin.video.plex_direct/resources/lib/plex_direct/{py_file.name}")

        name_set = set(names)
        missing = sorted(expected_entries - name_set)
        assert not missing, f"Missing required zip entries: {missing}"

        addon_xml_bytes = zf.read("plugin.video.plex_direct/addon.xml")
        addon_root = ET.fromstring(addon_xml_bytes.decode("utf-8"))
        assert addon_root.tag == "addon"
        assert addon_root.attrib.get("id") == "plugin.video.plex_direct"
        assert addon_root.attrib.get("version") == "0.1.0"


def test_pure_core_never_imports_kodi_modules() -> None:
    core_dir = REPO_ROOT / "resources" / "lib" / "plex_direct"
    py_files = sorted(core_dir.rglob("*.py"))
    assert py_files, "Expected pure-Python core modules under resources/lib/plex_direct/"

    violations: list[str] = []
    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top_mod = alias.name.split(".")[0]
                    if top_mod in FORBIDDEN_KODI_MODULES:
                        violations.append(f"{py_file.name}:{node.lineno} imports {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    top_mod = node.module.split(".")[0]
                    if top_mod in FORBIDDEN_KODI_MODULES:
                        violations.append(f"{py_file.name}:{node.lineno} imports from {node.module}")

    assert not violations, f"Forbidden Kodi imports in pure core: {violations}"
