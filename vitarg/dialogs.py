"""Tool option dialogs: generic form dialog and the crop editor (matches the reference screenshot)."""
from collections import OrderedDict
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import shiboken6
from PySide6.QtCore import Qt, QObject, QPointF, QRectF, QRunnable, QThreadPool, QTimer, Signal, QSize
from PySide6.QtGui import QPixmap, QImage, QPainter, QColor, QPen, QBrush, QCursor, QIntValidator
from PySide6.QtWidgets import (QWidget, QLabel, QPushButton, QHBoxLayout, QVBoxLayout, QComboBox, QSpinBox,
                               QDoubleSpinBox, QLineEdit, QColorDialog, QButtonGroup, QGridLayout, QSlider,
                               QListWidget, QListWidgetItem, QAbstractItemView, QFileDialog, QMessageBox)

from . import cropmath as cm, engine
from . import theme
from .theme import Panel, ORANGE
from .tools import CHOICE, FLOAT, INT, COLOR


from .tools import PREVIEW_TOOLS, make_preview

_CHECKER_CACHE: OrderedDict[tuple[int, int, int], object] = OrderedDict()


class _TaskSignals(QObject):
    done = Signal(int, object, object)  # (task_id, result, error)


class _BgTask(QRunnable):
    def __init__(self, task_id: int, fn):
        super().__init__()
        self.task_id = task_id
        self.fn = fn
        self.signals = _TaskSignals()
        self.setAutoDelete(True)

    def run(self):
        try:
            res = self.fn()
            err = None
        except Exception as e:
            res = None
            err = e
        try:
            if shiboken6.isValid(self.signals):
                self.signals.done.emit(self.task_id, res, err)
        except RuntimeError:
            pass


def _purge_audio_preview() -> None:
    if sys.platform == "win32":
        try:
            import winsound
            winsound.PlaySound(None, winsound.SND_PURGE)
        except Exception:
            pass


def play_audio_preview(src, af: str, lock: threading.Lock, check_audio: bool = True, timeout: int = 10) -> None:
    if not lock.acquire(blocking=False):
        return

    def _bg():
        fd, tmp_wav = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        try:
            if check_audio:
                try:
                    if not engine.probe(src).get("audio"):
                        return
                except Exception:
                    pass
            cmd = [engine.need_tool("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y", "-ss", "0", "-t", "2", "-i", str(src)]
            if af:
                cmd += ["-filter:a", af]
            cmd += ["-c:a", "pcm_s16le", tmp_wav]
            subprocess.run(cmd, capture_output=True, creationflags=engine.NOWIN, timeout=timeout)
            if os.path.exists(tmp_wav) and os.path.getsize(tmp_wav) > 0:
                if sys.platform == "win32":
                    import winsound
                    winsound.PlaySound(tmp_wav, winsound.SND_FILENAME | winsound.SND_NODEFAULT)
                else:
                    for player in ("paplay", "aplay", "pw-play", "ffplay"):
                        p = shutil.which(player)
                        if p:
                            pcmd = [p, "-nodisp", "-autoexit", tmp_wav] if player == "ffplay" else [p, tmp_wav]
                            subprocess.run(pcmd, capture_output=True, env=engine.clean_subprocess_env(), timeout=timeout)
                            break
        except subprocess.TimeoutExpired:
            pass
        finally:
            try:
                os.unlink(tmp_wav)
            except OSError:
                pass
            lock.release()

    threading.Thread(target=_bg, daemon=True).start()


def _build_rename_box(
    default_name: str,
    on_enter,
    title: str,
    hint_text: str | None = None,
    select_all: bool = False,
) -> tuple[QWidget, QLineEdit]:
    ren_box = QWidget()
    r_lay = QVBoxLayout(ren_box)
    r_lay.setContentsMargins(0, 6, 0, 4)
    r_lay.setSpacing(4)

    r_title = QLabel(title)
    r_title.setObjectName("rename_title")
    r_lay.addWidget(r_title)

    edit = QLineEdit(default_name)
    if select_all:
        edit.selectAll()
    edit.returnPressed.connect(on_enter)
    r_lay.addWidget(edit)

    t_row = QHBoxLayout()
    t_row.setSpacing(6)
    for label, pattern in (
        ("Original", default_name),
        ("+ Date", f"{default_name}_{{date}}"),
        ("+ 01", f"{default_name}_{{num}}"),
        ("-vitarg", f"{default_name}-vitarg"),
    ):
        b = QPushButton(label)
        b.setObjectName("template_btn")
        b.setFixedHeight(23)
        b.clicked.connect(lambda _=False, p=pattern, ed=edit: ed.setText(p))
        t_row.addWidget(b)
    t_row.addStretch(1)
    r_lay.addLayout(t_row)

    if hint_text:
        hint = QLabel(hint_text)
        hint.setObjectName("hint")
        r_lay.addWidget(hint)

    return ren_box, edit


def pil_image_to_qimage(im) -> QImage:
    im = im.convert("RGBA")
    q = QImage(im.tobytes("raw", "RGBA"), im.width, im.height, im.width * 4, QImage.Format_RGBA8888)
    return q.copy()


def checkerboard(size, cell=12):
    from PIL import Image
    w, h = max(1, int(size[0])), max(1, int(size[1]))
    c = max(1, int(cell))
    key = (w, h, c)
    cached = _CHECKER_CACHE.get(key)
    if cached is not None:
        _CHECKER_CACHE.move_to_end(key)
        return cached.copy()
    gw = (w + c - 1) // c
    gh = (h + c - 1) // c
    # Build tiny 1px-per-cell grid and nearest-neighbor upscale (50x faster than Python paste loop)
    light = bytes((255, 255, 255, 255))
    dark = bytes((205, 205, 205, 255))
    row_even = (light + dark) * ((gw + 1) // 2)
    row_odd = (dark + light) * ((gw + 1) // 2)
    row_even = row_even[:gw * 4]
    row_odd = row_odd[:gw * 4]
    grid_bytes = b"".join(row_odd if y % 2 else row_even for y in range(gh))
    grid = Image.frombytes("RGBA", (gw, gh), grid_bytes)
    res = grid.resize((gw * c, gh * c), Image.NEAREST).crop((0, 0, w, h))
    _CHECKER_CACHE[key] = res
    if len(_CHECKER_CACHE) > 8:
        _CHECKER_CACHE.popitem(last=False)
    return res.copy()


class FormDialog(Panel):
    def __init__(self, tool, settings, parent=None, preview_paths=None):
        self.paths = list(preview_paths or [])
        has_prev = bool(self.paths) and tool.id in PREVIEW_TOOLS
        super().__init__(tool.label.title(), 540 if has_prev else 380, parent)
        self.tool = tool
        self.widgets = {}
        self._sliders = {}
        self.has_prev = has_prev
        self.preview_label = None
        self.info = None
        self.duration = 0.0
        self._closed = False
        self._preview_gen = 0
        self._next_tid = 0
        self._bg_callbacks = {}
        self._limit_info = None
        if has_prev:
            self.preview_label = QLabel("Loading preview…")
            self.preview_label.setAlignment(Qt.AlignCenter)
            self.preview_label.setFixedHeight(350)
            self.preview_label.setWordWrap(True)
            self.info = QLabel("")
            self.info.setObjectName("hint")
            self.info.setAlignment(Qt.AlignCenter)
            self.info.setWordWrap(True)
            self.body.addWidget(self.preview_label)
            self.body.addWidget(self.info)
            self._timer = QTimer(self)
            self._timer.setSingleShot(True)
            self._timer.timeout.connect(self._render)
        grid = QGridLayout()
        grid.setVerticalSpacing(10)
        for r, f in enumerate(tool.form):
            grid.addWidget(QLabel(f["label"]), r, 0)
            k, d = f["kind"], f["default"]
            if tool.id == "compress" and f["key"] == "preset":
                d = settings.compress_preset
            if k == CHOICE:
                w = QComboBox(); w.addItems(f["choices"]); w.setCurrentText(str(d))
                w.currentTextChanged.connect(self._refresh)
            elif k == FLOAT:
                lo, hi = f["min"], f["max"]
                w = QDoubleSpinBox(); w.setRange(lo, hi); w.setDecimals(2); w.setSingleStep(0.1 if hi <= 10 else 0.5); w.setValue(d)
                w.valueChanged.connect(self._refresh)
                if has_prev:                                      # slider linked to the spin box (range read lazily)
                    sl = QSlider(Qt.Horizontal); sl.setRange(0, 1000)
                    rng = lambda w=w: (w.minimum(), w.maximum())
                    sl.setValue(int((w.value() - lo) / max(1e-9, hi - lo) * 1000))
                    sl.valueChanged.connect(lambda v, w=w, rng=rng: w.setValue(rng()[0] + (rng()[1] - rng()[0]) * v / 1000.0))
                    w.valueChanged.connect(lambda v, sl=sl, rng=rng: (sl.blockSignals(True),
                                           sl.setValue(int((v - rng()[0]) / max(1e-9, rng()[1] - rng()[0]) * 1000)), sl.blockSignals(False)))
                    grid.addWidget(sl, r, 1)
                    grid.addWidget(w, r, 2)
                    self.widgets[f["key"]] = w
                    self._sliders[f["key"]] = sl
                    continue
            elif k == INT:
                w = QSpinBox(); w.setRange(f["min"], f["max"]); w.setValue(d); w.valueChanged.connect(self._refresh)
            else:
                w = QPushButton(d); w.setProperty("hex", d)
                w.clicked.connect(lambda _=False, b=w: self._pick(b))
                self._paint(w, d)
            self.widgets[f["key"]] = w
            grid.addWidget(w, r, 1, 1, 2)
        grid.setColumnStretch(1, 1)
        self.body.addLayout(grid)
        if tool.id == "resize" and "mode" in self.widgets:
            def _on_mode_change(m):
                is_scale = (m == "Scale %")
                if "scale" in self.widgets:
                    self.widgets["scale"].setEnabled(is_scale)
                if "width" in self.widgets:
                    self.widgets["width"].setEnabled(not is_scale)
                if "height" in self.widgets:
                    self.widgets["height"].setEnabled(not is_scale)
            self.widgets["mode"].currentTextChanged.connect(_on_mode_change)
            _on_mode_change(self.widgets["mode"].currentText())

        if tool.id == "target_compress" and "preset" in self.widgets:
            src = Path(preview_paths[0]) if preview_paths else None
            orig_mb = 0.0
            if src and src.is_file():
                try:
                    orig_mb = src.stat().st_size / (1024 * 1024)
                except OSError:
                    orig_mb = 0.0

            self._apply_target_compress_bounds(orig_mb, 0.0)

            if orig_mb > 0:
                self._limit_info = QLabel(
                    f"ℹ️ Original: <b>{orig_mb:.1f} MB</b> &nbsp;·&nbsp; Minimum achievable: <b>1 MB</b>"
                )
                self._limit_info.setStyleSheet(
                    "background: rgba(124, 58, 237, 0.15); border: 1px solid rgba(124, 58, 237, 0.35); "
                    "border-radius: 6px; padding: 4px 8px; color: #E0E7FF; font-size: 11px; margin-top: 4px;"
                )
                self._limit_info.setAlignment(Qt.AlignCenter)
                self.body.addWidget(self._limit_info)

            def _on_target_change(p):
                is_custom = (p == "Custom MB")
                if "custom_mb" in self.widgets:
                    self.widgets["custom_mb"].setEnabled(is_custom)
                    if not is_custom and p.split()[0].isdigit():
                        self.widgets["custom_mb"].setValue(int(p.split()[0]))
            self.widgets["preset"].currentTextChanged.connect(_on_target_change)
            _on_target_change(self.widgets["preset"].currentText())

            if src and src.is_file():
                self._run_bg(
                    lambda s=src: float(engine.probe(s).get("duration", 0.0)),
                    lambda dur, _e, om=orig_mb: self._on_target_probe(om, dur),
                )

        if has_prev and tool.id in ("trim", "speed", "snapshot"):
            p0 = self.paths[0]
            self._run_bg(
                lambda s=p0: float(engine.probe(s)["duration"]),
                lambda dur, _e: self._on_duration_probed(dur),
            )

        if has_prev and tool.id in ("volume", "eq"):
            self.play_btn = QPushButton("🔊 Listen Preview Sample (2s)")
            self.play_btn.setStyleSheet(
                "background: rgba(124, 58, 237, 0.25); border: 1px solid rgba(124, 58, 237, 0.5); "
                "color: #E0E7FF; font-weight: bold; padding: 6px 12px; border-radius: 6px; margin: 4px 0;"
            )
            self.play_btn.clicked.connect(self._play_audio_sample)
            self.body.addWidget(self.play_btn)

        # Output Name section
        self.rename_edit = None
        if self.paths:
            p0 = Path(self.paths[0])
            def_name = p0.stem if len(self.paths) == 1 else "{name}"
            ren_box, self.rename_edit = _build_rename_box(
                def_name,
                self.accept,
                "🏷️ Output File Name (Optional):",
            )
            self.body.addWidget(ren_box)

        row = QHBoxLayout()
        cancel = QPushButton("Cancel"); cancel.clicked.connect(self.reject)
        ok = QPushButton("Apply"); ok.setObjectName("primary"); ok.clicked.connect(self.accept)
        row.addWidget(cancel); row.addStretch(1); row.addWidget(ok)
        self.body.addLayout(row)
        if has_prev:
            self._render()

    def _run_bg(self, fn, callback):
        self._next_tid += 1
        tid = self._next_tid
        task = _BgTask(tid, fn)
        self._bg_callbacks[tid] = (task.signals, callback)
        task.signals.done.connect(self._on_bg_done, Qt.QueuedConnection)
        QThreadPool.globalInstance().start(task)

    def _on_bg_done(self, tid: int, res, err):
        entry = self._bg_callbacks.pop(tid, None)
        if self._closed or not shiboken6.isValid(self) or entry is None:
            return
        entry[1](res, err)

    def _on_duration_probed(self, dur):
        if not dur or dur <= 0:
            return
        self.duration = float(dur)
        for key in ("start", "end", "time"):
            w = self.widgets.get(key)
            if w is None:
                continue
            old_max = w.maximum()
            w.setMaximum(self.duration)
            if key == "end" and abs(w.value() - old_max) < 1e-3:
                w.setValue(self.duration)
            sl = self._sliders.get(key)
            if sl is not None:
                lo, hi = w.minimum(), w.maximum()
                sl.blockSignals(True)
                sl.setValue(int((w.value() - lo) / max(1e-9, hi - lo) * 1000))
                sl.blockSignals(False)

    def _apply_target_compress_bounds(self, orig_mb: float, dur: float):
        import math
        min_mb = 1
        if dur > 0:
            min_bits = 52000 * dur
            min_mb = max(1, math.ceil(min_bits / (8 * 1024 * 1024 * 0.95)))

        combo = self.widgets["preset"]
        cur_preset = combo.currentText()
        std_options = [("8 MB", 8), ("10 MB", 10), ("25 MB", 25), ("50 MB", 50)]
        valid_items = []
        for label, mb_val in std_options:
            if mb_val >= min_mb and (orig_mb <= 0 or mb_val < orig_mb):
                valid_items.append(label)
        valid_items.append("Custom MB")
        combo.blockSignals(True)
        combo.clear()
        combo.addItems(valid_items)
        combo.blockSignals(False)

        if "custom_mb" in self.widgets:
            sb = self.widgets["custom_mb"]
            max_mb = max(min_mb + 10, int(orig_mb) if orig_mb > 0 else 2000)
            sb.setRange(min_mb, max_mb)
            def_preset = cur_preset if cur_preset in valid_items else (self.tool.form[0]["default"] if self.tool.form else "25 MB")
            if def_preset in valid_items:
                chosen_preset = def_preset
            elif valid_items and valid_items[0] != "Custom MB":
                chosen_preset = valid_items[0]
            else:
                chosen_preset = "Custom MB"
            combo.setCurrentText(chosen_preset)
            if chosen_preset != "Custom MB" and chosen_preset.split()[0].isdigit():
                sb.setValue(int(chosen_preset.split()[0]))
            else:
                sb.setValue(max(min_mb, sb.value()))
        return min_mb

    def _on_target_probe(self, orig_mb: float, dur):
        if not dur or dur <= 0:
            return
        self.duration = float(dur)
        min_mb = self._apply_target_compress_bounds(orig_mb, self.duration)
        if self._limit_info is not None and shiboken6.isValid(self._limit_info):
            self._limit_info.setText(
                f"ℹ️ Original: <b>{orig_mb:.1f} MB</b> &nbsp;·&nbsp; Minimum achievable: <b>{min_mb} MB</b>"
            )

    def reject(self):
        self._closed = True
        _purge_audio_preview()
        super().reject()

    def accept(self):
        self._closed = True
        _purge_audio_preview()
        super().accept()

    def hideEvent(self, e):
        _purge_audio_preview()
        super().hideEvent(e)

    def closeEvent(self, e):
        self._closed = True
        _purge_audio_preview()
        super().closeEvent(e)

    def _refresh(self, *_):
        if self.has_prev:
            self._timer.start(180)            # debounce: slow previews (video frames, compression) run once you pause

    def _render(self):
        if self._closed or not self.has_prev:
            return
        self._preview_gen += 1
        gen = self._preview_gen
        tool_id = self.tool.id
        paths = list(self.paths)
        vals = self.values()
        self._run_bg(
            lambda: make_preview(tool_id, paths, vals),
            lambda res, err, g=gen: self._on_preview_ready(g, res, err),
        )

    def _on_preview_ready(self, gen: int, res, err):
        if self._closed or gen != self._preview_gen or not shiboken6.isValid(self):
            return
        if err is not None:
            self.preview_label.setPixmap(QPixmap())
            self.preview_label.setText(f"Preview unavailable: {err}")
            self.info.setText("")
            return
        im, text = res
        self.info.setText(text)
        if im is None:
            self.preview_label.setPixmap(QPixmap())
            self.preview_label.setText("No preview for this file type")
            return
        from PIL import Image
        im.thumbnail((500, 340), Image.BILINEAR)
        im = im.convert("RGBA")
        base = checkerboard(im.size)
        base.alpha_composite(im)
        self.preview_label.setPixmap(QPixmap.fromImage(pil_image_to_qimage(base)))

    def _paint(self, b, hexv):
        c = QColor(hexv)
        b.setStyleSheet(f"background:{hexv};color:{'#000' if c.lightness() > 128 else '#fff'};")

    def _pick(self, b):
        c = QColorDialog.getColor(QColor(b.property("hex")), self, "Choose color")
        if c.isValid():
            b.setProperty("hex", c.name().upper()); b.setText(c.name().upper()); self._paint(b, c.name())
            self._refresh()

    def values(self):
        out = {}
        for k, w in self.widgets.items():
            out[k] = (w.currentText() if isinstance(w, QComboBox) else w.value() if hasattr(w, "value") else w.property("hex"))
        if getattr(self, "rename_edit", None) and self.rename_edit.text().strip():
            out["custom_name"] = self.rename_edit.text().strip()
        return out

    def _play_audio_sample(self):
        if not self.paths:
            return
        if not hasattr(self, "_preview_lock"):
            self._preview_lock = threading.Lock()
        from .tools import build_audio_filter
        vals = self.values()
        tool_id = self.tool.id
        vol = int(vals.get("volume", 100 if tool_id == "eq" else 150))
        pr = vals.get("preset", "Flat" if tool_id == "volume" else "Bass Boost")
        af = build_audio_filter(vol, pr)
        play_audio_preview(self.paths[0], af, self._preview_lock, check_audio=True, timeout=10)


# ---------------------------------------------------------------------------- crop
def pil_to_qimage_crop(path, max_dim=1200) -> tuple[QImage, tuple[int, int]]:
    from PIL import ImageOps, Image
    p = Path(path)
    f = engine.fmt_of(p)
    if f == "svg":
        im = engine.load_image(p)
        try:
            orig_w, orig_h = im.width, im.height
            if max(orig_w, orig_h) > max_dim:
                im.thumbnail((max_dim, max_dim), Image.BILINEAR)
            if im.mode != "RGBA":
                im = im.convert("RGBA")
            data = im.tobytes("raw", "RGBA")
            q = QImage(data, im.width, im.height, im.width * 4, QImage.Format_RGBA8888)
            return q.copy(), (orig_w, orig_h)
        finally:
            im.close()
    if f == "heic":
        try:
            import pillow_heif
            pillow_heif.register_heif_opener()
        except ImportError:
            raise engine.ConversionError("HEIC support needs pillow-heif, which is not installed.")
    with Image.open(p) as im:
        orig_w, orig_h = im.size
        orient = 1
        if im.format != "PNG" or any(k in im.info for k in ("exif", "eXIf", "XML:com.adobe.xmp")):
            try:
                orient = im.getexif().get(0x0112, 1)
            except Exception:
                orient = 1
        if orient in (5, 6, 7, 8):
            orig_w, orig_h = orig_h, orig_w
        if im.format == "JPEG":
            try:
                im.draft("RGB", (max_dim, max_dim))
            except Exception:
                pass
        if max(im.width, im.height) > max_dim:
            im.thumbnail((max_dim, max_dim), Image.BILINEAR)
        if orient != 1:
            im = ImageOps.exif_transpose(im)
        if im.mode != "RGBA":
            im = im.convert("RGBA")
        data = im.tobytes("raw", "RGBA")
        q = QImage(data, im.width, im.height, im.width * 4, QImage.Format_RGBA8888)
        return q.copy(), (orig_w, orig_h)


class CropCanvas(QWidget):
    changed = Signal()
    HANDLE = 7

    def __init__(self, image: QImage, orig_size: tuple[int, int] | None = None, w=456, h=420):
        super().__init__()
        self.img = image
        orig_w, orig_h = orig_size if orig_size else (image.width(), image.height())
        orig_w, orig_h = max(1, orig_w), max(1, orig_h)
        self.bounds = (0.0, 0.0, float(orig_w), float(orig_h))
        self.sel = self.bounds
        self.ratio = None
        self.drag = None
        s = min(w / orig_w, h / orig_h)
        self.scale = s
        self.setFixedSize(max(1, int(orig_w * s)), max(1, int(orig_h * s)))
        self.setMouseTracking(True)
        self._display_pm: QPixmap | None = None
        self._display_dpr: float | None = None
        self._ensure_display_pm()

    def _ensure_display_pm(self):
        dpr = self.devicePixelRatioF() or 1.0
        if self._display_pm is not None and self._display_dpr == dpr:
            return
        tw = max(1, int(round(self.width() * dpr)))
        th = max(1, int(round(self.height() * dpr)))
        scaled = self.img.scaled(tw, th, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        pm = QPixmap.fromImage(scaled)
        pm.setDevicePixelRatio(dpr)
        self._display_pm = pm
        self._display_dpr = dpr

    def to_w(self, x, y):
        return QPointF(x * self.scale, y * self.scale)

    def to_i(self, pt):
        return (pt.x() / self.scale, pt.y() / self.scale)

    def set_sel(self, r):
        self.sel = r; self.update(); self.changed.emit()

    def set_ratio(self, ratio):
        self.ratio = ratio
        self.set_sel(cm.fit_ratio(self.sel, ratio, self.bounds))

    def reset(self):
        self.ratio = None
        self.set_sel(self.bounds)

    def paintEvent(self, e):
        self._ensure_display_pm()
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing)
        if self._display_pm is not None:
            p.drawPixmap(self.rect(), self._display_pm)
        else:
            p.drawImage(self.rect(), self.img)
        l, t, r, b = self.sel
        full = QRectF(self.rect())
        sel = QRectF(self.to_w(l, t), self.to_w(r, b))
        dim = QColor(70, 70, 70, 170)
        for rc in (QRectF(0, 0, full.width(), sel.top()), QRectF(0, sel.bottom(), full.width(), full.height() - sel.bottom()),
                   QRectF(0, sel.top(), sel.left(), sel.height()), QRectF(sel.right(), sel.top(), full.width() - sel.right(), sel.height())):
            p.fillRect(rc, dim)
        p.setPen(QPen(ORANGE, 2)); p.setBrush(Qt.NoBrush); p.drawRect(sel)
        p.setPen(QPen(QColor(0, 0, 0, 110), 1)); p.setBrush(ORANGE)
        cx, cy = sel.center().x(), sel.center().y()
        for x, y in ((sel.left(), sel.top()), (sel.right(), sel.top()), (sel.left(), sel.bottom()), (sel.right(), sel.bottom())):
            p.drawRoundedRect(QRectF(x - 7, y - 7, 14, 14), 2, 2)
        for x, y, w, h in ((cx - 18, sel.top() - 3, 36, 6), (cx - 18, sel.bottom() - 3, 36, 6),
                           (sel.left() - 3, cy - 18, 6, 36), (sel.right() - 3, cy - 18, 6, 36)):
            p.drawRoundedRect(QRectF(x, y, w, h), 3, 3)

    CURSORS = {"tl": Qt.SizeFDiagCursor, "br": Qt.SizeFDiagCursor, "tr": Qt.SizeBDiagCursor, "bl": Qt.SizeBDiagCursor,
               "t": Qt.SizeVerCursor, "b": Qt.SizeVerCursor, "l": Qt.SizeHorCursor, "r": Qt.SizeHorCursor,
               "move": Qt.SizeAllCursor}

    def _hit(self, pos):
        return cm.hit_handle(self.sel, self.to_i(pos), 11 / self.scale)

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            h = self._hit(e.position())
            if h:
                self.drag = (h, self.to_i(e.position()))

    def mouseMoveEvent(self, e):
        if self.drag is None:
            self.setCursor(self.CURSORS.get(self._hit(e.position()), Qt.ArrowCursor))
            return
        h, last = self.drag
        cur = self.to_i(e.position())
        if h == "move":
            self.set_sel(cm.move(self.sel, cur[0] - last[0], cur[1] - last[1], self.bounds))
            self.drag = (h, cur)
        else:
            self.set_sel(cm.resize(self.sel, h, cur, self.ratio, self.bounds))

    def mouseReleaseEvent(self, e):
        self.drag = None


class CropDialog(Panel):
    def __init__(self, path, parent=None):
        super().__init__("Crop Image", 520, parent)
        qimg, orig_sz = pil_to_qimage_crop(path)
        self.canvas = CropCanvas(qimg, orig_size=orig_sz)
        row = QHBoxLayout(); row.addStretch(1); row.addWidget(self.canvas); row.addStretch(1)
        self.body.addLayout(row)
        # aspect ratio segmented control
        seg = QHBoxLayout()
        seg.addWidget(QLabel("Aspect ratio")); seg.addStretch(1)
        self.group = QButtonGroup(self); self.group.setExclusive(True)
        holder = QWidget(); hl = QHBoxLayout(holder); hl.setContentsMargins(3, 3, 3, 3); hl.setSpacing(0)
        holder.setStyleSheet("background:rgba(255,255,255,70);border-radius:11px;")
        for name in cm.RATIOS:
            b = QPushButton(name); b.setCheckable(True); b.setChecked(name == "Free")
            b.setStyleSheet("QPushButton{background:transparent;border:none;border-radius:8px;padding:6px 11px;color:" + theme.TEXT.name() + ";font-weight:600;}"
                            "QPushButton:checked{background:rgba(255,255,255,240);color:" + theme.TEXT.name() + ";}")
            b.clicked.connect(lambda _=False, n=name: self.canvas.set_ratio(cm.RATIOS[n]))
            self.group.addButton(b); hl.addWidget(b)
        seg.addWidget(holder)
        self.body.addLayout(seg)
        # size row
        sz = QHBoxLayout()
        self.w_edit, self.h_edit = QLineEdit(), QLineEdit()
        for e in (self.w_edit, self.h_edit):
            e.setValidator(QIntValidator(1, 1_000_000)); e.setFixedWidth(92)
        self.w_edit.editingFinished.connect(lambda: self._typed("w"))
        self.h_edit.editingFinished.connect(lambda: self._typed("h"))
        sz.addWidget(QLabel("W")); sz.addWidget(self.w_edit); sz.addSpacing(8)
        sz.addWidget(QLabel("H")); sz.addWidget(self.h_edit); sz.addWidget(QLabel("px")); sz.addStretch(1)
        self.body.addLayout(sz)
        btns = QHBoxLayout()
        reset = QPushButton("Reset"); reset.clicked.connect(self._reset)
        ok = QPushButton("Apply"); ok.setObjectName("primary"); ok.clicked.connect(self.accept)
        btns.addWidget(reset); btns.addStretch(1); btns.addWidget(ok)
        self.body.addLayout(btns)
        self.canvas.changed.connect(self._sync)
        self._sync()

    def _reset(self):
        self.group.buttons()[0].setChecked(True)
        self.canvas.reset()

    def _sync(self):
        l, t, r, b = self.canvas.sel
        wt, ht = str(round(r - l)), str(round(b - t))
        if self.w_edit.text() != wt:
            self.w_edit.setText(wt)
        if self.h_edit.text() != ht:
            self.h_edit.setText(ht)

    def _typed(self, which):
        try:
            w, h = int(self.w_edit.text()), int(self.h_edit.text())
        except ValueError:
            return self._sync()
        self.canvas.set_sel(cm.set_size(self.canvas.sel, w, h, self.canvas.ratio, self.canvas.bounds, which))

    def box(self):
        return tuple(round(v) for v in self.canvas.sel)


# ---------------------------------------------------------------------------- action confirm / rename
class ActionConfirmDialog(Panel):
    """Pre-action confirmation, parameter configuration, and file rename dialog."""

    def __init__(self, title: str, paths: list[str], target_or_tool: str, is_conv: bool = True,
                 parent=None, settings=None):
        super().__init__(f"Vitarg: {title}", 520, parent)
        self.paths = [Path(p) for p in paths]
        self.target = target_or_tool
        self.is_conv = is_conv
        from .settings import Settings
        self.settings = settings or Settings()
        self._closed = False
        self._next_tid = 0
        self._bg_callbacks = {}
        self._preview_badge = None
        p0 = self.paths[0] if self.paths else None
        n_files = len(self.paths)

        # 1. Source file header
        if n_files == 0:
            src_lbl = QLabel("📁 <b>No files selected</b>")
        elif n_files == 1:
            if p0.is_dir():
                src_lbl = QLabel(f"📁 <b>{p0.name}/</b> (Folder)")
            else:
                from .estimator import format_size
                try:
                    sz = format_size(p0.stat().st_size)
                except Exception:
                    sz = ""
                src_lbl = QLabel(f"📄 <b>{p0.name}</b> {f'({sz})' if sz else ''}")
        else:
            names = ", ".join(p.name for p in self.paths[:3])
            if n_files > 3:
                names += f"... (+{n_files - 3} more)"
            src_lbl = QLabel(f"📁 <b>{n_files} items selected:</b> {names}")
        src_lbl.setWordWrap(True)
        self.body.addWidget(src_lbl)

        # 2. Conversion / Action Preview badge (created synchronously, populated asynchronously)
        if is_conv and p0 and not p0.is_dir():
            prev_badge = QLabel("📊 Estimating output size…")
            prev_badge.setStyleSheet(
                "background: rgba(124, 58, 237, 0.15); border: 1px solid rgba(124, 58, 237, 0.35); "
                "border-radius: 6px; padding: 6px 10px; color: #E0E7FF; font-size: 11px;"
            )
            prev_badge.setWordWrap(True)
            self.body.addWidget(prev_badge)
            self._preview_badge = prev_badge

            def _est_work(src_p=p0, tgt=target_or_tool):
                from .estimator import estimate_conversion
                return estimate_conversion(src_p, tgt)

            self._run_bg(_est_work, self._on_estimate_ready)

        # 3. Conversion Options Section (when is_conv and target is audio or video)
        target_lower = str(target_or_tool).lower().lstrip(".")
        self.is_audio_target = target_lower in engine.AUDIO_OUT
        self.is_video_target = target_lower in engine.VIDEO_OUT
        self.has_audio_options = is_conv and (self.is_audio_target or self.is_video_target)

        if self.has_audio_options:
            opts_box = QWidget()
            opts_lay = QVBoxLayout(opts_box)
            opts_lay.setContentsMargins(0, 4, 0, 4)
            opts_lay.setSpacing(6)

            opts_title = QLabel("⚙️ Conversion Audio & Quality Options:")
            opts_title.setStyleSheet("color: #A78BFA; font-weight: bold; font-size: 12px;")
            opts_lay.addWidget(opts_title)

            grid = QGridLayout()
            grid.setVerticalSpacing(8)
            grid.setHorizontalSpacing(10)

            # Volume row (Slider + Spinbox + Status label)
            vol_lbl = QLabel("🔊 Volume:")
            vol_lbl.setStyleSheet("font-weight: 500;")
            grid.addWidget(vol_lbl, 0, 0)

            vol_row = QHBoxLayout()
            vol_row.setSpacing(8)
            self.vol_slider = QSlider(Qt.Horizontal)
            self.vol_slider.setRange(10, 600)
            self.vol_slider.setValue(100)
            self.vol_slider.setSingleStep(5)
            self.vol_slider.setPageStep(25)

            self.vol_spin = QSpinBox()
            self.vol_spin.setRange(10, 600)
            self.vol_spin.setValue(100)
            self.vol_spin.setSingleStep(5)
            self.vol_spin.setSuffix("%")
            self.vol_spin.setFixedWidth(75)

            self.vol_status = QLabel("Normal (100%)")
            self.vol_status.setFixedWidth(95)
            self.vol_status.setStyleSheet("color: #9CA3AF; font-size: 11px;")

            def _on_vol_changed(v):
                self.vol_spin.blockSignals(True)
                self.vol_slider.blockSignals(True)
                self.vol_spin.setValue(v)
                self.vol_slider.setValue(v)
                self.vol_spin.blockSignals(False)
                self.vol_slider.blockSignals(False)
                if v == 100:
                    self.vol_status.setText("Normal (100%)")
                    self.vol_status.setStyleSheet("color: #9CA3AF; font-size: 11px;")
                elif v > 100:
                    self.vol_status.setText(f"+{v - 100}% Boost")
                    self.vol_status.setStyleSheet("color: #34D399; font-size: 11px; font-weight: bold;")
                else:
                    self.vol_status.setText(f"-{100 - v}% Lower")
                    self.vol_status.setStyleSheet("color: #F87171; font-size: 11px;")

            self.vol_slider.valueChanged.connect(_on_vol_changed)
            self.vol_spin.valueChanged.connect(_on_vol_changed)

            vol_row.addWidget(self.vol_slider, stretch=1)
            vol_row.addWidget(self.vol_spin)
            vol_row.addWidget(self.vol_status)
            grid.addLayout(vol_row, 0, 1)

            # Equalizer preset row
            eq_lbl = QLabel("🎛️ Equalizer:")
            eq_lbl.setStyleSheet("font-weight: 500;")
            grid.addWidget(eq_lbl, 1, 0)

            self.eq_combo = QComboBox()
            self.eq_combo.addItems([
                "Flat (Original)",
                "Bass Boost (+8dB)",
                "Ultra Bass (+14dB)",
                "Vocal Boost",
                "Treble Boost",
                "Loudness & Clarity"
            ])
            self.eq_combo.setCurrentText("Flat (Original)")
            grid.addWidget(self.eq_combo, 1, 1)

            # Bitrate row (for audio targets or general audio quality)
            next_row = 2
            if self.is_audio_target:
                bitrate_lbl = QLabel("🎵 Bitrate:")
                bitrate_lbl.setStyleSheet("font-weight: 500;")
                grid.addWidget(bitrate_lbl, next_row, 0)

                self.bitrate_combo = QComboBox()
                self.bitrate_combo.addItems([
                    "320 kbps (High Quality)",
                    "256 kbps",
                    "192 kbps (Standard)",
                    "128 kbps (Compact)",
                    "96 kbps (Voice)"
                ])
                def_bitrate = getattr(self.settings, "audio_bitrate_k", 192)
                matched = False
                for i in range(self.bitrate_combo.count()):
                    if str(def_bitrate) in self.bitrate_combo.itemText(i):
                        self.bitrate_combo.setCurrentIndex(i)
                        matched = True
                        break
                if not matched:
                    self.bitrate_combo.setCurrentText("192 kbps (Standard)")
                grid.addWidget(self.bitrate_combo, next_row, 1)
                next_row += 1

            opts_lay.addLayout(grid)

            # Audio Preview Button
            self.play_btn = QPushButton("🔊 Listen Preview Sample (2s)")
            self.play_btn.setStyleSheet(
                "background: rgba(124, 58, 237, 0.25); border: 1px solid rgba(124, 58, 237, 0.5); "
                "color: #E0E7FF; font-weight: bold; padding: 6px 12px; border-radius: 6px; margin: 2px 0;"
            )
            self.play_btn.clicked.connect(self._play_preview_sample)
            opts_lay.addWidget(self.play_btn)

            self.body.addWidget(opts_box)

        # 4. Rename Section
        ext = f".{target_or_tool.lower().lstrip('.')}" if is_conv else (p0.suffix if p0 else "")
        default_name = p0.stem if (p0 and n_files == 1) else "{name}"
        ren_box, self.name_edit = _build_rename_box(
            default_name,
            self.accept,
            "🏷️ Output File Name (Edit before converting):",
            hint_text=f"Extension <b>{ext}</b> will be preserved automatically. Press Enter to proceed.",
            select_all=True,
        )
        self.body.addWidget(ren_box)

        # 5. Action Buttons
        btn_row = QHBoxLayout()
        cancel_btn = QPushButton("Cancel (Esc)")
        cancel_btn.clicked.connect(self.reject)

        action_txt = f"Convert to {target_or_tool.upper()} ⚡" if is_conv else "Start Action ⚡"
        ok_btn = QPushButton(action_txt)
        ok_btn.setObjectName("primary")
        ok_btn.setDefault(True)
        ok_btn.clicked.connect(self.accept)

        btn_row.addWidget(cancel_btn)
        btn_row.addStretch(1)
        btn_row.addWidget(ok_btn)
        self.body.addLayout(btn_row)

    def _run_bg(self, fn, callback):
        self._next_tid += 1
        tid = self._next_tid
        task = _BgTask(tid, fn)
        self._bg_callbacks[tid] = (task.signals, callback)
        task.signals.done.connect(self._on_bg_done, Qt.QueuedConnection)
        QThreadPool.globalInstance().start(task)

    def _on_bg_done(self, tid: int, res, err):
        entry = self._bg_callbacks.pop(tid, None)
        if self._closed or not shiboken6.isValid(self) or entry is None:
            return
        entry[1](res, err)

    def _on_estimate_ready(self, est, err):
        if self._preview_badge is None or not shiboken6.isValid(self._preview_badge):
            return
        if err is not None or not est:
            self._preview_badge.hide()
            return
        self._preview_badge.setText(f"📊 {est['summary']}")

    def reject(self):
        self._closed = True
        _purge_audio_preview()
        super().reject()

    def accept(self):
        self._closed = True
        _purge_audio_preview()
        super().accept()

    def hideEvent(self, e):
        _purge_audio_preview()
        super().hideEvent(e)

    def closeEvent(self, e):
        self._closed = True
        _purge_audio_preview()
        super().closeEvent(e)

    def _get_selected_bitrate_k(self) -> int:
        if hasattr(self, "bitrate_combo"):
            txt = self.bitrate_combo.currentText()
            try:
                return int(txt.split()[0])
            except (ValueError, IndexError):
                pass
        return getattr(self.settings, "audio_bitrate_k", 192)

    def _play_preview_sample(self):
        if not self.paths:
            return
        if not hasattr(self, "_preview_lock"):
            self._preview_lock = threading.Lock()
        src = self.paths[0]
        vol = self.vol_spin.value()
        eq_pr = self.eq_combo.currentText()
        from .tools import build_audio_filter
        af = build_audio_filter(vol, eq_pr)
        play_audio_preview(src, af, self._preview_lock, check_audio=True, timeout=10)

    def output_name(self) -> str:
        return self.name_edit.text().strip()

    def values(self) -> dict:
        out = {
            "custom_name": self.output_name()
        }
        if getattr(self, "has_audio_options", False):
            out["volume"] = self.vol_spin.value()
            out["bass_preset"] = self.eq_combo.currentText()
            out["bitrate_k"] = self._get_selected_bitrate_k()
        return out


# ---------------------------------------------------------------------------- visual PDF organizer & merger
class PdfOrganizerDialog(Panel):
    """Visual drag-and-drop PDF organizer and merger: reorder pages/files before creating PDF."""
    def __init__(self, paths: list[str], parent=None):
        super().__init__("Vitarg: PDF Page & File Organizer", 520, parent)
        from pathlib import Path
        self.paths = [Path(p) for p in paths]
        self._closed = False
        self._next_tok = 0
        self._next_tid = 0
        self._bg_callbacks = {}

        info_lbl = QLabel(f"📄 <b>{len(self.paths)} files selected.</b> Drag items to reorder pages/files:")
        info_lbl.setWordWrap(True)
        self.body.addWidget(info_lbl)

        self.list_widget = QListWidget()
        self.list_widget.setDragDropMode(QAbstractItemView.InternalMove)
        self.list_widget.setDefaultDropAction(Qt.MoveAction)
        self.list_widget.setSelectionMode(QAbstractItemView.SingleSelection)
        self.list_widget.setIconSize(QSize(42, 42))
        self.list_widget.setStyleSheet(
            "QListWidget { background: rgba(0, 0, 0, 0.4); border: 1px solid rgba(255, 255, 255, 0.15); "
            "border-radius: 8px; padding: 6px; color: #FFFFFF; font-size: 12px; } "
            "QListWidget::item { padding: 6px; border-radius: 6px; margin: 2px 0; } "
            "QListWidget::item:selected { background: rgba(124, 58, 237, 0.45); border: 1px solid #7C3AED; } "
            "QListWidget::item:hover { background: rgba(255, 255, 255, 0.08); }"
        )
        self.list_widget.setMinimumHeight(240)
        self.body.addWidget(self.list_widget)

        self._populate_list(self.paths)

        # Control Row (Up, Down, Remove, Add More)
        btn_bar = QHBoxLayout()
        btn_bar.setSpacing(6)
        up_btn = QPushButton("▲ Move Up")
        up_btn.clicked.connect(self._move_up)
        dn_btn = QPushButton("▼ Move Down")
        dn_btn.clicked.connect(self._move_down)
        rm_btn = QPushButton("✖ Remove")
        rm_btn.clicked.connect(self._remove_selected)
        add_btn = QPushButton("➕ Add Files…")
        add_btn.clicked.connect(self._add_files)
        for b in (up_btn, dn_btn, rm_btn, add_btn):
            b.setStyleSheet("background: rgba(255, 255, 255, 0.08); font-size: 11px; padding: 4px 10px; border-radius: 4px;")
            btn_bar.addWidget(b)
        btn_bar.addStretch(1)
        self.body.addLayout(btn_bar)

        # Output Name section
        ren_box = QWidget()
        rb_lay = QVBoxLayout(ren_box)
        rb_lay.setContentsMargins(0, 8, 0, 4)
        rb_lay.setSpacing(4)
        rb_lbl = QLabel("🏷️ Output PDF Name:")
        rb_lbl.setStyleSheet("color: #7C3AED; font-weight: bold; font-size: 11px;")
        rb_lay.addWidget(rb_lbl)

        def_name = "Merged.pdf" if any(p.suffix.lower() == ".pdf" for p in self.paths) else "Images.pdf"
        self.name_edit = QLineEdit(Path(def_name).stem)
        self.name_edit.setStyleSheet(
            "background: rgba(0, 0, 0, 0.35); border: 1.5px solid #7C3AED; "
            "border-radius: 6px; padding: 6px 10px; color: #FFFFFF; font-size: 13px;"
        )
        self.name_edit.returnPressed.connect(self.accept)
        rb_lay.addWidget(self.name_edit)
        self.body.addWidget(ren_box)

        # Action Buttons
        row = QHBoxLayout()
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        self.ok_btn = QPushButton("Create PDF ⚡")
        self.ok_btn.setObjectName("primary")
        self.ok_btn.setDefault(True)
        self.ok_btn.clicked.connect(self.accept)
        row.addWidget(cancel)
        row.addStretch(1)
        row.addWidget(self.ok_btn)
        self.body.addLayout(row)
        self._update_ok_btn()

    def reject(self):
        self._closed = True
        super().reject()

    def closeEvent(self, e):
        self._closed = True
        super().closeEvent(e)

    def _update_ok_btn(self):
        if hasattr(self, "ok_btn"):
            self.ok_btn.setEnabled(self.list_widget.count() > 0)

    def _run_bg(self, fn, callback):
        self._next_tid += 1
        tid = self._next_tid
        task = _BgTask(tid, fn)
        self._bg_callbacks[tid] = (task.signals, callback)
        task.signals.done.connect(self._on_bg_done, Qt.QueuedConnection)
        QThreadPool.globalInstance().start(task)

    def _on_bg_done(self, tid: int, res, err):
        entry = self._bg_callbacks.pop(tid, None)
        if self._closed or not shiboken6.isValid(self) or entry is None:
            return
        entry[1](res, err)

    def _populate_list(self, paths):
        from pathlib import Path
        from .estimator import format_size
        from .tools import thumb
        pending = []
        for p in paths:
            p = Path(p)
            sz = ""
            try:
                sz = f" ({format_size(p.stat().st_size)})"
            except Exception:
                pass
            self._next_tok += 1
            tok = self._next_tok
            item = QListWidgetItem(f"📄 {p.name}{sz}")
            item.setData(Qt.UserRole, str(p))
            item.setData(Qt.UserRole + 1, tok)
            self.list_widget.addItem(item)
            sf = engine.fmt_of(p)
            if sf in engine.IMAGE_IN or sf == "pdf":
                pending.append((tok, p, sf))
        self._update_ok_btn()

        for tok, p, sf in pending:
            def _load_thumb(path=p, fmt=sf):
                if fmt in engine.IMAGE_IN:
                    im = thumb(path, (64, 64))
                    try:
                        return pil_image_to_qimage(im)
                    finally:
                        im.close()
                fz = engine._fitz()
                lock = getattr(engine, "_FITZ_LOCK", None)
                def _render_pdf():
                    with fz.open(str(path)) as doc:
                        if len(doc) > 0:
                            page = doc[0]
                            rect = page.rect
                            scale = min(84.0 / max(1.0, rect.width), 84.0 / max(1.0, rect.height), 2.0)
                            pix = page.get_pixmap(matrix=fz.Matrix(scale, scale), alpha=False)
                            samples = pix.samples
                            return QImage(samples, pix.width, pix.height, pix.stride, QImage.Format_RGB888).copy()
                    return None
                if lock is not None:
                    with lock:
                        return _render_pdf()
                return _render_pdf()

            self._run_bg(_load_thumb, lambda qim, _err, t=tok: self._apply_thumb(t, qim))

    def _apply_thumb(self, tok: int, qim):
        if qim is None or self._closed or not shiboken6.isValid(self.list_widget):
            return
        for row in range(self.list_widget.count()):
            item = self.list_widget.item(row)
            if item is not None and item.data(Qt.UserRole + 1) == tok:
                item.setIcon(QPixmap.fromImage(qim))
                break

    def _move_up(self):
        row = self.list_widget.currentRow()
        if row > 0:
            item = self.list_widget.takeItem(row)
            self.list_widget.insertItem(row - 1, item)
            self.list_widget.setCurrentRow(row - 1)

    def _move_down(self):
        row = self.list_widget.currentRow()
        if 0 <= row < self.list_widget.count() - 1:
            item = self.list_widget.takeItem(row)
            self.list_widget.insertItem(row + 1, item)
            self.list_widget.setCurrentRow(row + 1)

    def _remove_selected(self):
        row = self.list_widget.currentRow()
        if row >= 0:
            self.list_widget.takeItem(row)
            self._update_ok_btn()

    def _add_files(self):
        files, _ = QFileDialog.getOpenFileNames(self, "Select Files to Add to PDF")
        if files:
            from pathlib import Path
            self._populate_list([Path(f) for f in files])

    def accept(self):
        if self.list_widget.count() == 0:
            QMessageBox.warning(self, "No files", "Please keep at least one file to create a PDF.")
            return
        self._closed = True
        super().accept()

    def ordered_paths(self) -> list[str]:
        res = []
        for i in range(self.list_widget.count()):
            res.append(self.list_widget.item(i).data(Qt.UserRole))
        return res

    def output_name(self) -> str:
        t = self.name_edit.text().strip()
        if t.lower().endswith(".pdf"):
            t = t[:-4]
        return t


# ---------------------------------------------------------------------------- clipboard quick convert dialog
class ClipboardConvertDialog(Panel):
    """Popup dialog when taking screenshot / copying image to clipboard: change filename, format, and save."""
    def __init__(self, qimg: QImage, settings, parent=None):
        super().__init__("Vitarg: Convert Clipboard Image", 460, parent)
        from pathlib import Path
        import time
        self.qimg = qimg
        self.s = settings

        self.prev_lbl = QLabel()
        self.prev_lbl.setAlignment(Qt.AlignCenter)
        self.prev_lbl.setFixedHeight(180)
        pm = QPixmap.fromImage(qimg.scaled(380, 170, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        self.prev_lbl.setPixmap(pm)
        self.body.addWidget(self.prev_lbl)

        grid = QGridLayout()
        grid.setVerticalSpacing(8)

        grid.addWidget(QLabel("File Name:"), 0, 0)
        def_name = f"Screenshot_{time.strftime('%Y%m%d_%H%M%S')}"
        self.name_edit = QLineEdit(def_name)
        self.name_edit.setStyleSheet(
            "background: rgba(0, 0, 0, 0.35); border: 1.5px solid #7C3AED; "
            "border-radius: 6px; padding: 5px 8px; color: #FFFFFF;"
        )
        self.name_edit.selectAll()
        grid.addWidget(self.name_edit, 0, 1)

        grid.addWidget(QLabel("Format:"), 1, 0)
        self.fmt_combo = QComboBox()
        self.fmt_combo.addItems(["PNG", "JPG", "WebP", "PDF", "BMP"])
        self.fmt_combo.setCurrentText("PNG")
        grid.addWidget(self.fmt_combo, 1, 1)

        grid.addWidget(QLabel("Folder:"), 2, 0)
        f_row = QHBoxLayout()
        out_def = settings.output_folder or str(Path.home() / "Desktop")
        self.dir_edit = QLineEdit(out_def)
        br_btn = QPushButton("Browse…")
        br_btn.clicked.connect(self._browse)
        f_row.addWidget(self.dir_edit, 1)
        f_row.addWidget(br_btn)
        grid.addLayout(f_row, 2, 1)

        self.body.addLayout(grid)

        row = QHBoxLayout()
        cancel = QPushButton("Cancel (Esc)")
        cancel.clicked.connect(self.reject)
        save_btn = QPushButton("Save Image ⚡")
        save_btn.setObjectName("primary")
        save_btn.setDefault(True)
        save_btn.clicked.connect(self._do_save)
        self._save_btn = save_btn
        self._closed = False
        self._saving = False
        self._next_tid = 0
        self._bg_callbacks = {}
        row.addWidget(cancel)
        row.addStretch(1)
        row.addWidget(save_btn)
        self.body.addLayout(row)
        self.saved_path = None

    def reject(self):
        self._closed = True
        super().reject()

    def closeEvent(self, e):
        self._closed = True
        super().closeEvent(e)

    def _browse(self):
        d = QFileDialog.getExistingDirectory(self, "Select Output Folder", self.dir_edit.text())
        if d:
            self.dir_edit.setText(d)

    def _run_bg(self, fn, callback):
        self._next_tid += 1
        tid = self._next_tid
        task = _BgTask(tid, fn)
        self._bg_callbacks[tid] = (task.signals, callback)
        task.signals.done.connect(self._on_bg_done, Qt.QueuedConnection)
        QThreadPool.globalInstance().start(task)

    def _on_bg_done(self, tid: int, res, err):
        entry = self._bg_callbacks.pop(tid, None)
        if self._closed or not shiboken6.isValid(self) or entry is None:
            return
        entry[1](res, err)

    def _do_save(self):
        if self._saving:
            return
        from pathlib import Path
        name = self.name_edit.text().strip() or "Screenshot"
        fmt = self.fmt_combo.currentText().lower()
        if name.lower().endswith(f".{fmt}"):
            name = name[:-(len(fmt) + 1)] or "Screenshot"
        out_dir = Path(self.dir_edit.text().strip() or (Path.home() / "Desktop"))
        overwrite = (self.s.overwrite == "overwrite")
        jpg_q = self.s.jpg_quality
        webp_q = self.s.webp_quality
        conv = self.qimg.convertToFormat(QImage.Format_RGBA8888)
        raw_bytes = bytes(conv.constBits())
        w, h, bpl = conv.width(), conv.height(), conv.bytesPerLine()

        self._saving = True
        self._save_btn.setEnabled(False)
        self._save_btn.setText("Saving…")

        def _save_work():
            from PIL import Image
            out_dir.mkdir(parents=True, exist_ok=True)
            out_path = engine.unique_name(out_dir, f"{name}.{fmt}", overwrite=overwrite)
            pil_im = Image.frombytes("RGBA", (w, h), raw_bytes, "raw", "RGBA", bpl, 1)
            try:
                if fmt == "png":
                    pil_im.save(out_path, "PNG", optimize=True)
                elif fmt in ("jpg", "jpeg"):
                    engine._flatten(pil_im).save(out_path, "JPEG", quality=jpg_q)
                elif fmt == "webp":
                    pil_im.save(out_path, "WEBP", quality=webp_q)
                elif fmt == "pdf":
                    engine._flatten(pil_im).save(out_path, "PDF", resolution=150.0)
                elif fmt == "bmp":
                    engine._flatten(pil_im).save(out_path, "BMP")
                else:
                    pil_im.save(out_path)
            finally:
                pil_im.close()
            return str(out_path)

        self._run_bg(_save_work, self._on_save_done)

    def _on_save_done(self, saved_path, err):
        self._saving = False
        if shiboken6.isValid(self._save_btn):
            self._save_btn.setEnabled(True)
            self._save_btn.setText("Save Image ⚡")
        if err is not None:
            QMessageBox.critical(self, "Save Failed", f"Could not save clipboard image:\n{err}")
            return
        self.saved_path = saved_path
        from .undo import undo_manager, notify_explorer
        undo_manager.record("Clipboard Image", [self.saved_path])
        notify_explorer([self.saved_path])
        self._closed = True
        self.accept()
