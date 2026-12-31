"""Background workers and progress window with Conversion Preview, Auto Rename, and Undo / Rollback."""
from __future__ import annotations
import os, subprocess, sys, threading, uuid
from pathlib import Path

import shiboken6
from PySide6.QtCore import Qt, QObject, QRunnable, QThread, QThreadPool, Signal, QTimer, QRectF
from PySide6.QtGui import QPainter, QColor, QPainterPath, QBrush
from PySide6.QtWidgets import (QLabel, QPushButton, QTextEdit, QWidget, QHBoxLayout,
                               QVBoxLayout)

from . import engine
from .engine import Cancelled
from .estimator import estimate_conversion, format_size
from .theme import Panel, PURPLE
from .undo import undo_manager, notify_explorer, reveal_in_explorer


def _scandir_size(path_str: str) -> int:
    """Compute file or recursive directory byte size using os.scandir (off GUI thread)."""
    try:
        if not os.path.exists(path_str):
            return 0
        if not os.path.isdir(path_str):
            return os.stat(path_str).st_size
        total = 0
        stack = [path_str]
        while stack:
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(entry.path)
                            elif entry.is_file(follow_symlinks=False):
                                total += entry.stat(follow_symlinks=False).st_size
                        except OSError:
                            pass
            except OSError:
                pass
        return total
    except OSError:
        return 0


class _PoolSignals(QObject):
    result = Signal(object)


class _PoolTask(QRunnable):
    def __init__(self, fn, cancel_flag: threading.Event):
        super().__init__()
        self.setAutoDelete(True)
        self.fn = fn
        self.cancel_flag = cancel_flag
        self.signals = _PoolSignals()

    def run(self):
        if self.cancel_flag.is_set():
            return
        try:
            res = self.fn()
        except Exception:
            res = None
        if self.cancel_flag.is_set():
            return
        try:
            if shiboken6.isValid(self.signals):
                self.signals.result.emit(res)
        except Exception:
            pass


class Worker(QThread):
    progress = Signal(float)
    done = Signal(list, list)          # outputs, errors [(name, message)]
    crashed = Signal(str)

    def __init__(self, fn):
        super().__init__()
        self.fn = fn
        self.cancel = threading.Event()

    def run(self):
        try:
            outs, errs = self.fn(self.progress.emit, self.cancel)
            self.done.emit([str(o) for o in outs], errs)
        except Cancelled:
            self.done.emit([], [])
        except Exception as e:
            self.crashed.emit(f"{type(e).__name__}: {e}")


class Bar(QWidget):
    """Custom-drawn royal purple progress bar (indeterminate until the first real value arrives)."""

    def __init__(self):
        super().__init__()
        self.value = -1.0
        self.phase = 0.0
        self.setFixedHeight(12)
        self.t = QTimer(self)
        self.t.timeout.connect(self._anim)
        self.t.start(30)

    def _anim(self):
        if self.value < 0:
            self.phase = (self.phase + 0.02) % 1.0
            self.update()
        else:
            self.t.stop()

    def set_value(self, v):
        self.value = v
        if v >= 0:
            if self.t.isActive():
                self.t.stop()
        elif not self.t.isActive():
            self.t.start(30)
        self.update()

    def stop(self):
        if self.t.isActive():
            self.t.stop()

    def hideEvent(self, e):
        self.stop()
        super().hideEvent(e)

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect())
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(0, 0, 0, 55))
        p.drawRoundedRect(r, 6, 6)
        p.setBrush(PURPLE)
        if self.value >= 0:
            p.drawRoundedRect(QRectF(0, 0, max(12.0, r.width() * min(1.0, self.value)), r.height()), 6, 6)
        else:
            w = r.width() * 0.3
            x = (r.width() + w) * self.phase - w
            path = QPainterPath(); path.addRoundedRect(QRectF(x, 0, w, r.height()), 6, 6)
            clip = QPainterPath(); clip.addRoundedRect(r, 6, 6)
            p.fillPath(path.intersected(clip), PURPLE)


class JobWindow(Panel):
    job_done = Signal(object)      # not 'finished': that name belongs to QDialog

    def __init__(self, title: str, subtitle: str, fn, sources: list[str] = None,
                 target_or_tool: str = "", custom_name: str = "", job_id: str | None = None):
        super().__init__(title, 420)
        self.job_id = job_id or uuid.uuid4().hex[:10]
        self.sources = [str(Path(s)) for s in (sources or [])]
        self.target = target_or_tool
        self.custom_name = custom_name
        self.outputs: list[str] = []
        self._auto_close_timer = None
        self._countdown = 8
        self._released = False
        self._closing = False
        self._cancel_bg = threading.Event()

        self.sub = QLabel(subtitle)
        self.sub.setObjectName("hint")
        self.sub.setAlignment(Qt.AlignCenter)
        self.sub.setWordWrap(True)
        self.body.addWidget(self.sub)

        # 1. Conversion Preview & Output Size Estimator (offloaded to QThreadPool)
        self.preview_lbl = None
        if self.sources and self.target and self.target not in ("crop", "edit", "metadata", "inspect"):
            self.preview_lbl = QLabel("📊 Estimating output...")
            self.preview_lbl.setStyleSheet(
                "background: rgba(124, 58, 237, 0.15); border: 1px solid rgba(124, 58, 237, 0.35); "
                "border-radius: 6px; padding: 5px 8px; color: #E0E7FF; font-size: 11px;"
            )
            self.preview_lbl.setWordWrap(True)
            self.preview_lbl.setAlignment(Qt.AlignCenter)
            self.body.addWidget(self.preview_lbl)
            src0, tgt = self.sources[0], self.target
            task = _PoolTask(lambda: estimate_conversion(src0, tgt), self._cancel_bg)
            task.signals.result.connect(self._on_estimate_ready)
            QThreadPool.globalInstance().start(task)

        # Progress bar
        self.bar = Bar()
        self.body.addWidget(self.bar)

        # 2. Show chosen output name (read-only info badge, rename already handled by engine/tools)
        self.rename_container = QWidget()
        ren_lay = QVBoxLayout(self.rename_container)
        ren_lay.setContentsMargins(0, 4, 0, 4)
        ren_lay.setSpacing(4)
        if custom_name:
            name_lbl = QLabel(f"🏷️ Output name: <b>{custom_name}</b>")
            name_lbl.setStyleSheet("color: #A0A0AB; font-size: 11px;")
            ren_lay.addWidget(name_lbl)
        self.body.addWidget(self.rename_container)
        if not custom_name:
            self.rename_container.hide()

        # 3. CPU Mode Status Text (User requested: clean text badge, no selector buttons)
        self.cpu_container = QWidget()
        cpu_lay = QHBoxLayout(self.cpu_container)
        cpu_lay.setContentsMargins(0, 2, 0, 4)
        cpu_lay.setSpacing(6)

        mode = engine.get_cpu_mode()
        badge_text = "🍃 CPU: Eco Mode" if mode == "eco" else "⚡ CPU: Full Speed"
        self.cpu_lbl = QLabel(badge_text)
        self.cpu_lbl.setStyleSheet(
            "color: #C4B5FD; background: rgba(124, 58, 237, 0.2); border: 1px solid rgba(139, 92, 246, 0.35); "
            "border-radius: 6px; padding: 3px 8px; font-size: 11px; font-weight: 500;"
        )
        cpu_lay.addWidget(self.cpu_lbl)
        cpu_lay.addStretch(1)
        self.body.addWidget(self.cpu_container)

        # Worker initialization
        self.worker = Worker(fn)
        self.worker.progress.connect(lambda v: self.bar.set_value(v if v > 0 else -1.0))
        self.worker.done.connect(self._done)
        self.worker.crashed.connect(self._on_crashed)

    def _on_estimate_ready(self, est):
        if self._closing or not shiboken6.isValid(self):
            return
        lbl = getattr(self, "preview_lbl", None)
        if lbl is None or not shiboken6.isValid(lbl):
            return
        if isinstance(est, dict) and est.get("summary"):
            lbl.setText(f"📊 {est['summary']}")
            lbl.show()
        else:
            lbl.hide()

    def _on_crashed(self, m: str):
        self._fail([("Unexpected error", m)])

    def start(self):
        undo_manager.begin_job_scope(self.job_id)
        self.show()
        self.worker.start()

    def _done(self, outs, errs):
        if self._closing or (hasattr(self, "worker") and self.worker.cancel.is_set()):
            undo_manager.discard_job_scope(self.job_id)
            return
        if hasattr(self, "cpu_container"):
            self.cpu_container.hide()
        if errs:
            undo_manager.discard_job_scope(self.job_id)
            self._fail(errs, bool(outs))
            return

        self.outputs = list(outs)
        self.bar.set_value(1.0)
        self.bar.hide()
        self.rename_container.hide()
        if outs:
            pre_backups = undo_manager.end_job_scope(self.job_id)
            notify_explorer(outs)
            undo_manager.record(self.windowTitle(), outs, pre_backups=pre_backups)
        else:
            undo_manager.discard_job_scope(self.job_id)

        # Update Subtitle & Show result details
        out_names = [Path(o).name for o in outs[:3]]
        if len(outs) > 3:
            out_names.append(f"... +{len(outs)-3} more")
        self.sub.setText(f"✅ Success! Generated: {', '.join(out_names)}")
        self.sub.setStyleSheet("color: #34D399; font-weight: bold;")

        # Size Comparison & Visual Stats Card (offloaded off GUI thread)
        self.stats_lbl = QLabel()
        self.stats_lbl.setAlignment(Qt.AlignCenter)
        self.stats_lbl.hide()
        self.body.addWidget(self.stats_lbl)
        if self.sources and outs:
            srcs_copy = list(self.sources)
            outs_copy = list(outs)

            def _calc_sizes():
                return (
                    sum(_scandir_size(s) for s in srcs_copy),
                    sum(_scandir_size(o) for o in outs_copy),
                )

            task = _PoolTask(_calc_sizes, self._cancel_bg)
            task.signals.result.connect(self._on_stats_ready)
            QThreadPool.globalInstance().start(task)

        # Action Buttons Row (Undo / Rollback, Open Folder, Close)
        actions_row = QHBoxLayout()
        actions_row.setSpacing(8)

        self.undo_btn = QPushButton("↩ Undo / Rollback")
        self.undo_btn.setToolTip("Delete generated files and revert this operation")
        self.undo_btn.setStyleSheet(
            "background: rgba(239, 68, 68, 0.25); border: 1px solid rgba(239, 68, 68, 0.6); "
            "color: #FCA5A5; font-weight: bold; border-radius: 6px; padding: 6px 12px;"
        )
        self.undo_btn.clicked.connect(self._on_undo)
        actions_row.addWidget(self.undo_btn)

        open_btn = QPushButton("📂 Open Folder")
        open_btn.setStyleSheet("background: rgba(255, 255, 255, 0.1); border-radius: 6px; padding: 6px 10px;")
        open_btn.clicked.connect(self._open_folder)
        actions_row.addWidget(open_btn)

        actions_row.addStretch(1)

        self.close_btn = QPushButton(f"Done ({self._countdown}s)")
        self.close_btn.setObjectName("primary")
        self.close_btn.clicked.connect(self.close_and_release)
        actions_row.addWidget(self.close_btn)

        self.body.addLayout(actions_row)

        # Start graceful auto-close countdown
        self._auto_close_timer = QTimer(self)
        self._auto_close_timer.timeout.connect(self._on_countdown_tick)
        self._auto_close_timer.start(1000)

    def _on_stats_ready(self, sizes):
        if self._closing or not shiboken6.isValid(self):
            return
        lbl = getattr(self, "stats_lbl", None)
        if lbl is None or not shiboken6.isValid(lbl) or not sizes:
            return
        in_sz, out_sz = sizes
        if in_sz > 0 and out_sz > 0:
            diff = out_sz - in_sz
            pct = (abs(diff) / in_sz) * 100.0
            in_str, out_str = format_size(in_sz), format_size(out_sz)
            if diff < 0:
                saved_str = format_size(abs(diff))
                card_txt = f"📉 <b>{in_str}</b> ➔ <b>{out_str}</b> &nbsp;({pct:.1f}% smaller, saved {saved_str})"
                card_style = (
                    "background: rgba(16, 185, 129, 0.15); border: 1px solid rgba(16, 185, 129, 0.4); "
                    "border-radius: 6px; padding: 6px 10px; color: #6EE7B7; font-size: 11px;"
                )
            elif diff > 0:
                card_txt = f"📈 <b>{in_str}</b> ➔ <b>{out_str}</b> &nbsp;(+{pct:.1f}%)"
                card_style = (
                    "background: rgba(59, 130, 246, 0.15); border: 1px solid rgba(59, 130, 246, 0.4); "
                    "border-radius: 6px; padding: 6px 10px; color: #93C5FD; font-size: 11px;"
                )
            else:
                card_txt = f"📊 <b>{in_str}</b> ➔ <b>{out_str}</b> &nbsp;(same size)"
                card_style = (
                    "background: rgba(107, 114, 128, 0.15); border: 1px solid rgba(107, 114, 128, 0.4); "
                    "border-radius: 6px; padding: 6px 10px; color: #D1D5DB; font-size: 11px;"
                )
            lbl.setText(card_txt)
            lbl.setStyleSheet(card_style)
            lbl.show()

    def _on_countdown_tick(self):
        self._countdown -= 1
        if self._countdown <= 0:
            if self._auto_close_timer:
                self._auto_close_timer.stop()
            self.close_and_release()
        else:
            self.close_btn.setText(f"Done ({self._countdown}s)")

    def enterEvent(self, e):
        # Hovering stops countdown so user has unlimited time to use Undo
        if self._auto_close_timer and self._auto_close_timer.isActive():
            self._auto_close_timer.stop()
            self.close_btn.setText("Done")
        super().enterEvent(e)

    def _on_undo(self):
        if self._auto_close_timer:
            self._auto_close_timer.stop()
        success, msg, _ = undo_manager.undo()
        if success:
            self.sub.setText("↩ Reverted! Output file(s) removed.")
            self.sub.setStyleSheet("color: #F87171; font-weight: bold;")
            self.undo_btn.setEnabled(False)
            self.undo_btn.setText("Undone ✓")
            self.close_btn.setText("Close")
        else:
            self.sub.setText(f"Undo failed: {msg}")

    def _open_folder(self):
        if self._auto_close_timer:
            self._auto_close_timer.stop()
        if self.outputs:
            target = Path(self.outputs[0])
            try:
                if sys.platform in ("win32", "darwin"):
                    reveal_in_explorer(target)
                else:
                    subprocess.Popen(["xdg-open", str(target.parent)], env=engine.clean_subprocess_env())
            except Exception:
                pass

    def _fail(self, errs, partial=False):
        undo_manager.discard_job_scope(self.job_id)
        if self._closing or (hasattr(self, "worker") and self.worker.cancel.is_set()):
            return
        if hasattr(self, "cpu_container"):
            self.cpu_container.hide()
        self.bar.hide()
        self.rename_container.hide()
        self.sub.setText("Some files could not be processed." if partial else "The operation failed.")
        box = QTextEdit()
        box.setReadOnly(True)
        box.setPlainText("\n\n".join(f"{n}:\n{m}" for n, m in errs))
        box.setFixedHeight(140)
        self.body.addWidget(box)
        b = QPushButton("Close")
        b.setObjectName("primary")
        b.clicked.connect(self.close_and_release)
        self.body.addWidget(b)
        self.show()
        self.raise_()

    def _emit_released(self):
        undo_manager.discard_job_scope(self.job_id)
        if not getattr(self, "_released", False):
            self._released = True
            self.job_done.emit(self)

    def _kill_job_procs(self):
        if hasattr(engine, "kill_job_processes"):
            engine.kill_job_processes(self.job_id)
        else:
            engine.kill_active_processes()

    def _begin_close(self, wait_ms: int = 1500):
        self._closing = True
        self._cancel_bg.set()
        if self._auto_close_timer:
            self._auto_close_timer.stop()
        still_running = False
        if hasattr(self, "worker") and self.worker and self.worker.isRunning():
            self.worker.cancel.set()
            self._kill_job_procs()
            finished = self.worker.wait(wait_ms) if wait_ms > 0 else (not self.worker.isRunning())
            if not finished:
                still_running = True
                try:
                    self.worker.finished.connect(self._emit_released, Qt.UniqueConnection)
                except RuntimeError:
                    pass
                if not self.worker.isRunning():
                    still_running = False
        self.hide()
        if not still_running:
            self._emit_released()

    def close_and_release(self, *, wait_ms: int = 1500):
        self._begin_close(wait_ms=wait_ms)

    def closeEvent(self, e):
        self._begin_close(wait_ms=1500)
        super().closeEvent(e)

    def reject(self):
        self.close_and_release()
