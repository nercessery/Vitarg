"""Watches for 'File Manager drag + trigger keys' or trigger key presses and tells the UI to show a wheel.

Once the wheel is shown, releasing the trigger key (e.g. Shift or Alt+Shift) or releasing the mouse button
does NOT close the wheel — it stays open until the user clicks outside the wheel, presses Esc, or selects a petal."""
import os, shutil, subprocess, sys, threading, time

from PySide6.QtCore import QObject, QTimer, Qt, Signal
from PySide6.QtGui import QCursor

from . import engine, keys
from .settings import normalize

EXPLORER_CLASSES = {"CabinetWClass", "ExploreWClass", "Progman", "WorkerW"}
LINUX_FILE_MANAGERS = {
    "nautilus", "org.gnome.nautilus", "nemo", "dolphin", "org.kde.dolphin",
    "thunar", "pcmanfm", "pcmanfm-qt", "caja", "konqueror", "krusader",
    "spacefm", "xfdesktop", "plasmashell", "desktop_window", "ding",
}
DRAG_THRESHOLD_PX = 8
IDLE_INTERVAL_MS = 33
BACKOFF_INTERVAL_MS = 120
DRAG_INTERVAL_MS = 16

_user32 = None
_xprop_bin = None
if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes
    _user32 = ctypes.windll.user32
    _user32.GetForegroundWindow.argtypes = []
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetClassNameW.restype = ctypes.c_int
    _user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    _user32.FindWindowW.restype = wintypes.HWND
elif sys.platform.startswith("linux"):
    _xprop_bin = shutil.which("xprop")


def _fg_info() -> tuple[int, str]:
    if _user32:
        hwnd = _user32.GetForegroundWindow()
        if not hwnd:
            return 0, ""
        buf = ctypes.create_unicode_buffer(256)
        _user32.GetClassNameW(hwnd, buf, 256)
        return int(hwnd), buf.value
    if sys.platform.startswith("linux") and _xprop_bin and os.environ.get("DISPLAY"):
        try:
            env = engine.clean_subprocess_env()
            r = subprocess.run(
                [_xprop_bin, "-root", "_NET_ACTIVE_WINDOW"],
                capture_output=True, text=True, timeout=0.10, env=env,
            )
            if r.returncode == 0 and "#" in r.stdout:
                win_id = r.stdout.split("#")[-1].strip().split()[0].rstrip(",")
                if win_id and win_id != "0x0":
                    r2 = subprocess.run(
                        [_xprop_bin, "-id", win_id, "WM_CLASS"],
                        capture_output=True, text=True, timeout=0.10, env=env,
                    )
                    if r2.returncode == 0:
                        return int(win_id, 16), r2.stdout.lower()
        except Exception:
            pass
    return 0, ""


def _is_linux_fm_or_desktop(cls_info: str) -> bool:
    if not cls_info:
        return True
    low = cls_info.lower()
    if "vitarg" in low:
        return False
    return any(fm in low for fm in LINUX_FILE_MANAGERS)


def _drag_image_present() -> bool:
    if not _user32:
        return False
    return bool(_user32.FindWindowW("SysDragImage", None))


def _query_shell_selection(shell, hwnd: int, cls: str, pythoncom, win32com) -> list[str]:
    doc = None
    if cls in ("Progman", "WorkerW"):
        try:
            v = win32com.client.VARIANT
            sw = shell.Windows().FindWindowSW(v(pythoncom.VT_VARIANT, 0), v(pythoncom.VT_VARIANT, ""), 8, 0, 1)
            doc = sw.Document
        except Exception:
            doc = None
    else:
        for w in shell.Windows():
            try:
                if int(w.HWND) == int(hwnd):
                    doc = w.Document
                    break
            except Exception:
                continue
    if doc is None:
        return []
    out = []
    for item in doc.SelectedItems():
        try:
            p = getattr(item, "Path", "")
            if p and os.path.isfile(p):
                out.append(p)
        except Exception:
            continue
    return out


def explorer_selection(hwnd: int, cls: str) -> list[str]:
    """Selected file paths of the Explorer window / desktop (best effort; [] if unavailable)."""
    if sys.platform != "win32":
        return []
    try:
        import pythoncom, win32com.client
    except ImportError:
        return []
    pythoncom.CoInitialize()
    try:
        shell = win32com.client.Dispatch("Shell.Application")
        return _query_shell_selection(shell, hwnd, cls, pythoncom, win32com)
    except Exception:
        return []
    finally:
        pythoncom.CoUninitialize()


class DragMonitor(QObject):
    trigger = Signal(str, list, int, int)      # kind, paths, x, y (Qt logical coordinates)
    released = Signal()                        # primary button released -> latch wheel in interactive mode
    cancelled = Signal()                       # Esc pressed -> dismiss wheel

    def __init__(self, settings, wheel=None):
        super().__init__()
        self._lock = threading.Lock()
        self._com_cv = threading.Condition()
        self._com_pending: tuple[int, str, int] | None = None
        self._com_stop = False
        self._com_thread: threading.Thread | None = None
        self.s = settings
        self.wheel = wheel
        self.token = 0
        self._trig_sig = None
        self._conv_set: set[str] = set()
        self._tools_set: set[str] = set()
        self._universe: set[str] = set()
        self.timer = QTimer(self)
        self.timer.setInterval(IDLE_INTERVAL_MS)   # 30 FPS in Explorer, 120ms CoarseTimer outside Explorer, 60 FPS during drags
        self.timer.timeout.connect(self._tick)
        self._reset()

    def _set_timer_mode(self, interval_ms: int, timer_type=Qt.PreciseTimer):
        if self.timer.timerType() != timer_type:
            self.timer.setTimerType(timer_type)
        if self.timer.interval() != interval_ms:
            self.timer.setInterval(interval_ms)

    def _trigger_cache(self):
        sig = (tuple(self.s.conv_trigger), tuple(self.s.tools_trigger))
        if sig != self._trig_sig:
            self._conv_set = set(normalize(sig[0]))
            self._tools_set = set(normalize(sig[1]))
            self._universe = keys.universe_for(sig[0], sig[1])
            self._trig_sig = sig
        return self._conv_set, self._tools_set, self._universe

    def start(self):
        if not self.s.enabled:
            self.stop()
            return
        if sys.platform == "win32" or (sys.platform.startswith("linux") and os.environ.get("DISPLAY")):
            self.timer.start()

    def stop(self):
        self.timer.stop()
        with self._com_cv:
            self._com_pending = None
            self._com_stop = True
            self._com_cv.notify_all()

    def sync_enabled(self):
        if self.s.enabled:
            self.start()
        else:
            self.stop()
            self._reset()

    def _reset(self):
        with self._lock:
            self.armed = False
            self.shown = None                        # kind currently shown during this drag cycle
            self.pending_kind = None                 # remembers trigger tapped during drag even after key release
            self.origin = (0, 0)
            self._last_pos = (0, 0)
            self._btn_was_down = False
            self.sel: list[str] = []
            self.suppressed = False
            self.token += 1                          # monotonically increasing; never reset to 0

    def _enqueue_query(self, hwnd: int, cls: str, token: int):
        if sys.platform != "win32":
            return
        with self._com_cv:
            self._com_pending = (hwnd, cls, token)
            if self._com_thread is None or not self._com_thread.is_alive():
                self._com_stop = False
                self._com_thread = threading.Thread(target=self._com_worker, daemon=True)
                self._com_thread.start()
            self._com_cv.notify()

    def _com_worker(self):
        if sys.platform != "win32":
            return
        try:
            import pythoncom, win32com.client
        except ImportError:
            return
        pythoncom.CoInitialize()
        shell = None
        try:
            while True:
                with self._com_cv:
                    while self._com_pending is None and not self._com_stop:
                        self._com_cv.wait()
                    if self._com_stop:
                        break
                    hwnd, cls, token = self._com_pending
                    self._com_pending = None

                for delay in (0.0, 0.04, 0.08):
                    if delay > 0:
                        with self._com_cv:
                            if self._com_pending is not None or self._com_stop:
                                break
                            self._com_cv.wait(timeout=delay)
                            if self._com_pending is not None or self._com_stop:
                                break
                        if not keys.primary_button_down():
                            break
                    with self._lock:
                        if token != self.token:
                            break
                    try:
                        if shell is None:
                            shell = win32com.client.Dispatch("Shell.Application")
                        paths = _query_shell_selection(shell, hwnd, cls, pythoncom, win32com)
                    except Exception:
                        shell = None
                        try:
                            shell = win32com.client.Dispatch("Shell.Application")
                            paths = _query_shell_selection(shell, hwnd, cls, pythoncom, win32com)
                        except Exception:
                            shell = None
                            paths = []
                    if paths:
                        emit_args = None
                        with self._lock:
                            if token == self.token:
                                self.sel = list(paths)
                                if self.shown:
                                    lx, ly = self._last_pos
                                    emit_args = (self.shown, list(paths), lx, ly)
                        if emit_args is not None:
                            self.trigger.emit(*emit_args)
                        break
        finally:
            shell = None
            pythoncom.CoUninitialize()

    def _tick(self):
        s = self.s
        if not s.enabled:
            self.stop()
            self._reset()
            return

        down = keys.primary_button_down()

        # If Esc is pressed while the wheel is shown, dismiss immediately
        if keys.key_down(0x1B):
            if self.shown is not None or (self.wheel is not None and self.wheel.isVisible()):
                with self._lock:
                    self.suppressed = down       # only suppress re-opening during the current held drag
                    self.shown = None
                self.cancelled.emit()
            return

        # If the wheel is already latched & visible (and we are not in the middle of the initial drag that opened it),
        # let the wheel handle its own clicks (center toggle, petal click, outside click dismissal).
        if self.wheel is not None and self.wheel.isVisible() and self.shown is None:
            if not down and (self._btn_was_down or self.suppressed):
                self._reset()
            return

        if not down:
            if sys.platform == "win32":
                _, fg_cls = _fg_info()
                if fg_cls in EXPLORER_CLASSES:
                    self._set_timer_mode(IDLE_INTERVAL_MS, Qt.PreciseTimer)
                else:
                    self._set_timer_mode(BACKOFF_INTERVAL_MS, Qt.CoarseTimer)
            else:
                self._set_timer_mode(IDLE_INTERVAL_MS, Qt.PreciseTimer)
            if self.armed or self.shown or self.suppressed or self._btn_was_down:
                if self.shown:
                    # Mouse button released: latch the wheel open rather than closing it!
                    self.released.emit()
                self._reset()
            return

        if self.suppressed:
            return

        if not self._btn_was_down and not self.armed and self.shown is None:   # rising edge of mouse press
            self._btn_was_down = True
            hwnd, cls = _fg_info()
            if sys.platform == "win32":
                self.armed = cls in EXPLORER_CLASSES
            else:
                self.armed = _is_linux_fm_or_desktop(cls)
            pos = keys.cursor_pos()
            self.origin = pos
            with self._lock:
                self._last_pos = pos
                self.sel = []
                self.token += 1
                curr_token = self.token
            if self.armed:
                self._set_timer_mode(DRAG_INTERVAL_MS, Qt.PreciseTimer)
                if sys.platform == "win32":
                    self._enqueue_query(hwnd, cls, curr_token)
            return

        if not self.armed and self.shown is None:
            return

        self._set_timer_mode(DRAG_INTERVAL_MS, Qt.PreciseTimer)

        conv_set, tools_set, uni = self._trigger_cache()
        pressed = keys.pressed_set(uni)
        kind = "conv" if (conv_set and pressed == conv_set) else "tools" if (tools_set and pressed == tools_set) else None

        if kind is not None:
            self.pending_kind = kind

        effective_kind = kind or self.pending_kind

        # IMPORTANT: Once the wheel is open (or if Shift was tapped), releasing Shift does NOT close the wheel!
        if effective_kind is None:
            return

        if effective_kind == self.shown:
            return

        x, y = keys.cursor_pos()
        with self._lock:
            self._last_pos = (x, y)
            current_sel = list(self.sel)
        moved = max(abs(x - self.origin[0]), abs(y - self.origin[1]))
        is_drag = (_drag_image_present() or self.armed) and (
            (bool(current_sel) and moved >= DRAG_THRESHOLD_PX)
            or (moved >= 24)
        )
        if self.shown is None and not is_drag:
            return
        with self._lock:
            self.shown = effective_kind
        gx, gy = x, y
        if gx == 0 and gy == 0:
            p = QCursor.pos()
            gx, gy = p.x(), p.y()
        self.trigger.emit(effective_kind, current_sel, gx, gy)
