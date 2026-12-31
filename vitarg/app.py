"""Tray application: wires the drag monitor, wheel, dialogs and background jobs together."""
from __future__ import annotations
import importlib
import json
import os
import sys
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Optional

from . import __version__

MAX_IPC_BYTES = 1024 * 1024  # 1 MiB cap on incoming local IPC payloads

_LAZY_IMPORTS: dict[str, tuple[str, Optional[str]]] = {
    "DragMonitor": (".monitor", "DragMonitor"),
    "Wheel": (".wheel", "Wheel"),
    "QLocalServer": ("PySide6.QtNetwork", "QLocalServer"),
    "QLocalSocket": ("PySide6.QtNetwork", "QLocalSocket"),
    "QSystemTrayIcon": ("PySide6.QtWidgets", "QSystemTrayIcon"),
    "ActionConfirmDialog": (".dialogs", "ActionConfirmDialog"),
    "CropDialog": (".dialogs", "CropDialog"),
    "FormDialog": (".dialogs", "FormDialog"),
    "ClipboardConvertDialog": (".dialogs", "ClipboardConvertDialog"),
    "PdfOrganizerDialog": (".dialogs", "PdfOrganizerDialog"),
    "InspectorDialog": (".inspector", "InspectorDialog"),
    "JobWindow": (".jobs", "JobWindow"),
    "SettingsDialog": (".settingsdialog", "SettingsDialog"),
    "UpdateDialog": (".updater", "UpdateDialog"),
    "UpdateCheckThread": (".updater", "UpdateCheckThread"),
    "undo_manager": (".undo", "undo_manager"),
    "engine": (".engine", None),
    "tools": (".tools", None),
    "theme": (".theme", None),
    "keys": (".keys", None),
}
_UI_EXPORTS = ("make_icon", "DropTargetWidget", "Controller")
_UI_REAL: dict[str, object] = {}
_ui_loaded = False


def _sym(name: str):
    g = globals()
    if name in g:
        return g[name]
    return __getattr__(name)


def _ensure_qt_ui() -> None:
    global _ui_loaded
    if _ui_loaded:
        return
    _ui_loaded = True

    from PySide6.QtCore import QTimer, Qt, QPoint
    from PySide6.QtGui import (
        QAction, QColor, QIcon, QPainter, QPixmap, QBrush, QPen,
        QRadialGradient, QCursor, QGuiApplication,
    )
    from PySide6.QtWidgets import (
        QApplication, QMenu, QMessageBox, QFileDialog, QWidget,
    )
    from .settings import Settings, label

    def _make_icon() -> QIcon:
        p = _sym("engine").app_dir() / "assets" / "vitarg.png"
        if p.exists():
            return QIcon(str(p))
        pm = QPixmap(64, 64); pm.fill(Qt.transparent)
        q = QPainter(pm); q.setRenderHint(QPainter.Antialiasing)
        g = QRadialGradient(24, 22, 40); g.setColorAt(0, QColor("#8A2BE2")); g.setColorAt(1, QColor("#4C1D95"))
        q.setBrush(QBrush(g)); q.setPen(Qt.NoPen); q.drawEllipse(6, 8, 52, 52); q.end()
        return QIcon(pm)

    class _DropTargetWidget(QWidget):
        """Floating desktop widget allowing native drag-and-drop on Windows & Linux.
        Supports persistent position and optional magnetic edge-docked sliver mode.
        """
        FULL_SIZE = 72
        SLIVER_W = 12

        def __init__(self, ctl: _Controller):
            super().__init__(None, Qt.WindowStaysOnTopHint | Qt.FramelessWindowHint | Qt.Tool)
            self.ctl = ctl
            self.hover = False
            self._expanded = True
            self._dock_side = "right"
            self._drag_pos = None
            self._press_global = None
            self._moved_during_drag = False
            self._tuck_timer = QTimer(self)
            self._tuck_timer.setSingleShot(True)
            self._tuck_timer.setInterval(260)
            self._tuck_timer.timeout.connect(self._apply_dock_state)
            self.setAcceptDrops(True)
            self.resize(self.FULL_SIZE, self.FULL_SIZE)
            self.setAttribute(Qt.WA_TranslucentBackground)
            self.setToolTip(
                "Vitarg Drop Target\n"
                "• Drag & drop files or folders here to open the Wheel (hold Alt for Tools)\n"
                "• Click center of the Wheel to cycle Convert ↔ Tools ↔ Recipes\n"
                "• Double-click to select files · Right-click for menu"
            )
            self._restore_position()
            self.apply_dock_preference()

        def _screen_geom(self):
            scr = QGuiApplication.screenAt(self.frameGeometry().center()) or QGuiApplication.primaryScreen()
            return scr.availableGeometry() if scr else None

        def _restore_position(self):
            geom = self._screen_geom()
            saved = getattr(self.ctl.s, "drop_target_pos", None)
            if isinstance(saved, (list, tuple)) and len(saved) == 2:
                try:
                    x, y = int(saved[0]), int(saved[1])
                    if geom:
                        x = min(max(x, geom.left()), geom.right() - self.FULL_SIZE)
                        y = min(max(y, geom.top()), geom.bottom() - self.FULL_SIZE)
                    self.move(x, y)
                    return
                except (TypeError, ValueError):
                    pass
            if geom:
                self.move(geom.right() - 88, geom.bottom() - 96)

        def _save_position(self):
            if hasattr(self.ctl.s, "drop_target_pos"):
                self.ctl.s.drop_target_pos = [int(self.x()), int(self.y())]
                try:
                    self.ctl.s.save()
                except OSError:
                    pass

        def _is_docked(self) -> bool:
            return bool(getattr(self.ctl.s, "drop_target_docked", False))

        def _snap_to_nearest_edge(self):
            geom = self._screen_geom()
            if not geom:
                return
            cx = self.x() + self.width() // 2
            self._dock_side = "left" if (cx - geom.left()) < (geom.right() - cx) else "right"
            y = min(max(self.y(), geom.top()), geom.bottom() - self.FULL_SIZE)
            w = self.FULL_SIZE if self._expanded else self.SLIVER_W
            x = geom.left() if self._dock_side == "left" else (geom.right() - w + 1)
            self.setGeometry(x, y, w, self.FULL_SIZE)

        def apply_dock_preference(self):
            if self._is_docked():
                self._expanded = self.hover or self.underMouse()
                self._snap_to_nearest_edge()
            else:
                self._tuck_timer.stop()
                self._expanded = True
                geom = self._screen_geom()
                x, y = self.x(), self.y()
                if geom:
                    x = min(max(x, geom.left()), geom.right() - self.FULL_SIZE)
                    y = min(max(y, geom.top()), geom.bottom() - self.FULL_SIZE)
                self.setGeometry(x, y, self.FULL_SIZE, self.FULL_SIZE)
            self.update()

        def _apply_dock_state(self):
            if not self._is_docked() or self._drag_pos is not None:
                return
            if not self.hover and not self.underMouse():
                self._expanded = False
                self._snap_to_nearest_edge()
                self.update()

        def _expand_if_docked(self):
            self._tuck_timer.stop()
            if self._is_docked() and not self._expanded:
                self._expanded = True
                self._snap_to_nearest_edge()
                self.update()

        def enterEvent(self, e):
            self._expand_if_docked()
            super().enterEvent(e)

        def leaveEvent(self, e):
            if self._is_docked() and not self.hover and self._drag_pos is None:
                self._tuck_timer.start()
            super().leaveEvent(e)

        def paintEvent(self, e):
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing)
            if self._is_docked() and not self._expanded:
                bg = QColor(124, 58, 237, 230)
                p.setBrush(bg)
                p.setPen(QPen(QColor(255, 255, 255, 190), 1.0))
                p.drawRoundedRect(self.rect().adjusted(1, 2, -1, -2), 5, 5)
                return
            bg = QColor(40, 40, 50, 240) if self.hover else QColor(76, 29, 149, 210)
            border = QColor(138, 43, 226, 255) if self.hover else QColor(138, 43, 226, 200)
            p.setBrush(bg)
            p.setPen(QPen(border, 2.0 if self.hover else 1.2))
            p.drawRoundedRect(self.rect().adjusted(2, 2, -2, -2), 16, 16)
            p.setPen(QColor(255, 255, 255, 230))
            font = p.font()
            font.setPointSize(18)
            font.setBold(True)
            p.setFont(font)
            p.drawText(self.rect(), Qt.AlignCenter, "+")

        def dragEnterEvent(self, e):
            if e.mimeData().hasUrls():
                self.hover = True
                self._expand_if_docked()
                self.update()
                e.acceptProposedAction()

        def dragMoveEvent(self, e):
            if e.mimeData().hasUrls():
                e.acceptProposedAction()

        def dragLeaveEvent(self, e):
            self.hover = False
            self.update()
            if self._is_docked():
                self._tuck_timer.start()
            e.accept()

        def dropEvent(self, e):
            self.hover = False
            self.update()
            if self._is_docked():
                self._tuck_timer.start()
            urls = e.mimeData().urls()
            paths = [u.toLocalFile() for u in urls if u.isLocalFile() and os.path.exists(u.toLocalFile())]
            if paths:
                mods = e.modifiers()
                k_mod = _sym("keys")
                uni = k_mod.universe_for(self.ctl.s.conv_trigger, self.ctl.s.tools_trigger)
                pressed = k_mod.pressed_set(uni)
                use_tools = bool(mods & Qt.AltModifier) or k_mod.matches(pressed, self.ctl.s.tools_trigger)
                kind = "tools" if use_tools else "conv"
                # Deferred via singleShot(0) so dropEvent finishes cleanly before showing the interactive wheel
                QTimer.singleShot(0, lambda p=paths, k=kind: self.ctl.present_files(p, kind=k))
            e.acceptProposedAction()

        def _toggle_dock_from_menu(self, checked: bool):
            if hasattr(self.ctl.s, "drop_target_docked"):
                self.ctl.s.drop_target_docked = checked
                try:
                    self.ctl.s.save()
                except OSError:
                    pass
            self.apply_dock_preference()

        def mousePressEvent(self, e):
            if e.button() == Qt.LeftButton:
                self._expand_if_docked()
                gp = e.globalPosition().toPoint()
                self._press_global = gp
                self._drag_pos = gp - self.frameGeometry().topLeft()
                self._moved_during_drag = False
                e.accept()
            elif e.button() == Qt.RightButton:
                menu = QMenu(self)
                menu.addAction("🔄 Convert Files…", lambda: self.ctl.select_files_dialog(kind="conv"))
                menu.addAction("🛠️ Open Tools for Files…", lambda: self.ctl.select_files_dialog(kind="tools"))
                menu.addAction("📋 Convert Clipboard Image…", self.ctl.convert_clipboard_action)
                menu.addSeparator()
                act_dock = menu.addAction("📌 Dock to Screen Edge")
                act_dock.setCheckable(True)
                act_dock.setChecked(self._is_docked())
                act_dock.toggled.connect(self._toggle_dock_from_menu)
                menu.addAction("Settings…", self.ctl.open_settings)
                menu.addAction("Hide Drop Target", lambda: self.ctl.act_drop.setChecked(False))
                menu.exec(e.globalPosition().toPoint())

        def mouseMoveEvent(self, e):
            if self._drag_pos and (e.buttons() & Qt.LeftButton):
                gp = e.globalPosition().toPoint()
                if self._press_global and (gp - self._press_global).manhattanLength() >= 4:
                    self._moved_during_drag = True
                if self._moved_during_drag:
                    self.move(gp - self._drag_pos)
                e.accept()

        def mouseReleaseEvent(self, e):
            moved = self._moved_during_drag
            self._drag_pos = None
            self._press_global = None
            self._moved_during_drag = False
            if moved:
                if self._is_docked():
                    self._snap_to_nearest_edge()
                self._save_position()
                if self._is_docked():
                    self._tuck_timer.start()

        def mouseDoubleClickEvent(self, e):
            if e.button() == Qt.LeftButton:
                self.ctl.select_files_dialog(kind="conv")

    class _Controller:
        def __init__(self, app: QApplication, settings: Settings):
            self.app, self.s = app, settings
            self.jobs: set = set()
            self.settings_dlg = None
            self.wheel = _sym("Wheel")(settings)
            self.monitor = _sym("DragMonitor")(settings, wheel=self.wheel)
            self.monitor.trigger.connect(self.wheel.present)
            # Releasing the mouse button latches the wheel open instead of dismissing it!
            self.monitor.released.connect(self.wheel.latch_interactive)
            self.monitor.cancelled.connect(self.wheel.dismiss)
            self.wheel.chosen.connect(self.on_choice)

            self.drop_target = _sym("DropTargetWidget")(self)

            tray_cls = _sym("QSystemTrayIcon")
            self.tray = tray_cls(_sym("make_icon")(), app)
            self.tray.setToolTip("Vitarg")
            menu = QMenu()
            self.act_enabled = QAction("Active", menu, checkable=True, checked=settings.enabled)
            self.act_enabled.toggled.connect(self._toggle)
            self.info = QAction("", menu); self.info.setEnabled(False)

            self.act_select = QAction("🔄 Select Files to Convert…", menu)
            self.act_select.triggered.connect(lambda: self.select_files_dialog(kind="conv"))

            self.act_tools = QAction("🛠️ Select Files for Tools…", menu)
            self.act_tools.triggered.connect(lambda: self.select_files_dialog(kind="tools"))

            self.act_clip = QAction("📋 Convert Clipboard Image…", menu)
            self.act_clip.triggered.connect(self.convert_clipboard_action)

            self.act_drop = QAction("Floating Drop Target", menu, checkable=True)
            self.act_drop.setChecked(False)
            self.act_drop.toggled.connect(self._toggle_drop_target)

            self.act_undo = QAction("↩ Undo Last Operation", menu)
            self.act_undo.setShortcut("Ctrl+Z")
            self.act_undo.triggered.connect(self._tray_undo)
            st = QAction("Settings…", menu); st.triggered.connect(self.open_settings)
            upd = QAction("Check for Updates…", menu); upd.triggered.connect(lambda: self.check_for_updates(True))
            quit_ = QAction("Quit Vitarg", menu); quit_.triggered.connect(self.quit)
            for a in (self.info, self.act_enabled, self.act_select, self.act_tools, self.act_clip, self.act_drop, self.act_undo, st, upd):
                menu.addAction(a)
            menu.addSeparator(); menu.addAction(quit_)
            self.menu = menu
            self.tray.setContextMenu(menu)
            self.tray.activated.connect(lambda r: self.open_settings() if r == tray_cls.Trigger else None)

            if tray_cls.isSystemTrayAvailable():
                self.tray.show()
            if sys.platform != "win32":
                self.drop_target.show()
                self.act_drop.setChecked(True)

            self._ipc_pending_files: list[str] = []
            self._ipc_pending_kind: str = "conv"
            self._ipc_coalesce_timer = QTimer(self.app)
            self._ipc_coalesce_timer.setSingleShot(True)
            self._ipc_coalesce_timer.setInterval(200)
            self._ipc_coalesce_timer.timeout.connect(self._flush_ipc_open)

            server_cls = _sym("QLocalServer")
            self.ipc_server = server_cls(self.app)
            self.ipc_server.newConnection.connect(self._on_ipc_connection)
            server_name = f"vitarg-ipc-{os.getenv('USER') or os.getenv('USERNAME') or 'default'}"
            server_cls.removeServer(server_name)
            self.ipc_server.listen(server_name)

            self.refresh_info()
            self.monitor.start()
            if settings.auto_update:
                QTimer.singleShot(4000, lambda: self.check_for_updates(interactive=False))

        def _enqueue_ipc_open(self, files: list[str], kind: str = "conv"):
            seen = set(self._ipc_pending_files)
            for f in files:
                if f not in seen:
                    self._ipc_pending_files.append(f)
                    seen.add(f)
            self._ipc_pending_kind = kind
            self._ipc_coalesce_timer.start(200)

        def _flush_ipc_open(self):
            if not self._ipc_pending_files:
                return
            files = list(self._ipc_pending_files)
            kind = self._ipc_pending_kind
            self._ipc_pending_files.clear()
            self.present_files(files, kind=kind)

        def _on_ipc_connection(self):
            while self.ipc_server.hasPendingConnections():
                sock = self.ipc_server.nextPendingConnection()
                if not sock:
                    continue
                buf = bytearray()
                state = {"done": False}
                timer = QTimer(sock)
                timer.setSingleShot(True)
                timer.setInterval(500)

                def _cleanup(s=sock, t=timer, st=state):
                    if st["done"]:
                        return
                    st["done"] = True
                    t.stop()
                    try:
                        s.disconnectFromServer()
                    except Exception:
                        pass
                    s.deleteLater()

                def _process(s=sock, t=timer, st=state, b=buf):
                    if st["done"]:
                        return
                    st["done"] = True
                    t.stop()
                    try:
                        data = bytes(b).decode("utf-8", errors="ignore").strip()
                        if data:
                            payload = json.loads(data)
                            if isinstance(payload, dict):
                                action = payload.get("action")
                                kind = payload.get("kind", "conv")
                                if kind not in ("conv", "tools", "recipes"):
                                    kind = "conv"
                                if action == "open":
                                    files = payload.get("files")
                                    if isinstance(files, list):
                                        valid_files = [f for f in files if isinstance(f, str)]
                                        if valid_files:
                                            self._enqueue_ipc_open(valid_files, kind=kind)
                                elif action == "select":
                                    init_dir = payload.get("initial_dir")
                                    self.select_files_dialog(init_dir if isinstance(init_dir, str) else None, kind=kind)
                                elif action == "activate":
                                    self.open_settings()
                    except Exception:
                        pass
                    finally:
                        try:
                            s.disconnectFromServer()
                        except Exception:
                            pass
                        s.deleteLater()

                def _on_ready_read(s=sock, st=state, b=buf, proc=_process, clean=_cleanup):
                    if st["done"]:
                        return
                    chunk = bytes(s.readAll())
                    if not chunk:
                        return
                    if len(b) + len(chunk) > MAX_IPC_BYTES:
                        clean()
                        return
                    b.extend(chunk)
                    try:
                        json.loads(bytes(b).decode("utf-8"))
                    except Exception:
                        return
                    proc()

                sock.readyRead.connect(_on_ready_read)
                sock.disconnected.connect(_process)
                timer.timeout.connect(_cleanup)
                timer.start()
                if sock.bytesAvailable() > 0:
                    _on_ready_read()

        def _toggle_drop_target(self, on: bool):
            if on:
                self.drop_target.show()
                self.drop_target.raise_()
            else:
                self.drop_target.hide()

        def _get_invocation_pos(self) -> tuple[int, int]:
            screen = self.app.primaryScreen() or (self.app.screens()[0] if self.app.screens() else None)
            is_wayland = sys.platform != "win32" and (
                bool(os.environ.get("WAYLAND_DISPLAY"))
                or os.environ.get("XDG_SESSION_TYPE") == "wayland"
                or (QGuiApplication.platformName() and "wayland" in QGuiApplication.platformName().lower())
            )
            if is_wayland or screen is None:
                if screen:
                    c = screen.availableGeometry().center()
                    return c.x(), c.y()
                return 400, 300
            gx, gy = _sym("keys").cursor_pos()
            pos = QPoint(gx, gy) if (gx or gy) else QCursor.pos()
            if any(s.geometry().contains(pos) for s in self.app.screens()):
                return pos.x(), pos.y()
            if screen:
                c = screen.availableGeometry().center()
                return c.x(), c.y()
            return pos.x(), pos.y()

        def present_files(self, paths: list[str], kind: str = "conv"):
            valid = [str(Path(p)) for p in paths if os.path.exists(p)]
            if not valid:
                return
            gx, gy = self._get_invocation_pos()
            self.wheel.present(kind, valid, gx, gy, interactive=True)
            self.wheel.latch_interactive()

        def select_files_dialog(self, initial_dir: Optional[str] = None, kind: str = "conv"):
            start_dir = initial_dir if (initial_dir and os.path.isdir(initial_dir)) else ""
            title = "Select Files for Vitarg Tools" if kind == "tools" else "Select Files to Convert with Vitarg"
            files, _ = QFileDialog.getOpenFileNames(None, title, start_dir)
            if files:
                self.present_files(files, kind=kind)

        # -------------------------------------------------------------
        def refresh_info(self):
            _sym("theme").apply_appearance(self.s.appearance())
            self.info.setText(f"Convert: {label(self.s.conv_trigger)}  ·  Tools: {label(self.s.tools_trigger)}")
            self.act_enabled.blockSignals(True); self.act_enabled.setChecked(self.s.enabled); self.act_enabled.blockSignals(False)
            if hasattr(self.monitor, "sync_enabled"):
                self.monitor.sync_enabled()
            if hasattr(self, "drop_target") and self.drop_target:
                self.drop_target.apply_dock_preference()

        def _toggle(self, on):
            self.s.enabled = on
            self.s.save()
            if hasattr(self.monitor, "sync_enabled"):
                self.monitor.sync_enabled()
            elif on:
                self.monitor.start()
            else:
                self.monitor.stop()

        def open_settings(self):
            if self.settings_dlg is not None and self.settings_dlg.isVisible():
                self.settings_dlg.raise_(); self.settings_dlg.activateWindow(); return
            self.settings_dlg = _sym("SettingsDialog")(self.s, self.refresh_info)
            self.settings_dlg.show(); self.settings_dlg.raise_(); self.settings_dlg.activateWindow()

        def quit(self):
            if hasattr(self, "ipc_server"):
                self.ipc_server.close()
            self.monitor.stop()
            self.wheel.dismiss()
            self.drop_target.hide()
            jobs_snapshot = list(self.jobs)
            eng = _sym("engine")
            kill_job = getattr(eng, "kill_job_processes", None)
            for win in jobs_snapshot:
                try:
                    w = getattr(win, "worker", None)
                    if w is not None and getattr(w, "cancel", None) is not None:
                        w.cancel.set()
                    jid = getattr(win, "job_id", None)
                    if jid and callable(kill_job):
                        kill_job(jid)
                except Exception:
                    pass
            for win in jobs_snapshot:
                try:
                    if hasattr(win, "_begin_close"):
                        win._begin_close(wait_ms=0)
                    else:
                        win.close_and_release()
                except Exception:
                    pass
            upd = getattr(self, "_upd_thread", None)
            if upd is not None and upd.isRunning():
                upd.wait(1000)
            self.tray.hide()
            self.app.quit()

        def check_for_updates(self, interactive: bool = True):
            upd = getattr(self, "_upd_thread", None)
            if upd is not None and upd.isRunning():
                return
            self._upd_thread = _sym("UpdateCheckThread")(__version__, self.app, interactive=interactive)
            self._upd_thread.finished_check.connect(lambda rel, err: self._on_update_result(rel, interactive, err))
            self._upd_thread.finished.connect(self._upd_thread.deleteLater)
            self._upd_thread.start()

        def _on_update_result(self, rel: Optional[dict], interactive: bool, status_msg: str = ""):
            self._upd_thread = None
            if rel:
                dlg = _sym("UpdateDialog")(rel, __version__)
                dlg.show(); dlg.raise_(); dlg.activateWindow()
                dlg.exec()
                dlg.deleteLater()
            elif interactive:
                msg = status_msg or f"You are running the latest version of Vitarg (v{__version__})."
                QMessageBox.information(None, "Vitarg", msg)

        def _tray_undo(self):
            um = _sym("undo_manager")
            if not um.can_undo():
                QMessageBox.information(None, "Vitarg", "No recent operations to undo.")
                return
            desc = um.last_description()
            success, msg, _ = um.undo()
            if success:
                QMessageBox.information(None, "Vitarg Undo", f"Operation reverted:\n{desc}")
            else:
                QMessageBox.warning(None, "Vitarg Undo", f"Undo failed: {msg}")

        def convert_clipboard_action(self):
            qimg = QGuiApplication.clipboard().image()
            if qimg.isNull():
                QMessageBox.information(
                    None, "Vitarg Clipboard",
                    "No image found in clipboard.\n\n"
                    "Copy an image or take a screenshot first\n"
                    "(e.g. Win+Shift+S or PrtScn) and try again."
                )
                return
            dlg = _sym("ClipboardConvertDialog")(qimg, self.s)
            dlg.show(); dlg.raise_(); dlg.activateWindow()
            accepted = dlg.exec()
            saved_path = dlg.saved_path
            dlg.deleteLater()
            if accepted and saved_path:
                try:
                    if sys.platform in ("win32", "darwin"):
                        from . import undo as _undo
                        if hasattr(_undo, "reveal_in_explorer"):
                            _undo.reveal_in_explorer(saved_path)
                        elif sys.platform == "win32":
                            import subprocess
                            subprocess.Popen(["explorer", "/select,", os.path.normpath(saved_path)])
                        else:
                            import subprocess
                            subprocess.Popen(["open", str(Path(saved_path).parent)])
                    else:
                        import subprocess
                        subprocess.Popen(["xdg-open", str(Path(saved_path).parent)], env=_sym("engine").clean_subprocess_env())
                except Exception:
                    pass

        # -------------------------------------------------------------
        def on_choice(self, kind: str, ident: str, paths: list):
            paths = [str(Path(p)) for p in paths if os.path.exists(p)]
            if not paths:
                return
            custom_name = ""
            job_id = uuid.uuid4().hex[:10]
            eng = _sym("engine")
            tl = _sym("tools")

            if kind == "conv":
                src_labels = sorted({("FOLDER" if os.path.isdir(p) else (eng.fmt_of(p).upper() or "FILE")) for p in paths})
                src_fmt = "/".join(src_labels[:3]) + ("…" if len(src_labels) > 3 else "")
                title = f"Converting {src_fmt} → {ident.upper()}"

                if ident == "pdf" and len(paths) > 1 and all(os.path.isfile(p) for p in paths):
                    dlg = _sym("PdfOrganizerDialog")(paths)
                    dlg.show(); dlg.raise_(); dlg.activateWindow()
                    ok = dlg.exec()
                    if ok:
                        paths = dlg.ordered_paths()
                        custom_name = dlg.output_name()
                    dlg.deleteLater()
                    if not ok or not paths:
                        return
                    is_all_pdf = all(eng.fmt_of(p) == "pdf" for p in paths)
                    tool_to_run = "merge_pdf" if is_all_pdf else "create_pdf"
                    fn = lambda prog, cancel: tl.run_tool(tool_to_run, paths, {"custom_name": custom_name}, self.s, prog, cancel, job_id=job_id)
                    target_or_tool = "pdf"
                else:
                    params = {}
                    if getattr(self.s, "prompt_rename", True):
                        dlg = _sym("ActionConfirmDialog")(f"{src_fmt} → {ident.upper()}", paths, ident, is_conv=True, settings=self.s)
                        dlg.show(); dlg.raise_(); dlg.activateWindow()
                        ok = dlg.exec()
                        if ok:
                            params = dlg.values() if hasattr(dlg, "values") else {}
                            custom_name = params.get("custom_name", "") or dlg.output_name()
                        dlg.deleteLater()
                        if not ok:
                            return

                    fn = lambda prog, cancel: eng.convert_batch(paths, ident, self.s, prog, cancel, custom_name=custom_name, params=params, job_id=job_id)
                    target_or_tool = ident
            elif kind == "recipes":
                from . import recipes
                rec = next((r for r in recipes.all_recipes(self.s) if r.get("id") == ident), None)
                rec_name = rec["name"] if rec else ident.replace("_", " ").title()
                if getattr(self.s, "prompt_rename", True):
                    dlg = _sym("ActionConfirmDialog")(f"Recipe: {rec_name}", paths, ident, is_conv=False, settings=self.s)
                    dlg.show(); dlg.raise_(); dlg.activateWindow()
                    ok = dlg.exec()
                    if ok:
                        custom_name = dlg.output_name()
                    dlg.deleteLater()
                    if not ok:
                        return
                title = f"Recipe: {rec_name}"
                def _run_rec(prog, cancel):
                    res = recipes.run_recipe(ident, paths, self.s, prog, cancel, custom_name=custom_name, job_id=job_id)
                    if isinstance(res, tuple) and len(res) == 2:
                        return res
                    return (list(res or []), [])
                fn = _run_rec
                target_or_tool = ident
            else:
                tool = tl.BY_ID[ident]
                if tool.custom == "inspect":
                    dlg = _sym("InspectorDialog")(paths[0])
                    dlg.show(); dlg.raise_(); dlg.activateWindow()
                    dlg.exec()
                    dlg.deleteLater()
                    return
                params = {}
                if tool.custom == "crop":
                    dlg = _sym("CropDialog")(paths[0])
                    dlg.show(); dlg.raise_(); dlg.activateWindow()
                    ok = dlg.exec()
                    if ok:
                        params["box"] = dlg.box()
                    dlg.deleteLater()
                    if not ok:
                        return
                elif tool.custom == "pdf_organizer":
                    dlg = _sym("PdfOrganizerDialog")(paths)
                    dlg.show(); dlg.raise_(); dlg.activateWindow()
                    ok = dlg.exec()
                    if ok:
                        paths = dlg.ordered_paths()
                        custom_name = dlg.output_name()
                    dlg.deleteLater()
                    if not ok or not paths:
                        return
                    params["custom_name"] = custom_name
                elif tool.form:
                    dlg = _sym("FormDialog")(tool, self.s, preview_paths=paths)
                    dlg.show(); dlg.raise_(); dlg.activateWindow()
                    ok = dlg.exec()
                    if ok:
                        params = dlg.values()
                        custom_name = params.get("custom_name", "")
                    dlg.deleteLater()
                    if not ok:
                        return
                else:
                    if getattr(self.s, "prompt_rename", True):
                        dlg = _sym("ActionConfirmDialog")(tool.label.title(), paths, ident, is_conv=False)
                        dlg.show(); dlg.raise_(); dlg.activateWindow()
                        ok = dlg.exec()
                        if ok:
                            custom_name = dlg.output_name()
                            params["custom_name"] = custom_name
                        dlg.deleteLater()
                        if not ok:
                            return

                title = tool.label.title()
                fn = lambda prog, cancel: tl.run_tool(ident, paths, params, self.s, prog, cancel, job_id=job_id)
                target_or_tool = ident
            sub = Path(paths[0]).name if len(paths) == 1 else f"{len(paths)} items"
            win = _sym("JobWindow")(title, sub, fn, sources=paths, target_or_tool=target_or_tool, custom_name=custom_name, job_id=job_id)
            self.jobs.add(win)
            win.job_done.connect(lambda w: (self.jobs.discard(w), w.deleteLater()))
            win.start()

    _UI_REAL.update({
        "make_icon": _make_icon,
        "DropTargetWidget": _DropTargetWidget,
        "Controller": _Controller,
    })
    g = globals()
    for k, v in _UI_REAL.items():
        g.setdefault(k, v)


def __getattr__(name: str):
    if name in _UI_EXPORTS:
        _ensure_qt_ui()
        g = globals()
        if name not in g:
            g[name] = _UI_REAL[name]
        return g[name]
    spec = _LAZY_IMPORTS.get(name)
    if spec is not None:
        mod_path, attr = spec
        pkg = __package__ if mod_path.startswith(".") else None
        mod = importlib.import_module(mod_path, pkg)
        val = getattr(mod, attr) if attr is not None else mod
        globals()[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def selftest() -> int:
    """Used by the build script: proves the frozen bundle has its libraries and external tools."""
    from . import engine
    report = Path(tempfile.gettempdir()) / "vitarg-selftest.txt"     # windowed exe has no console
    if sys.platform != "win32":
        try:
            from . import fetcher
            fetcher.purge_windows_binaries()
        except Exception:
            pass
    missing = [t for t in ("ffmpeg", "ffprobe", "pandoc") if not engine.find_tool(t)]
    try:
        import fitz, docx, PIL, PySide6, py7zr, urllib.request  # noqa
        from . import (  # noqa: F401
            wheel, dialogs, jobs, monitor, settingsdialog, recipes, tools,
            theme, updater, inspector, keys, undo, settings, estimator,
            rename, glass, icons, geometry, cropmath,
        )
        if sys.platform == "win32":
            import win32com.client  # noqa
    except ImportError as e:
        report.write_text(f"MISSING MODULE: {e}")
        return 3
    report.write_text(f"selftest ok; missing tools: {missing or 'none'}")
    return 0 if not missing else 4


def main():
    if "--selftest" in sys.argv:
        return selftest()

    # Extract CLI arguments
    select_mode = "--select" in sys.argv
    tools_mode = "--tools" in sys.argv
    kind = "tools" if tools_mode else "conv"
    cli_files = []
    initial_dir = None
    for arg in sys.argv[1:]:
        if arg.startswith("-"):
            continue
        p = os.path.abspath(arg)
        if select_mode:
            if os.path.isdir(p) and initial_dir is None:
                initial_dir = p
        elif os.path.exists(p):
            cli_files.append(p)

    server_name = f"vitarg-ipc-{os.getenv('USER') or os.getenv('USERNAME') or 'default'}"

    # Fast-path IPC handoff via QLocalSocket WITHOUT QCoreApplication/QApplication or QtWidgets
    from PySide6.QtNetwork import QLocalSocket
    sock = QLocalSocket()
    sock.connectToServer(server_name)
    if sock.waitForConnected(200):
        if cli_files:
            msg = json.dumps({"action": "open", "files": cli_files, "kind": kind}).encode("utf-8")
        elif select_mode or initial_dir:
            msg = json.dumps({"action": "select", "initial_dir": initial_dir or "", "kind": kind}).encode("utf-8")
        else:
            msg = json.dumps({"action": "activate"}).encode("utf-8")
        sock.write(msg)
        sock.waitForBytesWritten(1000)
        sock.disconnectFromServer()
        return 0

    _ensure_qt_ui()
    from PySide6.QtCore import QLockFile, QTimer
    from PySide6.QtWidgets import QApplication, QMessageBox
    from .settings import Settings

    app = QApplication(sys.argv)
    app.setApplicationName("Vitarg")
    app.setQuitOnLastWindowClosed(False)

    user_tag = os.getenv("USER") or os.getenv("USERNAME") or (str(os.getuid()) if hasattr(os, "getuid") else "default")
    lock_name = "vitarg-win.lock" if sys.platform == "win32" else f"vitarg-{user_tag}.lock"
    lock = QLockFile(os.path.join(tempfile.gettempdir(), lock_name))
    lock.setStaleLockTime(30000)  # 30s stale lock recovery to prevent permanent lockout after crash
    if not lock.tryLock(100):
        QMessageBox.information(None, "Vitarg", "Vitarg is already running (look for its icon in the tray).")
        return 0

    first_run = not Settings.path().exists()
    settings = Settings.load()
    _sym("engine").set_cpu_mode(getattr(settings, "cpu_mode", "eco"))
    ctl = _sym("Controller")(app, settings)
    app.ctl = ctl

    def _bg_housekeeping():
        try:
            from .updater import clean_stale_temp_installers
            clean_stale_temp_installers()
        except Exception:
            pass
        try:
            _sym("undo_manager").prune_stale_backups()
        except Exception:
            pass
        if getattr(settings, "context_menu", True):
            try:
                from .settings import set_context_menu
                set_context_menu(True)
            except Exception:
                pass
        if sys.platform != "win32":
            try:
                from . import fetcher
                fetcher.purge_windows_binaries()
                # Proactively ensure native Linux tools are ready in background if missing from system PATH
                eng = _sym("engine")
                for tool_name in ("ffmpeg", "ffprobe", "pandoc"):
                    if not eng.find_tool(tool_name):
                        fetcher.ensure_linux_tool(tool_name)
            except Exception:
                pass

    threading.Thread(target=_bg_housekeeping, daemon=True).start()

    if first_run:
        settings.save()
        try:
            from .settings import create_desktop_shortcut
            create_desktop_shortcut()
        except Exception:
            pass
        QTimer.singleShot(600, ctl.open_settings)       # first run: show where the triggers are configured

    if cli_files:
        QTimer.singleShot(250, lambda: ctl.present_files(cli_files, kind=kind))
    elif select_mode or initial_dir:
        QTimer.singleShot(250, lambda: ctl.select_files_dialog(initial_dir, kind=kind))

    return app.exec()
