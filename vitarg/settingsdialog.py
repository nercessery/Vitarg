"""Settings window: customizable triggers (with live test, recording, conflict detection, reset) + options."""
import sys
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QCheckBox, QComboBox, QFileDialog, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QListWidget,
                               QListWidgetItem, QPushButton, QRadioButton, QSpinBox, QTabWidget, QSlider, QVBoxLayout, QWidget,
                               QGridLayout, QButtonGroup, QColorDialog, QMessageBox)

from . import keys, settings as S, theme, __version__
from .theme import Panel
from .updater import UpdateDialog, UpdateCheckThread


_QT_KEY_TO_VK: dict[int, int] = {
    Qt.Key_Shift: 0x10,
    Qt.Key_Control: 0x11,
    Qt.Key_Alt: 0x12,
    Qt.Key_AltGr: 0x12,
    Qt.Key_Meta: 0x5B,
    Qt.Key_Super_L: 0x5B,
    Qt.Key_Super_R: 0x5C,
    Qt.Key_Space: 0x20,
    Qt.Key_CapsLock: 0x14,
}
for _c in range(ord("A"), ord("Z") + 1):
    _QT_KEY_TO_VK[_c] = _c
for _i in range(1, 13):
    _QT_KEY_TO_VK[getattr(Qt, f"Key_F{_i}")] = 0x6F + _i


class TriggerEditor(QGroupBox):
    def __init__(self, title, current, on_change):
        super().__init__(title)
        self.on_change = on_change
        lay = QVBoxLayout(self)
        row = QHBoxLayout()
        self.mods = {}
        for m in S.MODIFIERS:
            cb = QCheckBox(m.capitalize())
            cb.setChecked(m in current)
            cb.toggled.connect(lambda _=False: on_change())
            self.mods[m] = cb
            row.addWidget(cb)
        row.addWidget(QLabel("+"))
        self.extra = QComboBox()
        self.extra.addItem("(no extra key)", "")
        for k in S.EXTRA_KEYS:
            self.extra.addItem(k.capitalize() if len(k) > 1 and k not in S.FKEYS else k, k)
        ex = next((k for k in current if k in S.EXTRA_KEYS), "")
        self.extra.setCurrentIndex(max(0, self.extra.findData(ex)))
        self.extra.currentIndexChanged.connect(lambda _=0: on_change())
        row.addWidget(self.extra)
        lay.addLayout(row)
        r2 = QHBoxLayout()
        self.rec = QPushButton("Record…")
        self.rec.setToolTip("Click, then press and release the key combination you want")
        self.rec.clicked.connect(self._start_rec)
        self.status = QLabel("")
        self.status.setObjectName("hint")
        r2.addWidget(self.rec); r2.addWidget(self.status, 1)
        lay.addLayout(r2)
        self.recording = False
        self.seen: set = set()

    def keys(self):
        k = [m for m, cb in self.mods.items() if cb.isChecked()]
        if self.extra.currentData():
            k.append(self.extra.currentData())
        return S.normalize(k)

    def set_keys(self, ks):
        ks = S.normalize(ks)
        for m, cb in self.mods.items():
            cb.blockSignals(True); cb.setChecked(m in ks); cb.blockSignals(False)
        ex = next((k for k in ks if k in S.EXTRA_KEYS), "")
        self.extra.blockSignals(True); self.extra.setCurrentIndex(max(0, self.extra.findData(ex))); self.extra.blockSignals(False)
        self.on_change()

    def _start_rec(self):
        keys.clear_qt_key_states()
        self.recording, self.seen = True, set()
        self.rec.setText("Press keys…")

    def feed(self, pressed: set):
        """Called by the dialog timer with currently pressed key names (all tracked keys)."""
        if self.recording:
            if pressed:
                self.seen |= pressed
            elif self.seen:
                extras = [k for k in S.normalize(self.seen) if k in S.EXTRA_KEYS][:1]
                self.set_keys([k for k in self.seen if k in S.MODIFIERS] + extras)
                self.recording = False
                self.rec.setText("Record…")
            return
        mine = set(self.keys())
        tracked = pressed & (mine | set(S.MODIFIERS))          # same rule the drag monitor uses
        self.status.setText("✔ detected" if mine and tracked == mine else "")


class SettingsDialog(Panel):
    def __init__(self, settings: S.Settings, on_saved, parent=None):
        super().__init__("Vitarg Settings", 560, parent)
        self.s, self.on_saved = settings, on_saved
        self.setFocusPolicy(Qt.StrongFocus)
        tabs = QTabWidget()
        self.tabs = tabs
        # ---------------- triggers
        t = QWidget(); tl = QVBoxLayout(t)
        self.conv = TriggerEditor("Conversion wheel — hold while dragging a file", settings.conv_trigger, self._validate)
        self.tools = TriggerEditor("Tools wheel — hold while dragging a file", settings.tools_trigger, self._validate)
        self.msg = QLabel(""); self.msg.setWordWrap(True); self.msg.setTextFormat(Qt.RichText)
        reset = QPushButton("Reset triggers to defaults (Shift / Alt + Shift)")
        reset.clicked.connect(lambda: (self.conv.set_keys(S.DEFAULT_CONV), self.tools.set_keys(S.DEFAULT_TOOLS)))
        for w in (self.conv, self.tools, self.msg, reset):
            tl.addWidget(w)
        tl.addStretch(1)
        tabs.addTab(t, "Triggers")
        # ---------------- output
        o = QWidget(); ol = QVBoxLayout(o)
        self.r_src = QRadioButton("Save next to the original file")
        self.r_dir = QRadioButton("Save to this folder:")
        (self.r_dir if settings.output_mode == "folder" else self.r_src).setChecked(True)
        self.folder = QLineEdit(settings.output_folder)
        br = QPushButton("Browse…"); br.clicked.connect(self._browse)
        fr = QHBoxLayout(); fr.addWidget(self.folder, 1); fr.addWidget(br)
        self.over = QComboBox(); self.over.addItem("Never overwrite (cat 2.jpg, cat 3.jpg …)", "never"); self.over.addItem("Overwrite existing files", "overwrite")
        self.over.setCurrentIndex(self.over.findData(settings.overwrite))
        for w in (self.r_src, self.r_dir):
            ol.addWidget(w)
        ol.addLayout(fr); ol.addWidget(QLabel("If the destination file already exists:")); ol.addWidget(self.over); ol.addStretch(1)
        tabs.addTab(o, "Output")
        # ---------------- formats
        f = QWidget(); fl = QGridLayout(f)
        def spin(lo, hi, v):
            sp = QSpinBox(); sp.setRange(lo, hi); sp.setValue(v); return sp
        self.jq, self.wq, self.crf, self.abr = spin(30, 100, settings.jpg_quality), spin(30, 100, settings.webp_quality), spin(0, 40, settings.video_crf), spin(64, 320, settings.audio_bitrate_k)
        self.preset = QComboBox(); self.preset.addItems(["Balanced", "Strong"]); self.preset.setCurrentText(settings.compress_preset)
        self.cpu_mode = QComboBox(); self.cpu_mode.addItems(["Eco Mode (Quiet / Low Resource)", "Full Speed (Max Performance)"])
        self.cpu_mode.setCurrentIndex(0 if getattr(settings, "cpu_mode", "eco") == "eco" else 1)
        self.hw_accel = QCheckBox("Use GPU hardware acceleration for video when available")
        self.hw_accel.setChecked(bool(getattr(settings, "hw_accel", True)))
        for i, (lab, w) in enumerate((("JPG quality", self.jq), ("WebP quality", self.wq), ("Video quality (CRF, lower = better)", self.crf),
                                       ("AAC audio bitrate (kbps)", self.abr), ("Default compression preset", self.preset),
                                       ("CPU throttling mode", self.cpu_mode))):
            fl.addWidget(QLabel(lab), i, 0); fl.addWidget(w, i, 1)
        fl.addWidget(self.hw_accel, 6, 0, 1, 2)
        fl.setRowStretch(7, 1)
        tabs.addTab(f, "Formats")
        # ---------------- general
        g = QWidget(); gl = QVBoxLayout(g)
        self.enabled = QCheckBox("Vitarg is active (watch for drags)"); self.enabled.setChecked(settings.enabled)
        self.prompt_rename = QCheckBox("Prompt to edit file name before converting"); self.prompt_rename.setChecked(settings.prompt_rename)
        self.sound = QCheckBox("Play a sound when a wheel option is highlighted"); self.sound.setChecked(settings.sound)
        self.drop_target_docked = QCheckBox("Dock floating drop target to screen edge")
        self.drop_target_docked.setChecked(bool(getattr(settings, "drop_target_docked", False)))
        os_label = "Windows" if sys.platform == "win32" else "Linux"
        self.login = QCheckBox(f"Start Vitarg when I sign in to {os_label}"); self.login.setChecked(settings.launch_at_login)
        self.context_menu = QCheckBox("Add 'Convert with Vitarg' to context menu (right-click in file manager)"); self.context_menu.setChecked(settings.context_menu)
        self.auto_upd = QCheckBox("Automatically check for updates from GitHub"); self.auto_upd.setChecked(settings.auto_update)
        self.opacity = QSlider(Qt.Horizontal); self.opacity.setRange(30, 100); self.opacity.setValue(settings.opacity)
        self.btn_shortcut = QPushButton("Create Desktop Shortcut")
        self.btn_shortcut.clicked.connect(self._create_desktop_shortcut)
        self.btn_update = QPushButton(f"Check for Updates (v{__version__})")
        self.btn_update.clicked.connect(self._check_updates)
        self.lbl_update_status = QLabel("")
        self.lbl_update_status.setObjectName("hint")
        self.btn_undo = QPushButton("↩ Undo Last Operation")
        self.btn_undo.setStyleSheet("background: rgba(239, 68, 68, 0.2); border: 1px solid rgba(239, 68, 68, 0.5); color: #FCA5A5; font-weight: bold;")
        self.btn_undo.clicked.connect(self._do_undo)
        for w in (self.enabled, self.prompt_rename, self.sound, self.drop_target_docked, self.login, self.context_menu, self.auto_upd, self.btn_shortcut, self.btn_undo, self.btn_update, self.lbl_update_status,
                  QLabel("Glass opacity (left = more see-through, applies instantly)"), self.opacity):
            gl.addWidget(w)
        gl.addStretch(1)
        tabs.addTab(g, "General")
        tabs.addTab(self._build_appearance_tab(), "Appearance")
        tabs.addTab(self._build_recipes_tab(), "Recipes")
        self.opacity.valueChanged.connect(lambda v: self._appearance_edited(opacity=v))
        self.body.addWidget(tabs)
        row = QHBoxLayout()
        ra = QPushButton("Reset all"); ra.clicked.connect(self._reset_all)
        cancel = QPushButton("Close"); cancel.clicked.connect(self.reject)
        self.save_btn = QPushButton("Save"); self.save_btn.setObjectName("primary"); self.save_btn.clicked.connect(self._save)
        row.addWidget(ra); row.addStretch(1); row.addWidget(cancel); row.addWidget(self.save_btn)
        self.body.addLayout(row)
        self.timer = QTimer(self); self.timer.timeout.connect(self._poll)
        self._autosave = QTimer(self); self._autosave.setSingleShot(True); self._autosave.setInterval(400)
        self._autosave.timeout.connect(self._flush_appearance)
        self._validate()

    def keyPressEvent(self, e):
        if not e.isAutoRepeat():
            vk = _QT_KEY_TO_VK.get(e.key())
            if vk:
                keys.set_qt_key_state(vk, True)
        super().keyPressEvent(e)

    def keyReleaseEvent(self, e):
        if not e.isAutoRepeat():
            vk = _QT_KEY_TO_VK.get(e.key())
            if vk:
                keys.set_qt_key_state(vk, False)
        super().keyReleaseEvent(e)

    def showEvent(self, e):
        super().showEvent(e)
        if not self.timer.isActive():
            self.timer.start(30)

    def hideEvent(self, e):
        if self.timer.isActive():
            self.timer.stop()
        if self._autosave.isActive():
            self._autosave.stop()
            self._flush_appearance()
        keys.clear_qt_key_states()
        super().hideEvent(e)

    # ---------------- appearance (live, no Save needed) -----------------
    def _build_appearance_tab(self):
        s = self.s
        w = QWidget(); lay = QVBoxLayout(w)
        lay.addWidget(QLabel("Changes apply instantly and are remembered automatically."))
        grid = QGridLayout()
        self.ap_opacity = QSlider(Qt.Horizontal); self.ap_opacity.setRange(30, 100); self.ap_opacity.setValue(s.opacity)
        self.ap_opacity_lbl = QLabel(f"{s.opacity}%")
        self.ap_radius = QSlider(Qt.Horizontal); self.ap_radius.setRange(8, 40); self.ap_radius.setValue(s.radius)
        self.ap_radius_lbl = QLabel(f"{s.radius}px")
        self.ap_opacity.valueChanged.connect(lambda v: self._appearance_edited(opacity=v))
        self.ap_radius.valueChanged.connect(lambda v: self._appearance_edited(radius=v))
        grid.addWidget(QLabel("Opacity"), 0, 0); grid.addWidget(self.ap_opacity, 0, 1); grid.addWidget(self.ap_opacity_lbl, 0, 2)
        grid.addWidget(QLabel("Corner radius"), 1, 0); grid.addWidget(self.ap_radius, 1, 1); grid.addWidget(self.ap_radius_lbl, 1, 2)
        self.color_btns = {}
        for row, (key, text) in enumerate((("tint", "Glass tint"), ("highlight", "Highlight (hovered petal)"),
                                           ("text_color", "Text colour")), start=2):
            b = QPushButton(); b.setFixedHeight(30)
            b.clicked.connect(lambda _=False, k=key: self._pick_color(k))
            self.color_btns[key] = b
            grid.addWidget(QLabel(text), row, 0); grid.addWidget(b, row, 1, 1, 2)
        grid.setColumnStretch(1, 1)
        lay.addLayout(grid)
        rs = QPushButton("Reset look to default"); rs.clicked.connect(self._reset_look)
        lay.addWidget(rs)
        box = QGroupBox("Saved looks"); bl = QVBoxLayout(box)
        self.slot_rows = []
        for i in range(3):
            r = QHBoxLayout()
            tag = QLabel(f"{i + 1}"); tag.setFixedWidth(18)
            name = QLineEdit(); name.setPlaceholderText(f"Look {i + 1}")
            name.setText((s.appearance_slots[i] or {}).get("name", ""))
            sv = QPushButton("Save here"); sv.clicked.connect(lambda _=False, k=i: self._slot_save(k))
            ld = QPushButton("Load"); ld.clicked.connect(lambda _=False, k=i: self._slot_load(k))
            for x in (tag, name, sv, ld):
                r.addWidget(x) if x is not name else r.addWidget(x, 1)
            bl.addLayout(r)
            self.slot_rows.append((tag, name, sv, ld))
        lay.addWidget(box); lay.addStretch(1)
        self._sync_appearance_controls()
        return w

    def _sync_appearance_controls(self):
        s = self.s
        for sl, lbl, v in ((self.ap_opacity, self.ap_opacity_lbl, s.opacity), (self.opacity, None, s.opacity),
                           (self.ap_radius, self.ap_radius_lbl, s.radius)):
            sl.blockSignals(True); sl.setValue(v); sl.blockSignals(False)
        self.ap_opacity_lbl.setText(f"{s.opacity}%"); self.ap_radius_lbl.setText(f"{s.radius}px")
        for key, b in self.color_btns.items():
            c = QColor(getattr(s, key))
            fg = "#000" if c.lightnessF() > 0.5 else "#fff"
            cname = c.name().upper()
            if b.text() != cname:
                b.setText(cname)
            s_key = (c.name(), fg)
            if getattr(b, "_applied_color_key", None) != s_key:
                b._applied_color_key = s_key
                b.setStyleSheet(f"QPushButton{{background:{c.name()};color:{fg};border:1px solid rgba(0,0,0,60);border-radius:8px;}}")
        for i, (tag, name, sv, ld) in enumerate(self.slot_rows):
            filled = bool(s.appearance_slots[i])
            ld.setEnabled(filled)
            tag.setText("●" if s.active_slot == i else f"{i + 1}")
            tag.setToolTip("Currently active look" if s.active_slot == i else "")

    def _appearance_edited(self, **kw):
        self.s.set_appearance(kw)
        self._apply_appearance()

    def _apply_appearance(self):
        theme.apply_appearance(self.s.appearance())
        self._sync_appearance_controls()
        self._autosave.start()

    def _flush_appearance(self):
        try:
            self.s.save()
        except OSError:
            pass
        self.on_saved()

    def _pick_color(self, key):
        original = getattr(self.s, key)
        dlg = QColorDialog(QColor(original), self)
        dlg.setOption(QColorDialog.DontUseNativeDialog, True)
        dlg.setWindowTitle("Choose colour")
        dlg.currentColorChanged.connect(lambda c: self._appearance_edited(**{key: c.name().upper()}))
        dlg.rejected.connect(lambda: self._appearance_edited(**{key: original}))
        dlg.open()
        self._color_dlg = dlg

    def _reset_look(self):
        self.s.reset_appearance(); self.s.active_slot = -1
        self._apply_appearance()

    def _slot_save(self, i):
        name = self.slot_rows[i][1].text().strip() or f"Look {i + 1}"
        self.s.appearance_slots[i] = {"name": name, **self.s.appearance()}
        self.s.active_slot = i
        self._sync_appearance_controls()
        self._flush_appearance()

    def _slot_load(self, i):
        slot = self.s.appearance_slots[i]
        if not slot:
            return
        self.s.set_appearance(slot); self.s.active_slot = i
        self._apply_appearance()

    # ---------------- recipes (one-drop chains) -------------------------
    _STEP_OPTIONS = (
        ("(none)", None),
        ("Strip Metadata", {"kind": "tool", "id": "metadata", "params": {}}),
        ("Resize 1920px", {"kind": "tool", "id": "resize", "params": {"mode": "Dimensions", "width": 1920, "height": 1920}}),
        ("Compress (Balanced)", {"kind": "tool", "id": "compress", "params": {"preset": "Balanced"}}),
        ("Compress (Strong)", {"kind": "tool", "id": "compress", "params": {"preset": "Strong"}}),
        ("Normalize Audio", {"kind": "tool", "id": "normalize", "params": {}}),
    )

    def _build_recipes_tab(self):
        w = QWidget(); lay = QVBoxLayout(w)
        lay.addWidget(QLabel("One-drop multi-step chains (click Wheel center or press Tab to reach Recipes)."))
        self.rec_list = QListWidget()
        self.rec_list.setMinimumHeight(130)
        self.rec_list.currentRowChanged.connect(self._on_recipe_selected)
        lay.addWidget(self.rec_list)

        del_row = QHBoxLayout()
        self.btn_del_recipe = QPushButton("Delete Selected Custom Recipe")
        self.btn_del_recipe.setEnabled(False)
        self.btn_del_recipe.clicked.connect(self._delete_recipe)
        del_row.addStretch(1); del_row.addWidget(self.btn_del_recipe)
        lay.addLayout(del_row)

        box = QGroupBox("Create Custom Recipe"); gl = QGridLayout(box)
        self.rec_name = QLineEdit(); self.rec_name.setPlaceholderText("e.g. Blog Photo")
        self.rec_family = QComboBox(); self.rec_family.addItems(["image", "video", "audio", "pdf", "any"])
        self.rec_step1 = QComboBox()
        self.rec_step2 = QComboBox()
        for lbl, data in self._STEP_OPTIONS:
            self.rec_step1.addItem(lbl, data)
            self.rec_step2.addItem(lbl, data)
        self.rec_step1.setCurrentIndex(1)
        self.rec_conv = QComboBox()
        self.rec_conv.addItem("(keep format)", "")
        for fmt in ("webp", "jpg", "png", "mp4", "mp3", "pdf", "zip"):
            self.rec_conv.addItem(fmt.upper(), fmt)
        gl.addWidget(QLabel("Name"), 0, 0); gl.addWidget(self.rec_name, 0, 1)
        gl.addWidget(QLabel("File type"), 1, 0); gl.addWidget(self.rec_family, 1, 1)
        gl.addWidget(QLabel("Step 1"), 2, 0); gl.addWidget(self.rec_step1, 2, 1)
        gl.addWidget(QLabel("Step 2"), 3, 0); gl.addWidget(self.rec_step2, 3, 1)
        gl.addWidget(QLabel("Final format"), 4, 0); gl.addWidget(self.rec_conv, 4, 1)
        add_btn = QPushButton("Add Custom Recipe"); add_btn.setObjectName("primary")
        add_btn.clicked.connect(self._add_recipe)
        gl.addWidget(add_btn, 5, 0, 1, 2)
        lay.addWidget(box)
        lay.addStretch(1)
        self._refresh_recipes_list()
        return w

    def _refresh_recipes_list(self):
        self.rec_list.clear()
        try:
            from . import recipes
            items = recipes.all_recipes(self.s)
        except Exception:
            items = list(getattr(self.s, "recipes", []) or [])
        for r in items:
            tag = "Built-in" if r.get("builtin") else "Custom"
            fams = "/".join(r.get("families") or ["any"])
            steps_desc = " → ".join(
                (st.get("target", "").upper() if st.get("kind") == "conv" else st.get("id", ""))
                for st in (r.get("steps") or [])
            )
            li = QListWidgetItem(f"{r.get('name', r.get('id'))}  [{tag} · {fams}]  ({steps_desc})")
            li.setData(Qt.UserRole, r)
            self.rec_list.addItem(li)
        self._on_recipe_selected(self.rec_list.currentRow())

    def _on_recipe_selected(self, row: int):
        item = self.rec_list.item(row) if row >= 0 else None
        rec = item.data(Qt.UserRole) if item else None
        self.btn_del_recipe.setEnabled(bool(rec and not rec.get("builtin")))

    def _add_recipe(self):
        name = self.rec_name.text().strip()
        if not name:
            QMessageBox.information(self, "Vitarg Recipes", "Please enter a name for the custom recipe.")
            return
        steps = []
        for cb in (self.rec_step1, self.rec_step2):
            st = cb.currentData()
            if st:
                steps.append(dict(st))
        conv_fmt = self.rec_conv.currentData()
        if conv_fmt:
            steps.append({"kind": "conv", "target": conv_fmt})
        if not steps:
            QMessageBox.information(self, "Vitarg Recipes", "Please select at least one step or final format.")
            return
        fam = self.rec_family.currentText()
        rec_id = "custom_" + "".join(c if c.isalnum() else "_" for c in name.lower()).strip("_")
        if not rec_id or rec_id == "custom_":
            rec_id = f"custom_{len(getattr(self.s, 'recipes', []) or []) + 1}"
        rec = {
            "id": rec_id,
            "name": name,
            "icon": "compress",
            "families": [] if fam == "any" else [fam],
            "steps": steps,
            "builtin": False,
        }
        try:
            from . import recipes
            if hasattr(recipes, "save_custom_recipe"):
                recipes.save_custom_recipe(self.s, rec)
            else:
                cur = [r for r in (getattr(self.s, "recipes", []) or []) if r.get("id") != rec_id]
                cur.append(rec)
                self.s.recipes = cur
                self.s.save()
        except Exception:
            cur = [r for r in (getattr(self.s, "recipes", []) or []) if r.get("id") != rec_id]
            cur.append(rec)
            self.s.recipes = cur
            try:
                self.s.save()
            except OSError:
                pass
        self.rec_name.clear()
        self._refresh_recipes_list()

    def _delete_recipe(self):
        item = self.rec_list.currentItem()
        if not item:
            return
        rec = item.data(Qt.UserRole)
        if not rec or rec.get("builtin"):
            return
        rec_id = rec.get("id")
        try:
            from . import recipes
            if hasattr(recipes, "delete_custom_recipe"):
                recipes.delete_custom_recipe(self.s, rec_id)
            else:
                self.s.recipes = [r for r in (getattr(self.s, "recipes", []) or []) if r.get("id") != rec_id]
                self.s.save()
        except Exception:
            self.s.recipes = [r for r in (getattr(self.s, "recipes", []) or []) if r.get("id") != rec_id]
            try:
                self.s.save()
            except OSError:
                pass
        self._refresh_recipes_list()

    def _browse(self):
        d = QFileDialog.getExistingDirectory(self, "Output folder", self.folder.text())
        if d:
            self.folder.setText(d); self.r_dir.setChecked(True)

    def _poll(self):
        if not self.isVisible():
            return
        if self.tabs.currentIndex() != 0 and not (self.conv.recording or self.tools.recording):
            return
        pressed = keys.pressed_set(set(S.VK))
        for ed in (self.conv, self.tools):
            ed.feed(pressed)

    def _validate(self):
        errs, warns = S.validate(self.conv.keys(), self.tools.keys())
        html = "".join(f"<div style='color:#a40000'>⛔ {e}</div>" for e in errs)
        html += "".join(f"<div style='color:#6b4a00'>⚠ {w}</div>" for w in warns)
        if not errs:
            html = f"<div style='color:#1b5e20'>✔ Conversion: <b>{S.label(self.conv.keys())}</b> &nbsp; Tools: <b>{S.label(self.tools.keys())}</b></div>" + html
        self.msg.setText(html)
        self.save_btn.setEnabled(not errs)

    def _create_desktop_shortcut(self):
        ok = S.create_desktop_shortcut()
        if ok:
            self.btn_shortcut.setText("Desktop Shortcut Created ✓")
            QTimer.singleShot(1500, self, lambda: self.btn_shortcut.setText("Create Desktop Shortcut"))

    def _do_undo(self):
        from .undo import undo_manager
        if not undo_manager.can_undo():
            QMessageBox.information(self, "Vitarg", "No recent operations to undo.")
            return
        desc = undo_manager.last_description()
        success, msg, _ = undo_manager.undo()
        if success:
            QMessageBox.information(self, "Vitarg Undo", f"Operation reverted:\n{desc}")
        else:
            QMessageBox.warning(self, "Vitarg Undo", f"Undo failed: {msg}")

    def _check_updates(self):
        prev = getattr(self, "_check_thread", None)
        if prev is not None and prev.isRunning():
            return
        self.btn_update.setEnabled(False)
        self.lbl_update_status.setText("Checking GitHub for updates...")
        self.lbl_update_status.setStyleSheet("color: #7C3AED;")
        self._check_thread = UpdateCheckThread(__version__, self, interactive=True)
        self._check_thread.finished_check.connect(self._on_update_result)
        self._check_thread.finished.connect(self._check_thread.deleteLater)
        self._check_thread.start()

    def _on_update_result(self, rel, status_msg=""):
        self._check_thread = None
        self.btn_update.setEnabled(True)
        if rel:
            self.lbl_update_status.setText(f"Update available: {rel['version']}!")
            self.lbl_update_status.setStyleSheet("color: #34D399; font-weight: bold;")
            dlg = UpdateDialog(rel, __version__, self)
            dlg.exec()
            dlg.deleteLater()
        else:
            self.lbl_update_status.setText(f"{status_msg} (Current: v{__version__})")
            self.lbl_update_status.setStyleSheet("color: #A0A0AB;")

    def _reset_all(self):
        d = S.Settings()
        self.conv.set_keys(d.conv_trigger); self.tools.set_keys(d.tools_trigger)
        self.r_src.setChecked(True); self.folder.setText(""); self.over.setCurrentIndex(0)
        self.jq.setValue(d.jpg_quality); self.wq.setValue(d.webp_quality); self.crf.setValue(d.video_crf); self.abr.setValue(d.audio_bitrate_k)
        self.preset.setCurrentText(d.compress_preset); self.enabled.setChecked(True); self.prompt_rename.setChecked(True); self.sound.setChecked(True); self.login.setChecked(False)
        self.cpu_mode.setCurrentIndex(0)
        self.hw_accel.setChecked(True)
        self.drop_target_docked.setChecked(False)
        self.context_menu.setChecked(False)
        self.auto_upd.setChecked(True)
        self.s.reset_appearance(); self._apply_appearance()

    def _save(self):
        s = self.s
        s.conv_trigger, s.tools_trigger = self.conv.keys(), self.tools.keys()
        s.output_mode = "folder" if self.r_dir.isChecked() and self.folder.text().strip() else "source"
        s.output_folder = self.folder.text().strip()
        s.overwrite = self.over.currentData()
        s.jpg_quality, s.webp_quality, s.video_crf, s.audio_bitrate_k = self.jq.value(), self.wq.value(), self.crf.value(), self.abr.value()
        s.compress_preset, s.enabled, s.prompt_rename, s.sound = self.preset.currentText(), self.enabled.isChecked(), self.prompt_rename.isChecked(), self.sound.isChecked()
        s.cpu_mode = "eco" if self.cpu_mode.currentIndex() == 0 else "full"
        if hasattr(s, "hw_accel"):
            s.hw_accel = self.hw_accel.isChecked()
        if hasattr(s, "drop_target_docked"):
            s.drop_target_docked = self.drop_target_docked.isChecked()
        from . import engine
        engine.set_cpu_mode(s.cpu_mode)
        s.auto_update = self.auto_upd.isChecked()
        if s.launch_at_login != self.login.isChecked():
            s.launch_at_login = self.login.isChecked()
            try:
                S.set_launch_at_login(s.launch_at_login)
            except OSError:
                pass
        if s.context_menu != self.context_menu.isChecked():
            s.context_menu = self.context_menu.isChecked()
            try:
                S.set_context_menu(s.context_menu)
            except Exception:
                pass
        s.save()
        self.on_saved()
        self.save_btn.setText("Saved ✓")                      # stay open: closing is what threw focus to another window
        QTimer.singleShot(1200, self, lambda: self.save_btn.setText("Save"))
