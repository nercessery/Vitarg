"""Auto-rename and custom naming utilities for Vitarg."""
from __future__ import annotations
import datetime, os, re, sys
from pathlib import Path


_WIN_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

_KNOWN_EXTS = {
    ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tiff", ".tif", ".ico", ".heic", ".svg",
    ".pdf", ".docx", ".txt", ".html", ".htm", ".md",
    ".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v", ".wmv", ".flv",
    ".mp3", ".wav", ".flac", ".aac", ".ogg", ".m4a", ".opus", ".wma", ".aiff", ".ac3", ".alac", ".amr",
    ".zip", ".7z", ".tar", ".gz", ".tgz",
}


def format_rename(original_path: str | Path, pattern_or_name: str, ext: str, index: int = 1) -> str:
    """Generate a clean new filename based on a pattern or custom name."""
    orig = Path(original_path)
    stem = orig.stem
    if orig.name.lower().endswith(".tar.gz"):
        stem = orig.name[:-7]

    now = datetime.datetime.now()
    date_str = now.strftime("%Y%m%d")
    time_str = now.strftime("%H%M%S")
    clean_ext = f".{ext.lstrip('.')}" if ext else ""

    p = pattern_or_name.strip()
    if not p:
        return f"{stem}{clean_ext}"

    # If user typed an existing or conflicting extension, strip it (e.g. photo.png when converting to .jpg)
    p_path = Path(p)
    if p_path.suffix and p_path.suffix.lower() != clean_ext.lower():
        if p_path.suffix.lower() in _KNOWN_EXTS:
            p = p_path.stem

    # Replace template variables if present
    if any(k in p for k in ("{name}", "{date}", "{time}", "{num}", "{ext}")):
        name = p.replace("{name}", stem)
        name = name.replace("{date}", date_str)
        name = name.replace("{time}", time_str)
        name = name.replace("{num}", f"{index:02d}")
        name = name.replace("{ext}", clean_ext.lstrip("."))
    else:
        # User entered a literal name like "vacation_pic"
        # If multiple files, append index
        if index > 1:
            name = f"{p}_{index:02d}"
        else:
            name = p

    # Sanitize control chars and invalid Windows filename characters: \ / : * ? " < > |
    name = re.sub(r'[\x00-\x1f\\/*?:"<>|]', "", name).strip()
    name = name.rstrip(". ")
    if not name:
        name = stem
    if name.split(".")[0].upper() in _WIN_RESERVED:
        name = f"{name}_"

    if clean_ext and not name.lower().endswith(clean_ext.lower()):
        name = f"{name}{clean_ext}"
    return name


def apply_custom_rename(created_paths: list[str], custom_name: str, start_index: int = 1) -> list[str]:
    """Rename newly created output files according to custom_name pattern."""
    if not custom_name or not custom_name.strip():
        return created_paths

    def _key(n: str) -> str:
        return n.lower() if sys.platform == "win32" else n

    dir_entries: dict[Path, set[str]] = {}
    new_paths = []
    for i, p_str in enumerate(created_paths, start=start_index):
        p = Path(p_str)
        if not p.exists():
            new_paths.append(p_str)
            continue

        if p.is_dir():
            ext = ""
        elif p.name.lower().endswith(".tar.gz"):
            ext = ".tar.gz"
        else:
            ext = p.suffix
        new_name = format_rename(p, custom_name, ext, index=i)
        target = p.parent / new_name

        if target == p:
            new_paths.append(str(p))
            continue

        # Avoid collision with other existing files using lazy per-parent scandir cache
        existing = dir_entries.get(p.parent)
        collides = (_key(target.name) in existing) if existing is not None else target.exists()
        if collides and target != p:
            if existing is None:
                try:
                    existing = {_key(e.name) for e in os.scandir(p.parent)}
                except OSError:
                    existing = None
                if existing is not None:
                    dir_entries[p.parent] = existing
            counter = 2
            is_targz = target.name.lower().endswith(".tar.gz")
            stem = target.name[:-7] if is_targz else target.stem
            while True:
                cand_name = f"{stem}_{counter:02d}.tar.gz" if is_targz else f"{stem}_{counter:02d}{ext}"
                cand = p.parent / cand_name
                if existing is not None:
                    if _key(cand_name) not in existing:
                        target = cand
                        break
                elif not cand.exists() or cand == p:
                    target = cand
                    break
                counter += 1

        try:
            try:
                p.replace(target)
            except OSError:
                p.rename(target)
            if p.parent in dir_entries:
                dir_entries[p.parent].discard(_key(p.name))
                dir_entries[p.parent].add(_key(target.name))
            new_paths.append(str(target))
        except Exception:
            new_paths.append(p_str)

    return new_paths
