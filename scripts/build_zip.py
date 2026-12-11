from __future__ import annotations

import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

FIXED_ZIP_DATE_TIME = (2024, 1, 1, 0, 0, 0)
TOP_LEVEL_FILES = ("addon.xml", "addon.py", "service.py")
EXCLUDED_DIR_NAMES = frozenset({"__pycache__", ".git", ".pytest_cache", ".superpowers", ".worktrees"})
EXCLUDED_SUFFIXES = frozenset({".pyc", ".pyo"})
EXCLUDED_FILENAMES = frozenset({".DS_Store", "Thumbs.db"})


def _read_addon_metadata(addon_xml_path: Path) -> tuple[str, str]:
    """Extract and validate add-on id and version from addon.xml."""
    if not addon_xml_path.is_file():
        raise FileNotFoundError(f"Missing addon.xml at {addon_xml_path}")
    root = ET.parse(addon_xml_path).getroot()
    addon_id = (root.attrib.get("id") or "").strip()
    version = (root.attrib.get("version") or "").strip()
    if not addon_id or not version:
        raise ValueError(f"Invalid addon.xml metadata in {addon_xml_path}: id={addon_id!r}, version={version!r}")
    return addon_id, version


def _should_include_resource(rel_path: Path) -> bool:
    """Return True if a file under resources/ belongs in the distributable zip."""
    if any(part in EXCLUDED_DIR_NAMES for part in rel_path.parts):
        return False
    if rel_path.name in EXCLUDED_FILENAMES:
        return False
    if rel_path.suffix.lower() in EXCLUDED_SUFFIXES:
        return False
    return True


def _collect_addon_files(repo_root: Path) -> list[tuple[Path, str]]:
    """Collect (source_path, relative_posix_path) pairs deterministically."""
    collected: list[tuple[Path, str]] = []

    for filename in TOP_LEVEL_FILES:
        src = repo_root / filename
        if not src.is_file():
            raise FileNotFoundError(f"Missing required add-on file: {src}")
        collected.append((src, filename))

    resources_dir = repo_root / "resources"
    if not resources_dir.is_dir():
        raise FileNotFoundError(f"Missing required resources directory: {resources_dir}")

    for path in resources_dir.rglob("*"):
        if not path.is_file():
            continue
        rel_to_repo = path.relative_to(repo_root)
        if _should_include_resource(rel_to_repo):
            collected.append((path, rel_to_repo.as_posix()))

    collected.sort(key=lambda item: item[1])
    return collected


def build_addon_zip(repo_root: Path, output_dir: Path) -> Path:
    """Package the Kodi add-on into output_dir/<addon_id>-<version>.zip."""
    resolved_root = Path(repo_root).resolve()
    resolved_output = Path(output_dir).resolve()

    addon_id, version = _read_addon_metadata(resolved_root / "addon.xml")
    files = _collect_addon_files(resolved_root)

    resolved_output.mkdir(parents=True, exist_ok=True)
    zip_path = resolved_output / f"{addon_id}-{version}.zip"

    with zipfile.ZipFile(zip_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for src_path, rel_posix in files:
            arcname = f"{addon_id}/{rel_posix}"
            zinfo = zipfile.ZipInfo(filename=arcname, date_time=FIXED_ZIP_DATE_TIME)
            zinfo.compress_type = zipfile.ZIP_DEFLATED
            zinfo.external_attr = 0o644 << 16
            zf.writestr(zinfo, src_path.read_bytes())

    return zip_path


def main() -> int:
    repo_root = Path(__file__).resolve().parents[1]
    output_dir = repo_root / "dist"
    zip_path = build_addon_zip(repo_root, output_dir)
    print(f"Built Kodi add-on archive: {zip_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
