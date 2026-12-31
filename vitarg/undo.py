"""Undo / Rollback manager for Vitarg: tracks recent file operations and safely reverts them."""
from __future__ import annotations
from collections import deque
import os, shutil, subprocess, sys, tempfile, threading, time, uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


_shell32 = None
if sys.platform == "win32":
    try:
        import ctypes
        from ctypes import wintypes
        _shell32 = ctypes.windll.shell32
        _shell32.SHChangeNotify.argtypes = [wintypes.LONG, wintypes.UINT, wintypes.LPCVOID, wintypes.LPCVOID]
        _shell32.SHChangeNotify.restype = None
    except Exception:
        _shell32 = None


def notify_explorer(paths):
    if sys.platform != "win32":
        return
    try:
        import ctypes
        shell32 = _shell32 or ctypes.windll.shell32
        for d in {str(Path(p).parent) for p in paths if p}:
            shell32.SHChangeNotify(0x00001000, 0x0005, ctypes.c_wchar_p(d), None)
    except Exception:
        pass


def reveal_in_explorer(path: Path | str) -> None:
    """Reveal a file or directory in the OS file manager (Windows Explorer / macOS Finder)."""
    target = Path(path)
    try:
        if sys.platform == "win32":
            subprocess.Popen(["explorer", "/select,", os.path.normpath(str(target))])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(target)])
        else:
            from . import engine
            parent = target if target.is_dir() else target.parent
            subprocess.Popen(["xdg-open", str(parent)], env=engine.clean_subprocess_env())
    except Exception:
        pass


@dataclass
class UndoAction:
    description: str
    created_files: list[str] = field(default_factory=list)
    backups: list[tuple[str, str]] = field(default_factory=list)  # (backup_temp_file, original_target_file)
    timestamp: float = field(default_factory=time.time)
    backup_bytes: int = 0


class UndoManager:
    """Singleton undo manager keeping track of operations (thread-safe)."""
    _instance: Optional[UndoManager] = None
    _instance_lock = threading.Lock()
    _PRUNE_COOLDOWN_SECS = 6 * 3600
    _MIN_DISK_HEADROOM_BYTES = 100 * 1024 * 1024  # 100 MiB

    def __init__(self, max_history: int = 15, max_total_bytes: int = 1024 * 1024 * 1024):
        self._lock = threading.RLock()
        self.history: deque[UndoAction] = deque()
        self.max_history = max_history
        self.max_total_bytes = max_total_bytes
        self._backup_dir = Path(tempfile.gettempdir()) / "vitarg-backups"
        self._last_prune_ts: float = time.monotonic()
        self._job_scopes: dict[str, list[tuple[str, str]]] = {}
        self._job_scope_bytes: dict[str, int] = {}
        self._job_scope_targets: dict[str, set[str]] = {}
        try:
            self._backup_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

    @staticmethod
    def _path_size(p: Path) -> int:
        try:
            if not p.exists():
                return 0
            if p.is_file() or p.is_symlink():
                return p.stat().st_size
            total = 0
            stack = [p]
            while stack:
                cur = stack.pop()
                try:
                    with os.scandir(cur) as it:
                        for entry in it:
                            try:
                                if entry.is_dir(follow_symlinks=False):
                                    stack.append(Path(entry.path))
                                elif entry.is_file(follow_symlinks=False):
                                    total += entry.stat(follow_symlinks=False).st_size
                            except OSError:
                                pass
                except OSError:
                    pass
            return total
        except OSError:
            return 0

    def prune_stale_backups(self, max_age_days: int = 7) -> int:
        """Remove any backup file or folder older than max_age_days (default 7 days)."""
        self._last_prune_ts = time.monotonic()
        if not self._backup_dir.exists():
            return 0
        cutoff = time.time() - (max_age_days * 86400)
        removed = 0
        try:
            with os.scandir(self._backup_dir) as it:
                for entry in it:
                    try:
                        st = entry.stat(follow_symlinks=False)
                        if st.st_mtime < cutoff:
                            if entry.is_dir(follow_symlinks=False):
                                shutil.rmtree(entry.path, ignore_errors=True)
                            else:
                                Path(entry.path).unlink(missing_ok=True)
                            removed += 1
                    except Exception:
                        pass
        except Exception:
            pass
        return removed

    @classmethod
    def get(cls) -> UndoManager:
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = UndoManager()
            return cls._instance

    def _backup_target(self, tp: Path, current_scope_bytes: int = 0) -> Optional[tuple[str, str, int]]:
        if not tp.exists():
            return None
        needed = self._path_size(tp)
        max_bytes = max(0, int(self.max_total_bytes))
        if needed > max_bytes or (current_scope_bytes + needed) > max_bytes:
            return None
        try:
            self._backup_dir.mkdir(parents=True, exist_ok=True)
            usage = shutil.disk_usage(self._backup_dir)
            if usage.free < needed + self._MIN_DISK_HEADROOM_BYTES:
                return None
        except OSError:
            pass

        bname = f"backup_{time.time_ns()}_{uuid.uuid4().hex[:8]}_{tp.name}"
        bpath = self._backup_dir / bname
        try:
            if tp.is_dir():
                shutil.copytree(tp, bpath)
            else:
                shutil.copy2(tp, bpath)
            return (str(bpath), str(tp), needed)
        except Exception:
            try:
                if bpath.is_dir():
                    shutil.rmtree(bpath, ignore_errors=True)
                else:
                    bpath.unlink(missing_ok=True)
            except Exception:
                pass
            return None

    def begin_job_scope(self, job_id: str) -> None:
        if not job_id:
            return
        with self._lock:
            self._job_scopes[job_id] = []
            self._job_scope_bytes[job_id] = 0
            self._job_scope_targets[job_id] = set()

    def record_job_overwrite(self, job_id: str, target_path: Path | str) -> bool:
        if not job_id:
            return False
        tp = Path(target_path)
        norm_tgt = os.path.normcase(os.path.abspath(str(tp)))
        with self._lock:
            if job_id not in self._job_scopes:
                return False
            seen = self._job_scope_targets.get(job_id)
            if seen is not None and norm_tgt in seen:
                return True
            scope_bytes = self._job_scope_bytes.get(job_id, 0)

        res = self._backup_target(tp, current_scope_bytes=scope_bytes)
        orphan: Optional[str] = None
        with self._lock:
            if job_id not in self._job_scopes:
                if res is not None:
                    orphan = res[0]
            else:
                seen = self._job_scope_targets.setdefault(job_id, set())
                if norm_tgt in seen:
                    if res is not None:
                        orphan = res[0]
                else:
                    seen.add(norm_tgt)
                    if res is not None:
                        bpath, orig, sz = res
                        self._job_scopes[job_id].append((bpath, orig))
                        self._job_scope_bytes[job_id] = self._job_scope_bytes.get(job_id, 0) + sz
        if orphan:
            self._cleanup_backup_pairs([(orphan, "")])
        return True

    def end_job_scope(self, job_id: str) -> list[tuple[str, str]]:
        if not job_id:
            return []
        with self._lock:
            self._job_scope_bytes.pop(job_id, None)
            self._job_scope_targets.pop(job_id, None)
            return self._job_scopes.pop(job_id, [])

    def discard_job_scope(self, job_id: str) -> None:
        if not job_id:
            return
        with self._lock:
            self._job_scope_bytes.pop(job_id, None)
            self._job_scope_targets.pop(job_id, None)
            backups = self._job_scopes.pop(job_id, [])
        if backups:
            self._cleanup_backup_pairs(backups)

    def record(self, description: str, created_files: list[str],
               overwritten_targets: Optional[list[Path | str]] = None,
               pre_backups: Optional[list[tuple[str, str]]] = None) -> UndoAction:
        backups: list[tuple[str, str]] = []
        backup_bytes = 0

        if pre_backups:
            for bpath, orig in pre_backups:
                backups.append((bpath, orig))
                backup_bytes += self._path_size(Path(bpath))

        if overwritten_targets:
            for tgt in overwritten_targets:
                res = self._backup_target(Path(tgt), current_scope_bytes=backup_bytes)
                if res is not None:
                    bpath, orig, sz = res
                    backups.append((bpath, orig))
                    backup_bytes += sz

        action = UndoAction(
            description=description,
            created_files=[str(Path(f).resolve()) for f in created_files if f],
            backups=backups,
            backup_bytes=backup_bytes,
        )

        evicted: list[UndoAction] = []
        with self._lock:
            max_hist = max(0, int(self.max_history))
            max_bytes = max(0, int(self.max_total_bytes))
            self.history.append(action)

            while len(self.history) > max_hist:
                evicted.append(self.history.popleft())

            total_bytes = sum(a.backup_bytes for a in self.history)
            while total_bytes > max_bytes and len(self.history) > 1:
                oldest = self.history.popleft()
                total_bytes -= oldest.backup_bytes
                evicted.append(oldest)

        for old_action in evicted:
            self._cleanup_action_backups(old_action)

        now = time.monotonic()
        if (now - self._last_prune_ts) >= self._PRUNE_COOLDOWN_SECS:
            self.prune_stale_backups()

        return action

    @staticmethod
    def _cleanup_backup_pairs(backups: list[tuple[str, str]]) -> None:
        for bpath, _ in backups:
            try:
                bp = Path(bpath)
                if bp.is_dir():
                    shutil.rmtree(bp, ignore_errors=True)
                else:
                    bp.unlink(missing_ok=True)
            except Exception:
                pass

    def _cleanup_action_backups(self, action: UndoAction):
        self._cleanup_backup_pairs(action.backups)

    def can_undo(self) -> bool:
        with self._lock:
            return len(self.history) > 0

    def last_description(self) -> str:
        with self._lock:
            if not self.history:
                return ""
            return self.history[-1].description

    def undo(self) -> tuple[bool, str, list[str]]:
        """Undo the last recorded action. Returns (success, message, affected_paths)."""
        with self._lock:
            if not self.history:
                return False, "No actions to undo", []
            action = self.history.pop()
        affected = []
        errors = []

        # 1. Delete created output files
        for fpath in action.created_files:
            p = Path(fpath)
            if p.exists():
                try:
                    if p.is_dir():
                        shutil.rmtree(p)
                    else:
                        p.unlink()
                    affected.append(fpath)
                except Exception as e:
                    errors.append(f"Failed to delete {p.name}: {e}")

        # 2. Restore overwritten files or directories
        for bpath, orig in action.backups:
            bp, op = Path(bpath), Path(orig)
            if bp.exists():
                try:
                    op.parent.mkdir(parents=True, exist_ok=True)
                    if bp.is_dir():
                        if op.exists():
                            shutil.rmtree(op) if op.is_dir() else op.unlink()
                        shutil.copytree(bp, op)
                        shutil.rmtree(bp, ignore_errors=True)
                    else:
                        if op.is_dir():
                            shutil.rmtree(op)
                        shutil.copy2(bp, op)
                        bp.unlink(missing_ok=True)
                    affected.append(orig)
                except Exception as e:
                    errors.append(f"Failed to restore {op.name}: {e}")

        # 3. Notify Windows Explorer of folder changes
        notify_explorer(affected + [f for f in action.created_files])

        if errors:
            msg = f"Partial undo for '{action.description}': {'; '.join(errors)}"
            return False, msg, affected
        return True, f"Successfully undone: {action.description}", affected


undo_manager = UndoManager.get()
