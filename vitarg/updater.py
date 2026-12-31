"""GitHub Releases auto-updater for Vitarg: checks for updates, downloads setup, and launches installer.
On Linux, strictly ignores Windows .exe / .msi installers and Windows delta .zip archives,
and only selects native Linux packages (.tar.gz, .AppImage, .deb, .rpm).
"""
from __future__ import annotations
import fnmatch, hashlib, http.client, json, os, platform, re, shlex, shutil, stat, subprocess, sys, tarfile, tempfile, threading, time, zipfile
from pathlib import Path
from typing import Optional
import urllib.request
import urllib.error

from . import engine, __version__
from .settings import Settings

GITHUB_REPOS = ["nercessery/Vitarg"]
USER_AGENT = f"Vitarg-App/{__version__}"
WINDOWS_EXTS = (".exe", ".msi", ".bat", ".cmd", ".ps1", ".vbs", ".dll")
MAX_DOWNLOAD_BYTES = 1024 * 1024 * 1024  # 1 GiB
MAX_DELTA_ENTRIES = 20_000
MAX_DELTA_BYTES = 1024 * 1024 * 1024     # 1 GiB
UPDATE_CACHE_TTL = 3600                  # 1 hour

_STALE_TEMP_PATTERNS = (
    "Vitarg*.exe",
    "Vitarg-*.zip",
    "Vitarg-*.tar.gz",
    "vitarg_staged*",
    "vitarg_linux_upd_*",
    "vitarg_apply_linux_update*.sh",
    "vitarg_apply_delta.bat",
    "vitarg_stale_*.txt",
    "Vitarg*.part",
)


def _install_root() -> Path:
    """Return the actual Vitarg installation root (handles PyInstaller 6+ _internal layout)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return engine.app_dir()


def _safe_extract_tar_member(tf: tarfile.TarFile, member: tarfile.TarInfo, staging_dir: Path) -> bool:
    """Safely extract a single tar member into staging_dir, blocking path/symlink traversal and Windows files."""
    if not member.name or member.name.startswith("/") or "\\" in member.name:
        return False
    parts = Path(member.name).parts
    if ".." in parts:
        return False
    if member.name.lower().endswith(WINDOWS_EXTS):
        return False
    if member.isdev() or member.ischr() or member.isblk() or member.isfifo():
        return False
    dest = (staging_dir / member.name).resolve()
    root_resolved = staging_dir.resolve()
    try:
        dest.relative_to(root_resolved)
    except ValueError:
        return False
    if member.issym() or member.islnk():
        link_target = Path(member.linkname)
        if link_target.is_absolute():
            return False
        resolved_link = (dest.parent / link_target).resolve() if member.issym() else (root_resolved / link_target).resolve()
        try:
            resolved_link.relative_to(root_resolved)
        except ValueError:
            return False
    try:
        tf.extract(member, staging_dir, filter="data")
    except TypeError:
        tf.extract(member, staging_dir)
    return True

try:
    from PySide6.QtCore import Qt, QThread, Signal, QTimer
    from PySide6.QtWidgets import (QWidget, QLabel, QPushButton, QVBoxLayout, QHBoxLayout,
                                   QProgressBar, QTextEdit)
    from .theme import Panel
    _HAS_QT = True
except ImportError:
    _HAS_QT = False
    class QThread:
        def __init__(self, parent=None): pass
        def start(self): pass
    def Signal(*a, **k):
        class _Sig:
            def connect(self, fn): pass
            def emit(self, *a, **k): pass
        return _Sig()
    class Panel: pass


def _is_windows_only_asset(name: str) -> bool:
    """Return True if a GitHub release asset filename belongs to Windows."""
    n = name.lower().strip()
    if n.endswith(WINDOWS_EXTS):
        return True
    if any(tok in n for tok in ("win32", "win64", "windows", "-setup", "_setup", "setup.")):
        return True
    # Vitarg-app.zip / Vitarg-update.zip without 'linux' are Windows delta zips built by build.ps1
    if n in ("vitarg-app.zip", "vitarg-update.zip") or (n.endswith("-app.zip") and "linux" not in n):
        return True
    return False


def _is_linux_compatible_asset(name: str) -> bool:
    """Return True if a GitHub release asset filename is a valid Linux distribution package."""
    n = name.lower().strip()
    if _is_windows_only_asset(n):
        return False
    if n.endswith((".dmg", ".pkg")) or any(tok in n for tok in ("macos", "darwin", "osx")):
        return False
    if "linux" in n and n.endswith((".tar.gz", ".tgz", ".tar.xz", ".appimage", ".deb", ".rpm", ".zip")):
        return True
    if n.endswith((".tar.gz", ".tgz", ".tar.xz", ".appimage", ".deb", ".rpm")):
        return True
    return False


def parse_semver(tag: str) -> tuple[int, ...]:
    """Parse 'v2.1.0' or '1.0.3.2' into (2, 1, 0) or (1, 0, 3, 2)."""
    clean = re.sub(r"^[vV]", "", tag.strip())
    parts = []
    for p in clean.split("."):
        try:
            parts.append(int(p))
        except ValueError:
            m = re.match(r"\d+", p)
            parts.append(int(m.group(0)) if m else 0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def compute_file_sha256(path: Path) -> str:
    """Compute SHA-256 hash of a file efficiently in 64KB chunks."""
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            while chunk := f.read(65536):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return ""


def generate_manifest(app_root: Path, version: str = __version__) -> dict:
    """Generate a manifest mapping relative file paths to their size and SHA-256 hash."""
    app_root = Path(app_root).resolve()
    manifest = {
        "version": version,
        "generated_at": int(time.time()),
        "files": {},
    }
    is_junction = getattr(os.path, "isjunction", None)
    for root, dirs, files in os.walk(app_root, followlinks=False):
        dirs[:] = sorted(
            d for d in dirs
            if not d.startswith((".", "__pycache__"))
            and not (is_junction and is_junction(os.path.join(root, d)))
        )
        for fn in sorted(files):
            if fn.startswith("."):
                continue
            item = Path(root) / fn
            if sys.platform != "win32" and item.suffix.lower() in WINDOWS_EXTS:
                continue
            rel = item.relative_to(app_root).as_posix()
            try:
                sz = item.stat().st_size
                sha = compute_file_sha256(item)
                manifest["files"][rel] = {"size": sz, "sha256": sha}
            except OSError:
                pass
    return manifest


def diff_local_with_manifest(app_root: Path, manifest: dict) -> dict:
    """Compare local installed files with remote release manifest."""
    app_root = Path(app_root).resolve()
    files_map = manifest.get("files", {})

    # Check critical tools
    if sys.platform == "win32":
        crit_tools = ["tools/ffmpeg.exe", "tools/ffprobe.exe", "tools/pandoc.exe"]
    else:
        crit_tools = ["tools/ffmpeg", "tools/ffprobe", "tools/pandoc"]

    tools_intact = True
    for ct in crit_tools:
        local_tool = app_root / ct
        if not local_tool.exists() or local_tool.stat().st_size < 1000:
            tools_intact = False
            break

    to_update = []
    unchanged = []
    for rel_str, meta in files_map.items():
        if sys.platform != "win32" and rel_str.lower().endswith(WINDOWS_EXTS):
            continue
        lp = app_root / rel_str
        if not lp.exists():
            to_update.append(rel_str)
            continue
        try:
            if lp.stat().st_size != meta.get("size", 0):
                to_update.append(rel_str)
                continue
            if meta.get("sha256") and compute_file_sha256(lp) != meta["sha256"]:
                to_update.append(rel_str)
                continue
            unchanged.append(rel_str)
        except Exception:
            to_update.append(rel_str)

    # Detect stale files inside _internal (clean up old version leftovers)
    stale_files = []
    internal_dir = app_root / "_internal"
    if internal_dir.exists():
        is_junction = getattr(os.path, "isjunction", None)
        for root, dirs, files in os.walk(internal_dir, followlinks=False):
            dirs[:] = [
                d for d in dirs
                if not (is_junction and is_junction(os.path.join(root, d)))
            ]
            for fn in files:
                item = Path(root) / fn
                rel_str = item.relative_to(app_root).as_posix()
                if rel_str not in files_map:
                    stale_files.append(rel_str)

    return {
        "tools_intact": tools_intact,
        "to_update": to_update,
        "unchanged": unchanged,
        "stale_files": stale_files,
    }


def clean_stale_temp_installers(max_age_seconds: int = 1800) -> int:
    """Clean up old downloaded installer executables and packages from temp directory.
    On Linux, immediately removes any stray .exe files regardless of age.
    """
    temp_dir = Path(tempfile.gettempdir())
    now = time.time()
    removed = 0
    try:
        with os.scandir(temp_dir) as it:
            for entry in it:
                name = entry.name
                if not any(fnmatch.fnmatch(name, pat) for pat in _STALE_TEMP_PATTERNS):
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                    is_exe_on_linux = (
                        sys.platform != "win32"
                        and Path(name).suffix.lower() in WINDOWS_EXTS
                    )
                    if is_exe_on_linux or (now - st.st_mtime) > max_age_seconds:
                        if entry.is_dir(follow_symlinks=False):
                            shutil.rmtree(entry.path, ignore_errors=True)
                        else:
                            os.unlink(entry.path)
                        removed += 1
                except OSError:
                    pass
    except OSError:
        pass
    return removed


def _update_cache_path() -> Path:
    return Settings.path().parent / "update_cache.json"


def _load_update_cache(cache_key: list) -> Optional[dict]:
    path = _update_cache_path()
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("key") == cache_key:
                return data
    except (OSError, ValueError):
        pass
    return None


def _save_update_cache(payload: dict) -> None:
    path = _update_cache_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".update_cache.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def check_github_update_detailed(current_version: str, interactive: bool = False) -> tuple[Optional[dict], str]:
    """Check GitHub API for a newer release. Returns (release_dict or None, status_message)."""
    cur_v = parse_semver(current_version)
    if sys.platform == "win32":
        has_local_tools = bool(
            engine.find_tool("ffmpeg")
            and engine.find_tool("ffprobe")
            and engine.find_tool("pandoc")
        )
    else:
        has_local_tools = False

    cache_key = [current_version, sys.platform, has_local_tools]
    cached = _load_update_cache(cache_key)
    if not interactive and cached is not None:
        checked_at = cached.get("checked_at", 0)
        if isinstance(checked_at, (int, float)) and (time.time() - checked_at) < UPDATE_CACHE_TTL:
            if "status" in cached:
                return cached.get("release"), cached.get("status", "")

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
    }
    last_err = ""
    for repo in GITHUB_REPOS:
        endpoints = [
            f"https://api.github.com/repos/{repo}/releases/latest",
            f"https://api.github.com/repos/{repo}/releases?per_page=1",
        ]
        for url in endpoints:
            req_headers = dict(headers)
            if cached is not None and cached.get("url") == url and cached.get("etag"):
                req_headers["If-None-Match"] = cached["etag"]
            try:
                req = urllib.request.Request(url, headers=req_headers)
                with urllib.request.urlopen(req, timeout=10) as resp:
                    if resp.status == 200:
                        raw = json.loads(resp.read().decode("utf-8"))
                        etag = resp.headers.get("ETag", "")
                        if isinstance(raw, list):
                            published = [r for r in raw if not r.get("draft")]
                            if not published:
                                last_err = f"No releases published yet on {repo}."
                                continue
                            data = published[0]
                        else:
                            data = raw

                        tag = data.get("tag_name", "")
                        remote_v = parse_semver(tag)
                        if remote_v > cur_v:
                            assets = data.get("assets", [])
                            manifest_asset = None
                            sha256sums_asset = None
                            app_zip_asset = None
                            setup_asset = None

                            if sys.platform == "win32":
                                for a in assets:
                                    name = a.get("name", "").lower()
                                    if name == "manifest.json":
                                        manifest_asset = a
                                    elif name == "sha256sums.txt":
                                        sha256sums_asset = a
                                    elif name in ("vitarg-app.zip", "vitarg-update.zip") or name.endswith("-app.zip"):
                                        app_zip_asset = a
                                    elif ("setup" in name or "vitarg" in name) and name.endswith(".exe"):
                                        setup_asset = a
                                if not setup_asset:
                                    for a in assets:
                                        if a.get("name", "").lower().endswith(".exe"):
                                            setup_asset = a
                                            break

                                is_delta = False
                                chosen_asset = None
                                if app_zip_asset and has_local_tools:
                                    is_delta = True
                                    chosen_asset = app_zip_asset
                                elif setup_asset:
                                    chosen_asset = setup_asset
                                elif app_zip_asset:
                                    chosen_asset = app_zip_asset
                            else:
                                # Linux: strictly filter out any Windows .exe / .msi / Windows delta zip assets
                                mach = platform.machine().lower()
                                is_arm = mach in ("aarch64", "arm64", "armv8b", "armv8l")
                                arch_tokens = ("arm64", "aarch64") if is_arm else ("x86_64", "amd64", "linux64")
                                wrong_arch_tokens = ("x86_64", "amd64", "linux64") if is_arm else ("arm64", "aarch64")
                                linux_candidates = []
                                for a in assets:
                                    name = a.get("name", "").lower()
                                    if name == "manifest.json":
                                        manifest_asset = a
                                        continue
                                    if name == "sha256sums.txt":
                                        sha256sums_asset = a
                                        continue
                                    if _is_linux_compatible_asset(name) and not any(tok in name for tok in wrong_arch_tokens):
                                        linux_candidates.append(a)

                                # Prefer architecture-matched .tar.gz or .AppImage
                                for a in linux_candidates:
                                    n = a.get("name", "").lower()
                                    if any(tok in n for tok in arch_tokens) and n.endswith((".tar.gz", ".tgz", ".appimage")):
                                        setup_asset = a
                                        break
                                if not setup_asset and linux_candidates:
                                    setup_asset = linux_candidates[0]

                                is_delta = False
                                chosen_asset = setup_asset

                            if chosen_asset:
                                rel = {
                                    "repo": repo,
                                    "version": tag,
                                    "name": data.get("name") or f"Vitarg {tag}",
                                    "notes": data.get("body", "").strip(),
                                    "download_url": chosen_asset.get("browser_download_url"),
                                    "asset_name": chosen_asset.get("name"),
                                    "size": chosen_asset.get("size", 0),
                                    "is_delta": is_delta,
                                    "manifest_url": manifest_asset.get("browser_download_url") if manifest_asset else None,
                                    "sha256sums_url": sha256sums_asset.get("browser_download_url") if sha256sums_asset else None,
                                    "setup_url": setup_asset.get("browser_download_url") if setup_asset else None,
                                }
                                msg = f"New release {tag} available!"
                            else:
                                expected = ".exe" if sys.platform == "win32" else "Linux (.tar.gz / .AppImage)"
                                rel = None
                                msg = f"Release {tag} found, but no {expected} package is attached to this release."
                        else:
                            rel = None
                            msg = f"You are up to date (Latest release: {tag})."

                        _save_update_cache({
                            "key": cache_key,
                            "url": url,
                            "etag": etag,
                            "checked_at": time.time(),
                            "release": rel,
                            "status": msg,
                        })
                        return rel, msg
            except urllib.error.HTTPError as e:
                if e.code == 304 and cached is not None:
                    updated_cache = dict(cached)
                    updated_cache["checked_at"] = time.time()
                    _save_update_cache(updated_cache)
                    return cached.get("release"), cached.get("status", "")
                if e.code == 404:
                    last_err = f"No public releases found yet on {repo}."
                elif e.code == 403:
                    last_err = "GitHub API rate limit reached. Please wait a few minutes."
                else:
                    last_err = f"GitHub API error {e.code}: {e.reason}"
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                last_err = f"Network error checking GitHub: {e}"
            except Exception as e:
                last_err = f"Error checking GitHub: {e}"

    return None, (last_err or "No releases found on GitHub.")


class UpdateCheckThread(QThread):
    finished_check = Signal(object, str)

    def __init__(self, current_version: str, parent=None, interactive: bool = False):
        super().__init__(parent)
        self.current_version = current_version
        self.interactive = interactive

    def run(self):
        try:
            rel, msg = check_github_update_detailed(self.current_version, interactive=self.interactive)
            self.finished_check.emit(rel, msg)
        except Exception as e:
            self.finished_check.emit(None, f"Update check failed: {e}")


class _DownloadFatalError(Exception):
    """Non-retryable download error (size cap, HTTP 4xx, etc.)."""


class DownloadThread(QThread):
    progress = Signal(float, int, int)       # fraction (0.0 - 1.0), bytes_dl, bytes_total
    finished = Signal(str)                  # path to downloaded file
    failed = Signal(str)                    # error message

    def __init__(self, download_url: str, filename: str, parent=None):
        super().__init__(parent)
        self.url = download_url
        self.filename = filename
        self._cancelled = False

    def cancel(self):
        self._cancelled = True

    def run(self):
        safe_name = Path(self.filename).name
        if not safe_name or safe_name in (".", ".."):
            self.failed.emit("Invalid update filename.")
            return
        if sys.platform != "win32":
            low_fn = safe_name.lower()
            low_url = self.url.lower().split("?", 1)[0]
            if low_fn.endswith(WINDOWS_EXTS) or low_url.endswith(WINDOWS_EXTS) or _is_windows_only_asset(low_fn):
                self.failed.emit("Blocked Windows .exe package download on Linux.")
                return

        target = Path(tempfile.gettempdir()) / safe_name
        part = target.with_name(target.name + ".part")
        max_retries = 3
        block_size = 65536
        headers = {"User-Agent": USER_AGENT}
        last_err = "Download failed"

        for attempt in range(max_retries + 1):
            if self._cancelled:
                part.unlink(missing_ok=True)
                self.failed.emit("Download cancelled")
                return
            part.unlink(missing_ok=True)
            try:
                req = urllib.request.Request(self.url, headers=headers)
                with urllib.request.urlopen(req, timeout=30) as resp:
                    total_raw = resp.headers.get("Content-Length")
                    total = int(total_raw) if total_raw and total_raw.isdigit() else 0
                    if total > MAX_DOWNLOAD_BYTES:
                        raise _DownloadFatalError(f"Download exceeds maximum allowed size ({total} bytes).")
                    downloaded = 0
                    last_emit = 0.0
                    last_pct = -1
                    with open(part, "wb") as f:
                        while True:
                            if self._cancelled:
                                part.unlink(missing_ok=True)
                                self.failed.emit("Download cancelled")
                                return
                            chunk = resp.read(block_size)
                            if not chunk:
                                break
                            downloaded += len(chunk)
                            if downloaded > MAX_DOWNLOAD_BYTES:
                                raise _DownloadFatalError("Download stream exceeded maximum allowed size.")
                            f.write(chunk)
                            now = time.monotonic()
                            frac = (downloaded / total) if total > 0 else 0.5
                            pct = int(frac * 100)
                            if (now - last_emit) >= 0.1 or pct != last_pct:
                                self.progress.emit(frac, downloaded, total)
                                last_emit = now
                                last_pct = pct

                final_frac = min(1.0, downloaded / total) if total > 0 else 1.0
                if last_pct != int(final_frac * 100) or final_frac >= 1.0:
                    self.progress.emit(final_frac, downloaded, total)
                os.replace(part, target)
                self.finished.emit(str(target))
                return
            except _DownloadFatalError as e:
                part.unlink(missing_ok=True)
                target.unlink(missing_ok=True)
                self.failed.emit(str(e))
                return
            except urllib.error.HTTPError as e:
                part.unlink(missing_ok=True)
                last_err = str(e)
                if e.code not in (408, 429, 500, 502, 503, 504) or attempt >= max_retries:
                    target.unlink(missing_ok=True)
                    self.failed.emit(last_err)
                    return
            except (urllib.error.URLError, TimeoutError, http.client.HTTPException, OSError) as e:
                part.unlink(missing_ok=True)
                last_err = str(e)
                if attempt >= max_retries:
                    target.unlink(missing_ok=True)
                    self.failed.emit(last_err)
                    return
            except Exception as e:
                part.unlink(missing_ok=True)
                target.unlink(missing_ok=True)
                self.failed.emit(str(e))
                return

            # Bounded cooperative sleep before transient retry
            delay_steps = int(min(1.0 * (attempt + 1), 2.0) / 0.1)
            for _ in range(delay_steps):
                if self._cancelled:
                    part.unlink(missing_ok=True)
                    self.failed.emit("Download cancelled")
                    return
                time.sleep(0.1)

        part.unlink(missing_ok=True)
        target.unlink(missing_ok=True)
        self.failed.emit(last_err)


def _parse_sha256sums(text: str) -> dict[str, str]:
    """Parse sha256sum-formatted text into {lowercase_name: lowercase_sha256}."""
    sums: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        m = re.match(r"^([0-9a-fA-F]{64})\s+[* ]?(.+)$", line)
        if not m:
            continue
        digest = m.group(1).lower()
        raw_name = m.group(2).strip()
        sums[raw_name.lower()] = digest
        sums[Path(raw_name).name.lower()] = digest
    return sums


def _verify_download_sha256(dl_p: Path, sha256sums_url: Optional[str], asset_name: Optional[str] = None) -> None:
    """Fail-closed SHA-256 verification against SHA256SUMS.txt when sha256sums_url is provided."""
    if not sha256sums_url:
        return
    try:
        req = urllib.request.Request(sha256sums_url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status} fetching SHA256SUMS.txt")
            raw = resp.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise RuntimeError("SHA256SUMS.txt exceeds 1 MiB safety limit")
            sums = _parse_sha256sums(raw.decode("utf-8", errors="replace"))
    except Exception as e:
        raise RuntimeError(f"Could not verify update checksum (SHA256SUMS.txt): {e}") from e

    lookup_names = []
    if asset_name:
        lookup_names.append(asset_name.strip().lower())
        lookup_names.append(Path(asset_name).name.lower())
    lookup_names.append(dl_p.name.lower())

    expected = next((sums[n] for n in lookup_names if n in sums), None)
    if not expected:
        raise RuntimeError(f"SHA256SUMS.txt does not contain a checksum for '{asset_name or dl_p.name}'.")

    actual = compute_file_sha256(dl_p).lower()
    if not actual or actual != expected:
        raise RuntimeError(f"SHA-256 checksum mismatch for {dl_p.name}.")


def _safe_extract_delta_zip(zip_path: Path, staging_dir: Path) -> None:
    """Bounded member-by-member extraction of a Windows delta zip into staging_dir."""
    root_resolved = staging_dir.resolve()
    total_bytes = 0
    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = zf.infolist()
        if len(infos) > MAX_DELTA_ENTRIES:
            raise RuntimeError(f"Delta archive exceeds entry limit ({len(infos)} > {MAX_DELTA_ENTRIES}).")
        for info in infos:
            raw_name = info.filename
            if not raw_name:
                continue
            norm_name = raw_name.replace("\\", "/")
            if norm_name.startswith("/") or os.path.splitdrive(raw_name)[0]:
                raise RuntimeError(f"Unsafe absolute path in delta archive: {raw_name}")
            parts = Path(norm_name).parts
            if ".." in parts:
                raise RuntimeError(f"Unsafe path traversal in delta archive: {raw_name}")
            # Reject symlinks encoded in POSIX external attributes
            if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                raise RuntimeError(f"Syms/links are not permitted in delta archive: {raw_name}")

            dest = (staging_dir / norm_name).resolve()
            try:
                dest.relative_to(root_resolved)
            except ValueError as e:
                raise RuntimeError(f"Delta archive entry escapes staging directory: {raw_name}") from e

            if info.is_dir():
                dest.mkdir(parents=True, exist_ok=True)
                continue

            if info.file_size > MAX_DELTA_BYTES or (total_bytes + info.file_size) > MAX_DELTA_BYTES:
                raise RuntimeError("Delta archive uncompressed size exceeds 1 GiB safety limit.")

            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src_f, open(dest, "wb") as dst_f:
                while chunk := src_f.read(65536):
                    total_bytes += len(chunk)
                    if total_bytes > MAX_DELTA_BYTES:
                        raise RuntimeError("Delta archive stream exceeded 1 GiB safety limit.")
                    dst_f.write(chunk)


def _fetch_stale_internal_files(target_dir: Path, manifest_url: Optional[str]) -> list[Path]:
    """Fetch remote manifest.json and return validated stale _internal file paths to prune."""
    if not manifest_url:
        return []
    req = urllib.request.Request(manifest_url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=10) as resp:
        if resp.status != 200:
            return []
        raw = resp.read(16 * 1024 * 1024 + 1)
        if len(raw) > 16 * 1024 * 1024:
            return []
    manifest_data = json.loads(raw.decode("utf-8"))
    if not isinstance(manifest_data, dict) or not isinstance(manifest_data.get("files"), dict):
        return []
    diff = diff_local_with_manifest(target_dir, manifest_data)
    internal_root = (target_dir / "_internal").resolve()
    stale_paths: list[Path] = []
    for rel_str in diff.get("stale_files", []):
        if not rel_str.startswith("_internal/"):
            continue
        candidate = (target_dir / rel_str).resolve()
        try:
            candidate.relative_to(internal_root)
        except ValueError:
            continue
        if candidate.is_file():
            stale_paths.append(candidate)
    return stale_paths


class UpdateDialog(Panel):
    """Sleek dark glass modal dialog notifying user of an available update and downloading it."""

    def __init__(self, release_info: dict, current_version: str, parent=None):
        super().__init__("Update Available", 500, parent)
        self.info = release_info
        self.cur_v = current_version
        self.dl_thread: Optional[DownloadThread] = None

        mb = self.info.get("size", 0) / 1048576.0
        delta_tag = ""
        if self.info.get("is_delta"):
            delta_tag = f'<br><span style="color: #34D399; font-weight: bold;">⚡ Smart Delta Update ({mb:.1f} MB) — existing tools preserved, fast update</span>'
        else:
            pkg_name = self.info.get("asset_name") or ("Linux Package" if sys.platform != "win32" else "Full Package")
            delta_tag = f'<br><span style="color: #60A5FA;">📦 {pkg_name} ({mb:.1f} MB)</span>'

        ver_label = QLabel(f"A new version of Vitarg is available: <b>{release_info['version']}</b> (Current: {current_version}){delta_tag}")
        ver_label.setWordWrap(True)
        self.body.addWidget(ver_label)

        if release_info.get("notes"):
            notes_lbl = QLabel("Release Notes:")
            notes_lbl.setObjectName("hint")
            self.body.addWidget(notes_lbl)

            notes_box = QTextEdit()
            notes_box.setReadOnly(True)
            notes_box.setFixedHeight(120)
            notes_box.setText(release_info["notes"])
            self.body.addWidget(notes_box)

        self.status = QLabel("Ready to download and install.")
        self.status.setObjectName("hint")
        self.body.addWidget(self.status)

        self.bar = QProgressBar()
        self.bar.setFixedHeight(8)
        self.bar.setTextVisible(False)
        self.bar.setRange(0, 100)
        self.bar.setValue(0)
        self.bar.setStyleSheet("QProgressBar { background: rgba(255,255,255,40); border-radius: 4px; }"
                               "QProgressBar::chunk { background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #7C3AED, stop:1 #A855F7); border-radius: 4px; }")
        self.bar.hide()
        self.body.addWidget(self.bar)

        btns = QHBoxLayout()
        self.btn_later = QPushButton("Later")
        self.btn_later.clicked.connect(self._on_later)
        self.btn_update = QPushButton("Update Now")
        self.btn_update.setObjectName("primary")
        self.btn_update.clicked.connect(self._start_download)
        btns.addWidget(self.btn_later)
        btns.addStretch(1)
        btns.addWidget(self.btn_update)
        self.body.addLayout(btns)

    def _on_later(self):
        if self.dl_thread and self.dl_thread.isRunning():
            self.dl_thread.cancel()
            self.dl_thread.wait(1000)
        self.reject()

    def reject(self):
        if self.dl_thread and self.dl_thread.isRunning():
            self.dl_thread.cancel()
            self.dl_thread.wait(1000)
        super().reject()

    def closeEvent(self, e):
        if self.dl_thread and self.dl_thread.isRunning():
            self.dl_thread.cancel()
            self.dl_thread.wait(1000)
        super().closeEvent(e)

    def _start_download(self):
        self.btn_update.setEnabled(False)
        self.btn_later.setText("Cancel")
        self.bar.show()
        self.status.setText("Connecting to GitHub...")

        default_name = f"Vitarg-Setup-{self.info['version']}.exe" if sys.platform == "win32" else f"Vitarg-linux-x86_64.tar.gz"
        filename = self.info.get("asset_name") or default_name
        self.dl_thread = DownloadThread(self.info["download_url"], filename)
        self.dl_thread.progress.connect(self._on_progress)
        self.dl_thread.finished.connect(self._on_finished)
        self.dl_thread.failed.connect(self._on_failed)
        self.dl_thread.start()

    def _on_progress(self, frac: float, dl: int, total: int):
        pct = int(frac * 100)
        self.bar.setValue(pct)
        mb_dl = dl / 1048576.0
        mb_tot = total / 1048576.0 if total > 0 else 0.0
        if mb_tot > 0:
            self.status.setText(f"Downloading: {mb_dl:.1f} MB / {mb_tot:.1f} MB ({pct}%)")
        else:
            self.status.setText(f"Downloading: {mb_dl:.1f} MB...")

    def _on_finished(self, downloaded_path: str):
        self.bar.setValue(100)
        if sys.platform == "win32":
            self.status.setText("Download complete! Applying update...")
            QTimer.singleShot(500, lambda: self._apply_update_and_exit(downloaded_path))
        else:
            dl_p = Path(downloaded_path)
            target_dir = _install_root()
            can_write = os.access(target_dir, os.W_OK)
            if can_write and dl_p.name.lower().endswith((".tar.gz", ".tgz")):
                self.status.setText("Download complete! Extracting Linux update...")
                QTimer.singleShot(400, lambda: self._apply_linux_update(dl_p, target_dir))
            else:
                if dl_p.suffix.lower() == ".appimage":
                    try:
                        dl_p.chmod(dl_p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
                    except OSError:
                        pass
                self.status.setText(f"Download complete!\nSaved to: {downloaded_path}")
                self.btn_later.setText("Close")
                self.btn_update.setText("Open Folder")
                self.btn_update.setEnabled(True)
                try:
                    self.btn_update.clicked.disconnect()
                except Exception:
                    pass
                self.btn_update.clicked.connect(
                    lambda: subprocess.Popen(["xdg-open", str(dl_p.parent)], env=engine.clean_subprocess_env())
                )

    def _apply_linux_update(self, dl_p: Path, target_dir: Path):
        """Extract Linux .tar.gz update, strip any .exe files, copy over target_dir, and restart."""
        staging_dir = Path(tempfile.mkdtemp(prefix="vitarg_linux_upd_"))
        try:
            with tarfile.open(dl_p, "r:gz") as tf:
                for member in tf.getmembers():
                    _safe_extract_tar_member(tf, member, staging_dir)

            # Locate inner Vitarg directory if wrapped in top-level folder
            src_root = staging_dir / "Vitarg" if (staging_dir / "Vitarg").is_dir() else staging_dir
            for item in src_root.rglob("*"):
                if item.is_file() and item.suffix.lower() in WINDOWS_EXTS:
                    item.unlink(missing_ok=True)

            sh_path = staging_dir / "apply_update.sh"
            if (target_dir / "Vitarg").exists() or (src_root / "Vitarg").exists():
                exe_cmd = shlex.quote(str(target_dir / "Vitarg"))
            else:
                exe_cmd = f"{shlex.quote(sys.executable)} {shlex.quote(str(target_dir / 'run_vitarg.py'))}"

            q_src = shlex.quote(str(src_root))
            q_tgt = shlex.quote(str(target_dir))
            q_stg = shlex.quote(str(staging_dir))
            q_dl = shlex.quote(str(dl_p))
            pid = os.getpid()

            sh_content = (
                "#!/bin/sh\n"
                f"PID={pid}\n"
                "i=0\n"
                'while kill -0 "$PID" 2>/dev/null && [ "$i" -lt 40 ]; do\n'
                "    sleep 0.25\n"
                "    i=$((i + 1))\n"
                "done\n"
                f"cp -af --remove-destination {q_src}/. {q_tgt}/ 2>/dev/null || cp -rf {q_src}/. {q_tgt}/ 2>/dev/null || true\n"
                f"find {q_tgt} -type f \\( -name '*.exe' -o -name '*.bat' -o -name '*.dll' \\) -delete 2>/dev/null || true\n"
                f"chmod +x {q_tgt}/Vitarg {q_tgt}/install.sh {q_tgt}/uninstall.sh 2>/dev/null || true\n"
                f"chmod +x {q_tgt}/tools/ffmpeg {q_tgt}/tools/ffprobe {q_tgt}/tools/pandoc 2>/dev/null || true\n"
                f"nohup {exe_cmd} >/dev/null 2>&1 &\n"
                f"rm -rf {q_stg} {q_dl}\n"
            )
            sh_path.write_text(sh_content, encoding="utf-8", newline="\n")
            sh_path.chmod(0o700)
            subprocess.Popen(["/bin/sh", str(sh_path)], start_new_session=True, env=engine.clean_subprocess_env())
            from PySide6.QtWidgets import QApplication
            QApplication.instance().quit()
        except Exception as e:
            shutil.rmtree(staging_dir, ignore_errors=True)
            self.status.setText(f"Downloaded to {dl_p} (Auto-extract skipped: {e})")
            self.btn_later.setText("Close")
            self.btn_update.setText("Open Folder")
            self.btn_update.setEnabled(True)
            try:
                self.btn_update.clicked.disconnect()
            except Exception:
                pass
            self.btn_update.clicked.connect(
                lambda: subprocess.Popen(["xdg-open", str(dl_p.parent)], env=engine.clean_subprocess_env())
            )

    def _apply_update_and_exit(self, downloaded_path: str):
        dl_p = Path(downloaded_path)
        staging_dir: Optional[Path] = None
        stale_list_path: Optional[Path] = None
        try:
            _verify_download_sha256(dl_p, self.info.get("sha256sums_url"), self.info.get("asset_name"))

            if dl_p.suffix.lower() == ".zip":
                # Smart Delta Update: bounded extract to staging folder and apply
                staging_dir = Path(tempfile.gettempdir()) / f"vitarg_staged_{int(time.time())}"
                staging_dir.mkdir(parents=True, exist_ok=True)
                _safe_extract_delta_zip(dl_p, staging_dir)

                target_dir = _install_root()
                target_exe = target_dir / "Vitarg.exe"
                bat_path = Path(tempfile.gettempdir()) / "vitarg_apply_delta.bat"

                stale_paths: list[Path] = []
                try:
                    stale_paths = _fetch_stale_internal_files(target_dir, self.info.get("manifest_url"))
                except Exception:
                    stale_paths = []

                stale_block = ""
                stale_env = ""
                if stale_paths:
                    stale_list_path = Path(tempfile.gettempdir()) / f"vitarg_stale_{os.getpid()}.txt"
                    stale_list_path.write_text("\r\n".join(str(p) for p in stale_paths) + "\r\n", encoding="utf-8")
                    stale_env = f'set "STALE={stale_list_path}"\r\n'
                    stale_block = (
                        ":: Prune stale _internal files from previous version\r\n"
                        'if exist "%STALE%" (\r\n'
                        '    for /f "usebackq delims=" %%F in ("%STALE%") do del /F /Q "%%F" >nul 2>&1\r\n'
                        '    del /F /Q "%STALE%" >nul 2>&1\r\n'
                        ")\r\n\r\n"
                    )

                pid = os.getpid()
                bat_content = (
                    "@echo off\r\n"
                    "chcp 65001 >nul\r\n"
                    "setlocal\r\n"
                    f'set "STAGING={staging_dir}"\r\n'
                    f'set "TARGET={target_dir}"\r\n'
                    f'set "EXE={target_exe}"\r\n'
                    f'set "ZIP={dl_p}"\r\n'
                    f'set "PID={pid}"\r\n'
                    f"{stale_env}"
                    "set /a TRIES=0\r\n"
                    "\r\n"
                    ":: Poll for Vitarg process exit (up to 30s)\r\n"
                    ":waitloop\r\n"
                    'tasklist /FI "PID eq %PID%" /NH 2>nul | findstr /R "[ ]%PID%[ ]" >nul\r\n'
                    "if not errorlevel 1 (\r\n"
                    "    set /a TRIES+=1\r\n"
                    "    if %TRIES% LSS 30 (\r\n"
                    "        timeout /t 1 /nobreak >nul\r\n"
                    "        goto waitloop\r\n"
                    "    )\r\n"
                    ")\r\n"
                    "\r\n"
                    ":: Robocopy new files into target directory with bounded retries\r\n"
                    'robocopy "%STAGING%" "%TARGET%" /E /R:5 /W:1 /NP /NFL /NDL /NJH /NJS >nul\r\n'
                    "\r\n"
                    f"{stale_block}"
                    ":: Clean up staging folder and temporary zip\r\n"
                    'rmdir /S /Q "%STAGING%" >nul 2>&1\r\n'
                    'del /F /Q "%ZIP%" >nul 2>&1\r\n'
                    "\r\n"
                    ":: Restart updated Vitarg and self-delete batch script\r\n"
                    'start "" "%EXE%"\r\n'
                    '(goto) 2>nul & del "%~f0"\r\n'
                )
                bat_path.write_text(bat_content, encoding="utf-8")
                subprocess.Popen(["cmd.exe", "/c", str(bat_path)], creationflags=subprocess.DETACHED_PROCESS)
            else:
                # Full Inno Setup installer
                subprocess.Popen(
                    [str(dl_p), "/CLOSEAPPLICATIONS", "/RESTARTAPPLICATIONS"],
                    creationflags=subprocess.DETACHED_PROCESS
                )
        except Exception as e:
            if staging_dir is not None:
                shutil.rmtree(staging_dir, ignore_errors=True)
            if stale_list_path is not None:
                stale_list_path.unlink(missing_ok=True)
            self.status.setText(f"Could not apply update: {e}")
            self.btn_update.setEnabled(True)
            self.btn_later.setText("Close")
            return

        # Clean quit current Vitarg app immediately
        from PySide6.QtWidgets import QApplication
        QApplication.instance().quit()

    def _on_failed(self, err: str):
        self.status.setText(f"Update failed: {err}")
        self.bar.hide()
        self.btn_update.setEnabled(True)
        self.btn_later.setText("Close")
