"""Models → Sampling defaults: one matrix for the proxy-applied request fields.

Rows are the sampling settings, columns are Global (`llamacpp.inference.<k>`)
plus one per model (`llamacpp.models.<m>.inference_defaults.<k>`). Same frozen
key column / frozen header / inherit-vs-override look as Proxy → Behavior
(tray/qt_proxy_matrix.py), whose small helpers this reuses.

Inherit semantics mirror `llamacpp/config.py::inference_for` exactly:

  * Global = `_INFERENCE_DEFAULTS` deep-merged with `llamacpp.inference` — an
    absent global key shows the code default.
  * A model overrides when the key is PRESENT in its `inference_defaults`
    (any value, None included: `_deep_merge` copies it). Absent = Global.
  * Legacy: `context_overflow` / `drop_prior_thinking` written directly on the
    model (not under inference_defaults) also override — `inference_for` lifts
    them. Shown as overridden; editing writes `inference_defaults.<k>`, and
    "inherit" removes both spellings.
  * Request body > model > Global happens in the proxy; nothing here changes it.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFrame,
    QGraphicsOpacityEffect, QHBoxLayout, QLabel, QMenu, QPlainTextEdit,
    QPushButton, QScrollArea, QSpinBox, QToolButton, QVBoxLayout, QWidget,
)

from tray.qt_helpers import get_path, patch_settings, read_settings, remove_path, settings_bus
from tray.qt_proxy_matrix import (
    _MONO, _OVR_BG, _ROW_A, _ROW_B, _dialog_style, _elide, _label, _no_wheel,
)
from tray.qt_theme import ACCENT, BG_ELEV, BORDER, BORDER_SOFT, FG, FG_DIM, FG_MUTE
from tray.qt_widgets import Toggle, WrapLabel

KEY_W = 260
COL_W = 190
HEAD_H = 48
ROW_H = 40
MAX_BODY_H = 470
_SB = 14


@dataclass
class _Row:
    key: str
    label: str
    kind: str                 # float | int | maxtok | list | enum | bool
    help: str
    lo: float = 0.0
    hi: float = 1.0
    step: float = 0.01
    dec: int = 2
    options: tuple = ()


_OVERFLOW = (("Truncate middle", "truncate_middle"), ("Truncate left", "truncate_left"),
             ("Truncate right", "truncate_right"), ("Error", "error"))

ROWS: list[_Row] = [
    _Row("temperature", "Temperature", "float", "Sampling temperature.", 0.0, 2.0, 0.05, 2),
    _Row("top_p", "Top-P", "float", "Nucleus sampling cut-off.", 0.0, 1.0, 0.01, 2),
    _Row("top_k", "Top-K", "int", "Keep only the K most likely tokens. 0 = off.", 0, 1000, 1, 0),
    _Row("min_p", "Min-P", "float", "Drop tokens below this share of the top token's probability.", 0.0, 1.0, 0.01, 2),
    _Row("repeat_penalty", "Repeat Penalty", "float", "Penalise repeated tokens. 1.0 = off.", 0.5, 2.0, 0.01, 2),
    _Row("presence_penalty", "Presence Penalty", "float", "Penalise any token already present. 0 = off.", 0.0, 2.0, 0.05, 2),
    _Row("frequency_penalty", "Frequency Penalty", "float", "Penalise tokens by how often they appeared. 0 = off.", 0.0, 2.0, 0.05, 2),
    _Row("max_tokens", "Max Tokens", "maxtok",
         "Hard cap on generated tokens, applied when the request asks for more (or none). "
         "'no cap' = not sent (unset / null).", -1, 1048576, 256, 0),
    _Row("stop", "Stop Strings", "list", "Generation halts when any of these appears."),
    _Row("context_overflow", "Context Overflow", "enum",
         "What the proxy does when the prompt is longer than the context: drop whole messages from the "
         "middle / oldest / newest end, or forward it and let llama.cpp reject it. Truncate middle keeps "
         "the head byte-identical, so the prefix cache survives.", options=_OVERFLOW),
    _Row("drop_prior_thinking", "Drop Prior-Turn Thinking", "bool",
         "Layer 1 of prior reasoning. On: strip thinking blocks from earlier assistant turns before the "
         "request leaves the proxy (llama.cpp never sees them). Off: keep them, re-injected as "
         "<think>…</think>, for models that need earlier reasoning (and unlocks the model's Preserve "
         "Reasoning)."),
]
ROW_BY_KEY = {r.key: r for r in ROWS}
_LEGACY = ("context_overflow", "drop_prior_thinking")   # read off the model itself too


def _code_defaults() -> dict:
    try:
        from llamacpp import config as lcfg
        return copy.deepcopy(lcfg._INFERENCE_DEFAULTS)
    except Exception:
        return {}


def _models(snap: dict) -> list[str]:
    m = get_path(snap, "llamacpp.models", {}) or {}
    return list(m) if isinstance(m, dict) else []


def _ek(name: str) -> str:
    return name.replace(".", r"\.")


def global_value(snap: dict, key: str) -> Any:
    g = get_path(snap, "llamacpp.inference", {}) or {}
    if isinstance(g, dict) and key in g:
        return g[key]
    return _code_defaults().get(key)


def effective(snap: dict, col: str | None, key: str) -> tuple[Any, bool]:
    """(value, overridden) — col None = Global."""
    if col is None:
        return global_value(snap, key), False
    m = (get_path(snap, "llamacpp.models", {}) or {}).get(col) or {}
    inf = m.get("inference_defaults") or {}
    if isinstance(inf, dict) and key in inf:
        return inf[key], True
    if key in _LEGACY and key in m:
        return m[key], True
    return global_value(snap, key), False


def write(col: str | None, key: str, value: Any) -> None:
    if col is None:
        patch_settings(f"llamacpp.inference.{key}", value)
    else:
        patch_settings(f"llamacpp.models.{_ek(col)}.inference_defaults.{key}", value)


def unset(col: str | None, key: str) -> None:
    if col is None:
        return
    snap = read_settings()
    m = (get_path(snap, "llamacpp.models", {}) or {}).get(col) or {}
    if key in (m.get("inference_defaults") or {}):
        remove_path(f"llamacpp.models.{_ek(col)}.inference_defaults.{key}")
    if key in _LEGACY and key in m:
        remove_path(f"llamacpp.models.{_ek(col)}.{key}")


def _fmt(row: _Row, v: Any) -> str:
    if row.kind == "bool":
        return "on" if v else "off"
    if row.kind == "list":
        v = v or []
        return "none" if not v else f"{len(v)} string{'s' if len(v) != 1 else ''}"
    if row.kind == "maxtok":
        return "no cap" if v in (None, -1) else str(v)
    if row.kind == "enum":
        return next((d for d, x in row.options if x == v), str(v))
    return str(v)


class _StopDialog(QDialog):
    def __init__(self, parent: QWidget, title: str, current: list[str], note: str) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumSize(360, 320)
        _dialog_style(self)
        v = QVBoxLayout(self)
        h = WrapLabel("One stop string per line. " + note)
        h.setStyleSheet(f"color: {FG_DIM}; font-size: 11px;")
        v.addWidget(h)
        self.edit = QPlainTextEdit("\n".join(current))
        self.edit.setStyleSheet(f"font-family: {_MONO}; font-size: 11.5px;")
        v.addWidget(self.edit, 1)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)

    def values(self) -> list[str]:
        return [ln for ln in self.edit.toPlainText().splitlines() if ln != ""]


class _Cell(QFrame):
    def __init__(self, m: "SamplingMatrix", row: _Row, col: str | None, stripe: str) -> None:
        super().__init__()
        self.m, self.row, self.col, self.stripe = m, row, col, stripe
        self.setObjectName("scell")
        self.setFixedSize(COL_W, ROW_H)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 0, 6, 0)
        lay.setSpacing(6)
        r = row
        if r.kind == "bool":
            c = Toggle()
            c.stateChanged.connect(lambda _, w=c: self._commit(bool(w.isChecked())))
        elif r.kind in ("float", "int", "maxtok"):
            c = _no_wheel(QDoubleSpinBox() if r.kind == "float" else QSpinBox())
            c.setRange(r.lo, r.hi) if r.kind == "float" else c.setRange(int(r.lo), int(r.hi))
            c.setSingleStep(r.step if r.kind == "float" else int(r.step))
            if r.kind == "float":
                c.setDecimals(r.dec)
            if r.kind == "maxtok":
                c.setSpecialValueText("no cap")
            c.setFixedWidth(96)
            c.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
            c.editingFinished.connect(self._spin_done)
        elif r.kind == "enum":
            c = _no_wheel(QComboBox())
            for d, val in r.options:
                c.addItem(d, val)
            c.setFixedWidth(COL_W - 58 if col is not None else COL_W - 24)
            c.setStyleSheet("QComboBox { font-size: 11.5px; padding: 3px 16px 3px 6px; }")
            c.activated.connect(lambda i, w=c: self._commit(w.itemData(i)))
        else:  # list
            c = QPushButton()
            c.setFixedWidth(96)
            c.clicked.connect(self._edit_list)
        self.ctl = c
        self._effect = None
        lay.addWidget(c, 0, Qt.AlignmentFlag.AlignVCenter)
        lay.addStretch(1)
        self.inh = self.reset = None
        if col is not None:
            self._effect = QGraphicsOpacityEffect(c)
            c.setGraphicsEffect(self._effect)
            self.inh = _label("inh.", size=10, color=FG_MUTE)
            self.inh.setToolTip("inherited from Global")
            self.reset = QToolButton()
            self.reset.setText("↺")
            self.reset.setToolTip("Drop this override — inherit the Global value again")
            self.reset.setStyleSheet(
                f"QToolButton {{ color: {FG_DIM}; background: transparent; border: 1px solid {BORDER};"
                f" border-radius: 4px; padding: 0 5px; }} QToolButton:hover {{ color: {FG}; border-color: {ACCENT}; }}")
            self.reset.clicked.connect(lambda: unset(self.col, self.row.key))
            lay.addWidget(self.inh)
            lay.addWidget(self.reset)
            self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            self.customContextMenuRequested.connect(self._menu)

    def _commit(self, v: Any) -> None:
        if not self.m.syncing:
            write(self.col, self.row.key, v)

    def _spin_done(self) -> None:
        if self.m.syncing:
            return
        v = self.ctl.value()
        if self.row.kind == "maxtok":
            v = None if v <= -1 else int(v)
        elif self.row.kind == "int":
            v = int(v)
        else:
            v = round(float(v), self.row.dec)
        cur, ovr = effective(read_settings(), self.col, self.row.key)
        # editingFinished also fires on focus-out with nothing typed: only an
        # actual change pins an override.
        if v != cur or (self.col is None and ovr):
            write(self.col, self.row.key, v)

    def _edit_list(self) -> None:
        cur, _ = effective(read_settings(), self.col, self.row.key)
        who = "Global" if self.col is None else self.col
        note = ("Inherited from Global until you change it here." if self.col is not None else "")
        d = _StopDialog(self, f"Stop Strings — {who}", list(cur or []), note)
        if d.exec() == QDialog.DialogCode.Accepted and d.values() != list(cur or []):
            write(self.col, self.row.key, d.values())

    def _menu(self, pos) -> None:
        snap = read_settings()
        val, ovr = effective(snap, self.col, self.row.key)
        menu = QMenu(self)
        if ovr:
            menu.addAction("Inherit Global (drop override)").triggered.connect(
                lambda: unset(self.col, self.row.key))
        else:
            menu.addAction("Override with this value").triggered.connect(
                lambda: write(self.col, self.row.key, copy.deepcopy(val)))
        menu.exec(self.mapToGlobal(pos))

    def sync(self, snap: dict) -> None:
        val, ovr = effective(snap, self.col, self.row.key)
        c, r = self.ctl, self.row
        c.blockSignals(True)
        try:
            if r.kind == "bool":
                c.setChecked(bool(val))
            elif r.kind in ("float", "int", "maxtok"):
                if not c.hasFocus():
                    try:
                        c.setValue(-1 if (r.kind == "maxtok" and val is None) else
                                   (float(val) if r.kind == "float" else int(val)))
                    except (TypeError, ValueError):
                        pass
            elif r.kind == "enum":
                i = c.findData(val)
                if i < 0 and val is not None:
                    c.addItem(str(val), val)
                    i = c.count() - 1
                c.setCurrentIndex(max(0, i))
            else:
                c.setText(_fmt(r, val))
                c.setToolTip("\n".join(val or []) or "No stop strings")
        finally:
            c.blockSignals(False)
        if self.col is not None:
            self._effect.setOpacity(1.0 if ovr else 0.42)
            self.inh.setVisible(not ovr)
            self.reset.setVisible(ovr)
            self.setToolTip(f"Overridden for {self.col}. ↺ or right-click → inherit Global." if ovr else
                            f"Inherited from Global ({_fmt(r, val)}). Change it here to override for "
                            f"this model; right-click to pin the current value.")
        if ovr:
            self.setStyleSheet(f"QFrame#scell {{ background: {_OVR_BG}; border: none;"
                               f" border-left: 2px solid {ACCENT}; border-right: 1px solid {BORDER_SOFT}; }}")
        else:
            self.setStyleSheet(f"QFrame#scell {{ background: {self.stripe}; border: none;"
                               f" border-right: 1px solid {BORDER_SOFT}; }}")


class SamplingMatrix(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.syncing = False
        self._cells: list[_Cell] = []
        self._sig: tuple = ()
        self._pending = False
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(8)
        legend = QLabel(f"<span style='color:{FG_DIM}'>Applied by the proxy to every request; a value the "
                        f"request sends wins.</span>&nbsp;&nbsp;<span style='color:{ACCENT}'>▌</span>"
                        f"<span style='color:{FG_DIM}'> model override</span>&nbsp;&nbsp;"
                        f"<span style='color:{FG_MUTE}'>faded = inherited from Global</span>&nbsp;&nbsp;"
                        f"<span style='color:{FG_DIM}'>↺ inherit again</span>")
        legend.setTextFormat(Qt.TextFormat.RichText)
        legend.setWordWrap(True)
        legend.setStyleSheet("font-size: 10.5px;")
        outer.addWidget(legend)

        frame = QFrame()
        frame.setObjectName("smframe")
        frame.setStyleSheet(f"QFrame#smframe {{ border: 1px solid {BORDER}; border-radius: 6px; background: {_ROW_A}; }}")
        fl = QVBoxLayout(frame)
        fl.setContentsMargins(1, 1, 1, 1)
        fl.setSpacing(0)

        def _sa(h_off: bool, v_off: bool) -> QScrollArea:
            sa = QScrollArea()
            sa.setFrameShape(QFrame.Shape.NoFrame)
            sa.setWidgetResizable(False)
            sa.setStyleSheet(f"QScrollArea {{ background: {_ROW_A}; border: none; }}")
            sa.viewport().setObjectName("smvp")
            sa.viewport().setStyleSheet(f"QWidget#smvp {{ background: {_ROW_A}; }}")
            sa.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff if h_off
                                            else Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            sa.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff if v_off
                                          else Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            corner = QWidget()
            corner.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
            corner.setStyleSheet(f"background: {BG_ELEV};")
            sa.setCornerWidget(corner)
            return sa

        top = QHBoxLayout()
        top.setSpacing(0)
        corner = QFrame()
        corner.setObjectName("smcorner")
        corner.setFixedSize(KEY_W, HEAD_H)
        corner.setStyleSheet(f"QFrame#smcorner {{ background: {BG_ELEV}; border: none;"
                             f" border-bottom: 1px solid {BORDER}; border-right: 1px solid {BORDER}; }}")
        cl = QVBoxLayout(corner)
        cl.setContentsMargins(14, 8, 10, 8)
        cl.addWidget(_label("SETTING", size=10, color=FG_MUTE, bold=True))
        top.addWidget(corner)
        self.head = _sa(True, True)
        self.head.setFixedHeight(HEAD_H)
        top.addWidget(self.head, 1)
        fl.addLayout(top)
        mid = QHBoxLayout()
        mid.setSpacing(0)
        self.keys = _sa(True, True)
        self.keys.setFixedWidth(KEY_W)
        mid.addWidget(self.keys)
        self.body = _sa(False, False)
        self.body.setMinimumWidth(COL_W)
        mid.addWidget(self.body, 1)
        fl.addLayout(mid)
        outer.addWidget(frame)
        self.body.horizontalScrollBar().valueChanged.connect(self.head.horizontalScrollBar().setValue)
        self.body.verticalScrollBar().valueChanged.connect(self.keys.verticalScrollBar().setValue)
        self.keys.verticalScrollBar().valueChanged.connect(self.body.verticalScrollBar().setValue)

        bus = settings_bus()

        def _on(path: str) -> None:
            if path == "llamacpp" or path.startswith("llamacpp.inference") or path.startswith("llamacpp.models"):
                try:
                    if not self._pending:
                        self._pending = True
                        QTimer.singleShot(0, self._apply)
                except RuntimeError:
                    _gone()

        def _gone(*_) -> None:
            try:
                bus.settingChanged.disconnect(_on)
            except (RuntimeError, TypeError, SystemError):
                pass
        bus.settingChanged.connect(_on)
        self.destroyed.connect(_gone)
        self.rebuild()

    def _apply(self) -> None:
        self._pending = False
        try:
            snap = read_settings()
            if tuple(_models(snap)) != self._sig:
                self.rebuild()
            else:
                self.sync(snap)
        except RuntimeError:
            pass

    def rebuild(self) -> None:
        snap = read_settings()
        models = _models(snap)
        self._sig = tuple(models)
        cols: list[str | None] = [None] + models
        width = len(cols) * COL_W
        hpos = self.body.horizontalScrollBar().value()

        head = QWidget()
        head.setObjectName("mhead")
        head.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        head.setStyleSheet(f"QWidget#mhead {{ background: {BG_ELEV}; }}")
        hl = QHBoxLayout(head)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(0)
        for col in cols:
            f = QFrame()
            f.setObjectName("smh")
            f.setFixedSize(COL_W, HEAD_H)
            f.setStyleSheet(f"QFrame#smh {{ background: {BG_ELEV}; border: none; border-bottom: 1px solid {BORDER};"
                            f" border-right: 1px solid {BORDER if col is None else BORDER_SOFT}; }}")
            v = QVBoxLayout(f)
            v.setContentsMargins(10, 6, 6, 6)
            v.setSpacing(1)
            name = _label("", size=12.5, bold=True)
            _elide(name, "Global" if col is None else col, COL_W - 20)
            name.setToolTip("Global" if col is None else col)
            v.addWidget(name)
            sub = _label("", size=9.5, color=FG_MUTE, mono=True)
            _elide(sub, "llamacpp.inference.*" if col is None else "…inference_defaults.*", COL_W - 20)
            v.addWidget(sub)
            hl.addWidget(f)
        pad = QWidget()
        pad.setFixedWidth(_SB)
        hl.addWidget(pad)
        head.setFixedSize(width + _SB, HEAD_H)

        keys = QWidget()
        keys.setObjectName("smkeys")
        keys.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        keys.setStyleSheet(f"QWidget#smkeys {{ background: {BG_ELEV}; }}")
        kl = QVBoxLayout(keys)
        kl.setContentsMargins(0, 0, 0, 0)
        kl.setSpacing(0)
        body = QWidget()
        bl = QVBoxLayout(body)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(0)
        self._cells = []
        total = len(ROWS) * ROW_H
        keys.setFixedSize(KEY_W, total + _SB)
        body.setFixedSize(width, total)
        self.head.setWidget(head)
        self.keys.setWidget(keys)
        self.body.setWidget(body)
        h = min(total, MAX_BODY_H) + _SB
        self.keys.setFixedHeight(h)
        self.body.setFixedHeight(h)

        # one row per event-loop slice (qt_bg.drive): ~35 cells of real widgets
        # in one go held the Qt thread for 150+ ms
        def _rows():
            for n, r in enumerate(ROWS):
                stripe = _ROW_A if n % 2 == 0 else _ROW_B
                kc = QFrame()
                kc.setObjectName("smk")
                kc.setFixedSize(KEY_W, ROW_H)
                kc.setStyleSheet(f"QFrame#smk {{ background: {stripe}; border: none; border-right: 1px solid {BORDER}; }}")
                kv = QVBoxLayout(kc)
                kv.setContentsMargins(14, 4, 8, 4)
                kv.setSpacing(0)
                kv.addWidget(_label(r.label, size=12))
                kv.addWidget(_label(r.key, size=9.5, color=FG_MUTE, mono=True))
                kc.setToolTip(f"<b>{r.label}</b><br>{r.help}<br><br><span style='font-family:Consolas'>"
                              f"Global: llamacpp.inference.{r.key}<br>Per model: llamacpp.models.&lt;m&gt;"
                              f".inference_defaults.{r.key} (set = overrides, unset = inherits)</span>")
                kl.addWidget(kc)
                rw = QWidget()
                rl = QHBoxLayout(rw)
                rl.setContentsMargins(0, 0, 0, 0)
                rl.setSpacing(0)
                cur = read_settings()
                self.syncing = True
                try:
                    for col in cols:
                        cell = _Cell(self, r, col, stripe)
                        self._cells.append(cell)
                        rl.addWidget(cell)
                        cell.sync(cur)
                finally:
                    self.syncing = False
                rw.setFixedSize(width, ROW_H)
                bl.addWidget(rw)
                yield
            self.body.horizontalScrollBar().setValue(hpos)

        from tray.qt_bg import drive
        prev = getattr(self, "_rows_drive", None)
        if prev is not None:
            prev.cancel()
        self._rows_drive = drive(_rows(), owner=self, budget_ms=25)

    def sync(self, snap: dict | None = None) -> None:
        snap = snap if snap is not None else read_settings()
        self.syncing = True
        try:
            for c in self._cells:
                c.sync(snap)
        finally:
            self.syncing = False


def build_sampling_matrix() -> SamplingMatrix:
    return SamplingMatrix()
