"""Per-section widget builders for the settings window.

Each `build_<id>(window)` returns a QWidget. The window holds a cache so
sections are only built once. If a section defines a `refresh()` method,
the window calls it every 1s for live status.

Sections call helpers for settings patch + async dispatch.
"""
from __future__ import annotations

import logging
import re
from html import escape as html_escape
from typing import Any, Callable

log = logging.getLogger("telecode.tray.qt_sections")

from PySide6.QtCore import Qt, QTimer, QObject, QEvent
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QFrame,
    QScrollArea, QGridLayout, QComboBox, QTableWidget, QTableWidgetItem,
    QHeaderView, QLineEdit, QSpinBox, QSizePolicy, QProgressBar, QMessageBox,
    QToolButton,
)

from tray.qt_widgets import Toggle, NumberEditor, WrapLabel, row_label, tag_badge
from tray import setting_tags
from tray.qt_bg import run_in_bg, is_running, BgValue, drive, submit
from tray.qt_helpers import (
    read_settings, get_path, patch_settings, remove_path, schedule,
    humanize, format_protocol, build_status, settings_bus,
    tailscale_status, tailscale_funnel_url,
)
from tray.qt_theme import (
    FG, FG_DIM, FG_MUTE, BG, BG_ELEV, BG_CARD, BORDER, OK, WARN, ERR, ACCENT,
)


# ══════════════════════════════════════════════════════════════════════
# Common layout primitives
# ══════════════════════════════════════════════════════════════════════

def _page() -> tuple[QScrollArea, QWidget, QVBoxLayout]:
    """Scrollable page container with both v+h scrollbars AsNeeded.

    `setWidgetResizable(True)` on its own only gives vertical scroll;
    the content widget gets shrunk to fit horizontally so wide values
    (model paths, request previews, tool cmdlines) were getting elided.
    Combined with an explicit H-scrollbar policy the page now scrolls
    either direction when content exceeds the viewport."""
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QFrame.Shape.NoFrame)
    scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    content = QWidget()
    content.setObjectName("content")
    layout = QVBoxLayout(content)
    layout.setContentsMargins(26, 22, 26, 22)
    layout.setSpacing(18)
    scroll.setWidget(content)
    return scroll, content, layout


def _fit_text_box(box, min_lines: int = 1, max_lines: int = 18) -> None:
    """Size a read-only QPlainTextEdit to its text (min..max lines), so a one-line result is not a big empty box."""
    n = max(min_lines, min(max_lines, box.document().blockCount()))
    line = box.fontMetrics().lineSpacing()
    box.setFixedHeight(n * line + 26)
    from PySide6.QtCore import Qt as _Qt
    box.setVerticalScrollBarPolicy(_Qt.ScrollBarPolicy.ScrollBarAlwaysOff if n < max_lines else _Qt.ScrollBarPolicy.ScrollBarAsNeeded)


_MOE_CACHE: dict[str, bool] = {}

def _is_moe_model(model_path: str, model_key: str = "") -> bool:
    cache_key = f"{model_key}:{model_path}"
    if cache_key in _MOE_CACHE:
        return _MOE_CACHE[cache_key]
    norm = f"{model_key} {model_path}".lower()
    if any(k in norm for k in ("-a3b", "-a2b", "-a1b", "moe", "mixtral", "deepseek-v3", "deepseek-r1")):
        _MOE_CACHE[cache_key] = True
        return True
    if model_path:
        # Reading the GGUF header takes up to seconds on a cold file: a worker
        # reads it, stores the answer and re-announces the model's path so
        # every row that depends on it re-evaluates. Until then the answer
        # below (from the settings) stands, uncached.
        _read_gguf_moe_in_bg(model_path, model_key, cache_key)
        return _moe_from_settings(model_key)
    if model_key:
        snap = read_settings()
        ek = model_key.replace(".", r"\.")
        mcfg = get_path(snap, f"llamacpp.models.{ek}", {}) or {}
        if int(mcfg.get("n_cpu_moe", 0) or 0) > 0 or bool(mcfg.get("moe_hybrid")):
            _MOE_CACHE[cache_key] = True
            return True
    _MOE_CACHE[cache_key] = False
    return False

def _moe_from_settings(model_key: str) -> bool:
    if not model_key:
        return False
    ek = model_key.replace(".", r"\.")
    mcfg = get_path(read_settings(), f"llamacpp.models.{ek}", {}) or {}
    try:
        return int(mcfg.get("n_cpu_moe", 0) or 0) > 0 or bool(mcfg.get("moe_hybrid"))
    except (TypeError, ValueError):
        return bool(mcfg.get("moe_hybrid"))


def _read_gguf_moe_in_bg(model_path: str, model_key: str, cache_key: str) -> None:
    def _read():
        import os
        from llamacpp import config as _lcfg, gguf_info
        resolved = _lcfg.resolve_path(model_path)
        if not os.path.exists(resolved):
            return None
        # stops at <arch>.expert_count: a full header parse is a second of pure
        # Python that competes with the UI thread for the GIL
        return gguf_info.expert_count_quick(resolved) > 1

    def _done(is_moe, err) -> None:
        if err is not None or is_moe is None:
            is_moe = _moe_from_settings(model_key)      # unreadable file: the settings decide
        _MOE_CACHE[cache_key] = bool(is_moe)
        if model_key:
            from tray.qt_helpers import _emit_setting_changed
            _emit_setting_changed(f"llamacpp.models.{model_key.replace('.', chr(92) + '.')}.path")

    run_in_bg(_read, _done, key=f"gguf-moe:{cache_key}")


_TABLE_CACHE: dict[str, bool] = {}


def _has_lookup_table(model_path: str, model_key: str = "") -> bool:
    """Does the model carry a large lookup table that llama.cpp reads by row (Qwen4 / DeepSeek V4.1 n-gram tables, Gemma 4's
    per-layer embedding: gguf_info.lookup_table)? The GGUF headers are read on a worker; False until it answers, then the
    model's path is re-announced so the rows that depend on it re-evaluate."""
    model_path = str(model_path or "")
    if not model_path:
        return False
    cache_key = f"{model_key}:{model_path}"
    if cache_key in _TABLE_CACHE:
        return _TABLE_CACHE[cache_key]

    def _read():
        import os
        from llamacpp import config as _lcfg, gguf_info
        resolved = _lcfg.resolve_path(model_path)
        return os.path.exists(resolved) and gguf_info.lookup_table(resolved) is not None

    def _done(has, err) -> None:
        _TABLE_CACHE[cache_key] = bool(has) and err is None
        if model_key and _TABLE_CACHE[cache_key]:
            from tray.qt_helpers import _emit_setting_changed
            _emit_setting_changed(f"llamacpp.models.{model_key.replace('.', chr(92) + '.')}.path")

    run_in_bg(_read, _done, key=f"gguf-table:{cache_key}")
    return False


_INDEX_CACHE: dict[str, bool] = {}


def _has_attn_index(model_path: str, model_key: str = "") -> bool:
    """Does the model pick the cells it attends to with an indexer (Qwen4 QSA, DeepSeek V4 / GLM5 DSA)? Read from the GGUF
    header on a worker like _has_lookup_table; False until it answers."""
    model_path = str(model_path or "")
    if not model_path:
        return False
    cache_key = f"{model_key}:{model_path}"
    if cache_key in _INDEX_CACHE:
        return _INDEX_CACHE[cache_key]

    def _read():
        import os
        from llamacpp import config as _lcfg, gguf_info
        resolved = _lcfg.resolve_path(model_path)
        return os.path.exists(resolved) and gguf_info.attention_index_quick(resolved)

    def _done(has, err) -> None:
        _INDEX_CACHE[cache_key] = bool(has) and err is None
        if model_key and _INDEX_CACHE[cache_key]:
            from tray.qt_helpers import _emit_setting_changed
            _emit_setting_changed(f"llamacpp.models.{model_key.replace('.', chr(92) + '.')}.path")

    run_in_bg(_read, _done, key=f"gguf-index:{cache_key}")
    return False


def _bind_patch_toggle_visibility(widget: QWidget, patch_prefix: str) -> None:
    """Show `widget` only while the patch matching `patch_prefix` is switched on in the Patched Build card (hidden when it is
    off or the patch file is gone): its settings do nothing without the patch."""
    try:
        from llamacpp import patcher
        matching = [p for p in patcher.patches() if p.name.startswith(patch_prefix)]
        if not matching:
            _set_vis(widget, "patch", False)
            return
        key = f"llamacpp.custom_build.patches.{patcher.patch_setting_name(matching[0])}"
        def _apply(val: Any) -> None:
            _set_vis(widget, "patch", val is not False)
        _apply(get_path(read_settings(), key, True))
        _follow_setting(key, widget, _apply)
    except Exception:
        pass


def _patch_path(patch_prefix: str) -> str:
    """The settings path of the switch of the patch matching `patch_prefix` (llamacpp.custom_build.patches.<name>), "" when
    no such patch file exists."""
    try:
        from llamacpp import patcher
        matching = [p for p in patcher.patches() if p.name.startswith(patch_prefix)]
        return f"llamacpp.custom_build.patches.{patcher.patch_setting_name(matching[0])}" if matching else ""
    except Exception:
        return ""


def _patch_dep(row: QWidget, patch_prefix: str, parent_paths: list[str] | None = None, predicate=None) -> QWidget:
    """A row of one patch: hidden while that patch is switched off in the Patched Build card (or missing), and, with
    parent_paths, greyed while predicate(*their values) is False (_dependent). For rows in a card not bound to their patch."""
    if parent_paths:
        _dependent(row, list(parent_paths), predicate if predicate is not None else (lambda *v: True))
    _bind_patch_toggle_visibility(row, patch_prefix)
    return row


def _card(title: str, sub: str = "", patched: bool = False, patch: str = "") -> tuple[QFrame, QVBoxLayout]:
    """Card frame with header + body. `patched`: the settings in it only exist in the patched llama.cpp build (badge + accent)."""
    if patch:
        patched = True
    card = QFrame()
    card.setProperty("class", "patched" if patched else "card")
    if patch:
        _bind_patch_toggle_visibility(card, patch)
    outer = QVBoxLayout(card)
    outer.setContentsMargins(0, 0, 0, 0)
    outer.setSpacing(0)

    head = QWidget()
    head_l = QVBoxLayout(head)
    head_l.setContentsMargins(18, 14, 18, 14)
    head_l.setSpacing(4)
    title_row = QHBoxLayout()
    title_row.setSpacing(10)
    t = QLabel(title)
    t.setProperty("class", "card_title")
    title_row.addWidget(t, 0, Qt.AlignmentFlag.AlignVCenter)
    if patched:
        badge = QLabel("PATCHED BUILD")
        badge.setProperty("class", "patched_badge")
        badge.setToolTip("These settings need the patched llama.cpp (Patched Build card on the llama.cpp page). "
                         "A stock llama-server does not know the flags: telecode leaves them out of its command line.")
        title_row.addWidget(badge, 0, Qt.AlignmentFlag.AlignVCenter)
    title_row.addStretch(1)
    head_l.addLayout(title_row)
    card._title_row = title_row     # _lossy_card_badge adds a LOSSY OPTIONS badge here while a lossy row shows
    if sub:
        s = WrapLabel(sub)
        s.setProperty("class", "card_sub")
        # WrapLabel defaults to vertical=MinimumExpanding so it fills any
        # leftover space in the parent layout. That's fine inside row help
        # text but inside _card it pushes the sub-title into the middle of
        # an empty header band when the body widget is tall (Logs viewer,
        # Requests splitter, Raw JSON editor). Pin it to content height.
        s.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Maximum)
        head_l.addWidget(s)
    # Same reason — head as a whole shouldn't grow vertically beyond its
    # natural size, regardless of body height.
    head.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
    outer.addWidget(head)

    sep = QFrame()
    sep.setFrameShape(QFrame.Shape.HLine)
    sep.setStyleSheet(f"color: {BORDER};")
    outer.addWidget(sep)

    body = QWidget()
    body_l = QVBoxLayout(body)
    body_l.setContentsMargins(18, 14, 18, 14)
    body_l.setSpacing(12)
    outer.addWidget(body, 1)
    return card, body_l


def _patch_list() -> QWidget:
    """The patches as one compact scrolling list: a switch, number + title on one line, the description folded
    away behind a "Details" button. Stays a fixed height however many patches there are."""
    from llamacpp import patcher

    box = QFrame()
    box.setStyleSheet(f"QFrame#patchbox {{ border: 1px solid {BORDER}; border-radius: 6px; background: transparent; }}")
    box.setObjectName("patchbox")
    outer = QVBoxLayout(box)
    outer.setContentsMargins(0, 0, 0, 0)
    head = QLabel("Patches (off = left out of the next build)")
    head.setStyleSheet(f"color: {FG}; font-weight: 600; padding: 8px 12px 4px 12px; border: none;")
    outer.addWidget(head)

    inner = QWidget()
    il = QVBoxLayout(inner)
    il.setContentsMargins(12, 2, 12, 8)
    il.setSpacing(2)
    for pf in patcher.patches():
        key = f"llamacpp.custom_build.patches.{patcher.patch_setting_name(pf)}"
        req = patcher.patch_requires(pf)
        desc = patcher.patch_description(pf) + (f" Needs {', '.join(r[:4] for r in req)}." if req else "")
        desc += f"  Takes effect on the next build.  ({key})"

        t = Toggle()
        t.setChecked(bool(get_path(read_settings(), key, True)))
        t.stateChanged.connect(lambda _s, k=key, w=t: patch_settings(k, w.isChecked()))
        _follow_setting(key, t, lambda v, w=t: w.isChecked() != bool(v if v is not None else True)
                        and w.setChecked(bool(v if v is not None else True)))

        title = QLabel(f"<b>{pf.name[:4]}</b>  {patcher.patch_title(pf)}")
        title.setTextFormat(Qt.TextFormat.RichText)
        title.setStyleSheet(f"color: {FG}; border: none;")
        title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)  # long titles clip, never widen the page
        more = QPushButton("Details")
        more.setCheckable(True)
        more.setFlat(True)
        text = WrapLabel(desc)
        text.setVisible(False)
        more.toggled.connect(lambda on, w=text, b=more: (w.setVisible(on), b.setText("Hide" if on else "Details")))

        line = QWidget()
        ll = QHBoxLayout(line)
        ll.setContentsMargins(0, 2, 0, 2)
        ll.setSpacing(10)
        ll.addWidget(t, 0)
        ll.addWidget(title, 1)
        ll.addWidget(more, 0)
        il.addWidget(line)
        il.addWidget(text)

    sa = QScrollArea()
    sa.setWidgetResizable(True)
    sa.setFrameShape(QFrame.Shape.NoFrame)
    sa.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    sa.setMaximumHeight(240)
    inner.setObjectName("patchinner")
    sa.viewport().setAutoFillBackground(False)
    sa.setStyleSheet("QScrollArea { background: transparent; border: none; } QWidget#patchinner { background: transparent; }")
    sa.setWidget(inner)
    outer.addWidget(sa)
    return box


def _section_header(text: str) -> QLabel:
    lbl = QLabel(text)
    lbl.setProperty("class", "section_header")
    return lbl


def _row(left: QWidget, right: QWidget) -> QWidget:
    """Two-column row: label | control.

    Label column has a soft cap (max 280) and a small floor (160) so
    the row can shrink along with the card on narrow windows instead
    of forcing the page to a horizontal scrollbar."""
    w = QWidget()
    outer = QVBoxLayout(w)
    outer.setContentsMargins(0, 0, 0, 0)
    outer.setSpacing(2)
    line = QWidget()
    l = QHBoxLayout(line)
    l.setContentsMargins(0, 0, 0, 0)
    l.setSpacing(14)
    left.setMinimumWidth(160)
    left.setMaximumWidth(280)
    l.addWidget(left, 0, Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
    l.addWidget(right, 1)
    outer.addWidget(line)
    # the help text and the key path leave the capped label column and take the whole width of the row, under it:
    # in the column a sentence wrapped into a tall strip of three or four words per line
    ll = left.layout()
    if ll is not None:
        for i in range(ll.count() - 1, -1, -1):
            item = ll.itemAt(i)
            c = item.widget() if item is not None else None
            if c is not None and c.property("class") in ("row_help", "key_path"):
                ll.removeWidget(c)
                outer.insertWidget(1, c)
    lossy_path = left.property("lossy_setting")
    if lossy_path:
        _lossy_row(w, str(lossy_path))
    return w


# -- lossy settings: "Hide lossy settings" filter + a header badge on their card ----------------------------------------

_HIDE_LOSSY = "tray.hide_lossy"


def _lossy_active(v: Any) -> bool:
    """A lossy setting is in use when it holds anything but off / zero / empty."""
    if isinstance(v, str):
        return v.strip() not in ("", "0", "0.0")
    return bool(v)


class _VisWatch(QObject):
    """Calls `fn` (once per event-loop turn) when a watched widget is shown or hidden."""
    def __init__(self, fn: Callable[[], None], parent: QObject) -> None:
        super().__init__(parent)
        self._fn = fn
        self._queued = False

    def eventFilter(self, obj, ev) -> bool:
        if ev.type() in (QEvent.Type.Show, QEvent.Type.Hide) and not self._queued:
            self._queued = True
            QTimer.singleShot(0, self._run)
        return False

    def _run(self) -> None:
        self._queued = False
        try:
            self._fn()
        except RuntimeError:
            pass


def _lossy_row(row: QWidget, path: str) -> None:
    """Hide `row` while "Hide lossy settings" is on, unless the setting is in use (a hidden active lossy setting would
    change answers out of sight). Once the row sits in a card, that card's header shows LOSSY OPTIONS while it shows."""
    def _evaluate() -> None:
        snap = read_settings()
        hide = bool(get_path(snap, _HIDE_LOSSY, False)) and not _lossy_active(get_path(snap, path))
        _set_vis(row, "lossy_filter", not hide)

    bus = settings_bus()

    def _on(changed: str) -> None:
        if changed in (_HIDE_LOSSY, path) or _HIDE_LOSSY.startswith(changed + ".") or path.startswith(changed + "."):
            try:
                _evaluate()
            except RuntimeError:
                _gone()

    def _gone(*_a) -> None:
        try:
            bus.settingChanged.disconnect(_on)
        except (RuntimeError, TypeError, SystemError):
            pass
    bus.settingChanged.connect(_on)
    row.destroyed.connect(_gone)
    _evaluate()
    QTimer.singleShot(0, lambda: _attach_lossy_card(row))


def _attach_lossy_card(row: QWidget) -> None:
    try:
        card = row.parentWidget()
        while card is not None and getattr(card, "_title_row", None) is None:
            card = card.parentWidget()
    except RuntimeError:
        return
    if card is None:
        return
    st = getattr(card, "_lossy_state", None)
    if st is None:
        badge = tag_badge(setting_tags.LOSSY)
        badge.setText("LOSSY OPTIONS")
        badge.hide()
        card._title_row.insertWidget(card._title_row.count() - 1, badge, 0, Qt.AlignmentFlag.AlignVCenter)
        rows: list = []

        def _refresh() -> None:
            alive = []
            for r in rows:
                try:
                    r.isVisibleTo(card)
                    alive.append(r)
                except RuntimeError:
                    pass
            rows[:] = alive
            shown = [r for r in rows if r.isVisibleTo(card)]
            badge.setVisible(bool(shown))
            badge.setToolTip("Some settings in this card can change the model's answers (LOSSY badge on the row). "
                             "Hide them with \"Hide lossy settings\" on the Models page; one that is switched on "
                             "stays visible.")
        st = card._lossy_state = (rows, _VisWatch(_refresh, card), _refresh)
    rows, watch, refresh = st
    rows.append(row)
    row.installEventFilter(watch)
    refresh()


def _tag_legend(with_filter: bool = False) -> QWidget:
    """One line: every badge (hover for its meaning) and, on the Models page, the "Hide lossy settings" switch."""
    w = QWidget()
    h = QHBoxLayout(w)
    h.setContentsMargins(0, 0, 0, 0)
    h.setSpacing(6)
    lbl = QLabel("Badges (hover):")
    lbl.setStyleSheet(f"color: {FG_MUTE}; font-size: 11px;")
    h.addWidget(lbl)
    for tag in setting_tags.ALL_TAGS:
        h.addWidget(tag_badge(tag), 0, Qt.AlignmentFlag.AlignVCenter)
    note = QLabel("none = exact, every model, applies at the next load")
    note.setStyleSheet(f"color: {FG_MUTE}; font-size: 11px;")
    h.addWidget(note)
    h.addStretch(1)
    if with_filter:
        t = Toggle()
        t.setChecked(bool(get_path(read_settings(), _HIDE_LOSSY, False)))
        t.stateChanged.connect(lambda _s: patch_settings(_HIDE_LOSSY, t.isChecked()))
        _follow_setting(_HIDE_LOSSY, t, lambda v: t.isChecked() != bool(v) and t.setChecked(bool(v)))
        t.setToolTip("Hide the settings that can change the model's answers. One that is switched on stays visible.")
        fl = QLabel("Hide lossy settings")
        fl.setStyleSheet(f"color: {FG_DIM}; font-size: 11px;")
        h.addWidget(fl)
        h.addWidget(t)
    return w


def _expander(title: str, sub: str = "") -> tuple[QWidget, QVBoxLayout]:
    """A collapsed-by-default section holding whole cards (Advanced …). Remembers
    nothing: it opens closed every time the page is built."""
    box = QWidget()
    v = QVBoxLayout(box)
    v.setContentsMargins(0, 0, 0, 0)
    v.setSpacing(10)
    btn = QToolButton()
    btn.setCheckable(True)
    btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
    btn.setArrowType(Qt.ArrowType.RightArrow)
    btn.setText(f"  {title}" + (f"   ·   {sub}" if sub else ""))
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    btn.setStyleSheet(f"QToolButton {{ color: {FG_DIM}; background: {BG_CARD}; border: 1px solid {BORDER};"
                      f" border-radius: 8px; padding: 9px 14px; font-size: 12px; text-align: left; }}"
                      f" QToolButton:hover {{ color: {FG}; border-color: {ACCENT}; }}"
                      f" QToolButton:checked {{ color: {FG}; }}")
    btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    v.addWidget(btn)
    body = QWidget()
    bl = QVBoxLayout(body)
    bl.setContentsMargins(0, 0, 0, 0)
    bl.setSpacing(18)
    body.hide()
    v.addWidget(body)

    def _toggle(on: bool) -> None:
        btn.setArrowType(Qt.ArrowType.DownArrow if on else Qt.ArrowType.RightArrow)
        body.setVisible(on)
    btn.toggled.connect(_toggle)
    return box, bl


_VIS_CONDS: dict[int, dict[str, bool]] = {}


def _set_vis(widget: QWidget, name: str, on: bool) -> None:
    """One of several independent show conditions of `widget` (a _shown_when predicate, its patch being switched on): the widget
    shows only while all of them hold, so two controllers never undo each other."""
    wid = id(widget)
    if wid not in _VIS_CONDS:
        _VIS_CONDS[wid] = {}
        try:
            widget.destroyed.connect(lambda *_a, _w=wid: _VIS_CONDS.pop(_w, None))
        except (RuntimeError, TypeError):
            pass
    conds = _VIS_CONDS[wid]
    conds[name] = bool(on)
    if not all(conds.values()):
        widget.hide()
    elif widget.parentWidget() is not None:
        widget.show()      # never show() a parentless widget: it would become a window


def _shown_when(widget: QWidget, parent_paths: list[str], predicate) -> QWidget:
    """Like _dependent, but hides instead of greying: for groups that do not
    apply at all (a spec type that is not selected, MoE cards on a dense model)."""
    def _evaluate() -> None:
        snap = read_settings()
        try:
            on = bool(predicate(*[get_path(snap, p) for p in parent_paths]))
        except Exception:
            on = True
        _set_vis(widget, f"shown_when:{id(predicate)}", on)

    bus = settings_bus()

    def _on(path: str) -> None:
        for p in parent_paths:
            if path == p or path.startswith(p + ".") or p.startswith(path + "."):
                try:
                    _evaluate()
                except RuntimeError:
                    _gone()
                return

    def _gone(*_a) -> None:
        try:
            bus.settingChanged.disconnect(_on)
        except (RuntimeError, TypeError, SystemError):
            pass
    bus.settingChanged.connect(_on)
    widget.destroyed.connect(_gone)
    _evaluate()
    return widget


def _group(title: str) -> tuple[QWidget, QVBoxLayout]:
    """A titled sub-group inside a card (section header + rows)."""
    w = QWidget()
    v = QVBoxLayout(w)
    v.setContentsMargins(0, 4, 0, 0)
    v.setSpacing(12)
    v.addWidget(_section_header(title))
    return w, v


# MoE offload: one choice instead of four switches. The keys stay the same;
# a mode is read back from them in the order argv applies them (hybrid forces
# --cpu-moe and drops --n-cpu-moe / --moe-cache-mib).
_MOE_MODES = [
    ("none",   "None — every expert on the GPU"),
    ("layers", "First N layers' experts on the CPU (--n-cpu-moe)"),
    ("all",    "All experts on the CPU (--cpu-moe)"),
    ("hybrid", "Hybrid — hot experts on the GPU, the rest on the CPU (patched)"),
]


def _moe_mode(mcfg: dict) -> str:
    if mcfg.get("moe_hybrid"):
        return "hybrid"
    if mcfg.get("cpu_moe"):
        return "all"
    try:
        if int(mcfg.get("n_cpu_moe") or 0) > 0:
            return "layers"
    except (TypeError, ValueError):
        pass
    return "none"


def _moe_mode_row(p: str) -> QWidget:
    """MoE offload dropdown (+ N for the layers mode). Writes only the mode keys
    (moe_hybrid / cpu_moe / n_cpu_moe), never the hybrid / cache tuning knobs.
    The expert cache is not a mode: it caches the experts of CPU-resident
    layers, so its card shows for the 'layers' and 'all' modes."""
    host = QWidget()
    h = QHBoxLayout(host)
    h.setContentsMargins(0, 0, 0, 0)
    h.setSpacing(8)
    cb = QComboBox()
    for val, txt in _MOE_MODES:
        cb.addItem(txt, val)
    cb.setMaximumWidth(440)
    n_lbl = QLabel("N =")
    n_lbl.setStyleSheet(f"color: {FG_DIM};")
    n_spin = QSpinBox()
    n_spin.setRange(1, 200)
    n_spin.setFixedWidth(80)
    h.addWidget(cb)
    h.addWidget(n_lbl)
    h.addWidget(n_spin)
    h.addStretch(1)

    def _mcfg() -> dict:
        return get_path(read_settings(), p, {}) or {}

    def _show() -> None:
        m = _mcfg()
        mode = _moe_mode(m)
        cb.blockSignals(True)
        cb.setCurrentIndex(max(0, cb.findData(mode)))
        cb.blockSignals(False)
        try:
            n = int(m.get("n_cpu_moe") or 0)
        except (TypeError, ValueError):
            n = 0
        n_spin.blockSignals(True)
        n_spin.setValue(max(1, n))
        n_spin.blockSignals(False)
        n_lbl.setVisible(mode == "layers")
        n_spin.setVisible(mode == "layers")

    def _set_if(key: str, value, only_if_present: bool = False) -> None:
        m = _mcfg()
        if only_if_present and key not in m:
            return
        if m.get(key) != value:
            patch_settings(f"{p}.{key}", value)

    def _on_mode(_i: int) -> None:
        mode = cb.currentData()
        if mode == "hybrid":
            _set_if("moe_hybrid", True)
        else:
            _set_if("moe_hybrid", False, only_if_present=True)
            if mode == "all":
                _set_if("cpu_moe", True)
            else:
                _set_if("cpu_moe", False, only_if_present=True)
                if mode == "layers":
                    try:
                        cur = int(_mcfg().get("n_cpu_moe") or 0)
                    except (TypeError, ValueError):
                        cur = 0
                    _set_if("n_cpu_moe", cur if cur > 0 else int(n_spin.value()))
                else:
                    _set_if("n_cpu_moe", 0, only_if_present=True)
        _show()

    cb.activated.connect(_on_mode)
    n_spin.editingFinished.connect(lambda: _set_if("n_cpu_moe", int(n_spin.value())))
    for k in ("moe_hybrid", "cpu_moe", "n_cpu_moe"):
        _follow_setting(f"{p}.{k}", cb, lambda _v: _show())
    _show()
    return _row(row_label("MoE Offload",
                          "Where the expert weights of a MoE model live. Hybrid and the CPU modes keep "
                          "experts in RAM; the expert cache (all / first-N modes) and the hybrid slots "
                          "put the hottest ones back on the GPU. Writes moe_hybrid / cpu_moe / n_cpu_moe.",
                          f"{p}.moe_hybrid · cpu_moe · n_cpu_moe"), host)


def _headroom_row(p: str) -> QWidget:
    """--fit's VRAM margin, entered either as free MiB (fit_target) or as the
    total the fitter may use (vram_budget_mib; argv turns it into a target
    from the card's size, and only while fit_target is unset)."""
    host = QWidget()
    h = QHBoxLayout(host)
    h.setContentsMargins(0, 0, 0, 0)
    h.setSpacing(8)
    unit = QComboBox()
    unit.addItem("Leave free (fit_target)", "fit_target")
    unit.addItem("Use at most (vram_budget_mib)", "vram_budget_mib")
    unit.setMaximumWidth(260)
    spin = QSpinBox()
    spin.setRange(0, 262144)
    spin.setSingleStep(256)
    spin.setSuffix(" MiB")
    spin.setSpecialValueText("off")
    spin.setFixedWidth(120)
    h.addWidget(unit)
    h.addWidget(spin)
    h.addStretch(1)

    def _vals() -> tuple[int, int, dict]:
        m = get_path(read_settings(), p, {}) or {}
        def _i(k):
            try:
                return int(m.get(k) or 0)
            except (TypeError, ValueError):
                return 0
        return _i("fit_target"), _i("vram_budget_mib"), m

    def _show() -> None:
        ft, vb, _ = _vals()
        key = "vram_budget_mib" if (not ft and vb) else "fit_target"
        unit.blockSignals(True)
        unit.setCurrentIndex(unit.findData(key))
        unit.blockSignals(False)
        if not spin.hasFocus():
            spin.blockSignals(True)
            spin.setValue(vb if key == "vram_budget_mib" else ft)
            spin.blockSignals(False)

    def _write() -> None:
        key = unit.currentData()
        other = "fit_target" if key == "vram_budget_mib" else "vram_budget_mib"
        _, _, m = _vals()
        v = int(spin.value())
        if m.get(key) != v and not (v == 0 and key not in m):
            patch_settings(f"{p}.{key}", v)
        # the budget only applies while fit_target is 0, so the other spelling is cleared
        if m.get(other) not in (None, 0):
            patch_settings(f"{p}.{other}", 0)

    unit.activated.connect(lambda _i: _write())
    spin.editingFinished.connect(_write)
    for k in ("fit_target", "vram_budget_mib"):
        _follow_setting(f"{p}.{k}", unit, lambda _v: _show())
    _show()
    return _row(row_label("Headroom",
                          "--fit-target: VRAM the fitter leaves free, OR the total it may use of the first "
                          "NVIDIA GPU (11878 = 11.6 GB; turned into a target from the card's size at every "
                          "start, so the same number works on any card — needs nvidia-smi and Fit Context set to On). The fitter counts "
                          "the weights, the KV cache, the draft / MTP context and the head subset. Off = "
                          "llama-server's own margin.",
                          f"{p}.fit_target · vram_budget_mib"), host)


def _load_at_startup_row() -> QWidget:
    """llamacpp.auto_start + per-model `preload` as one choice, mapped exactly as
    main.py reads them: auto_start loads the remembered model (else the default),
    `preload: true` models load regardless. A combination the choices cannot
    express shows as "Custom" and is left untouched until you pick something."""
    cb = QComboBox()
    cb.setMinimumWidth(320)

    def _state() -> tuple[bool, list[str], list[str], str]:
        snap = read_settings()
        models = get_path(snap, "llamacpp.models", {}) or {}
        pre = [m for m, c in models.items() if isinstance(c, dict) and c.get("preload")]
        return (bool(get_path(snap, "llamacpp.auto_start", False)), pre, list(models),
                str(get_path(snap, "llamacpp.default_model", "") or ""))

    def _fill() -> None:
        auto, pre, models, default = _state()
        cb.blockSignals(True)
        cb.clear()
        cb.addItem("Nothing — load on the first request", "none")
        cb.addItem("Last used model (the default model if none)", "last")
        for m in models:
            cb.addItem(f"{m}" + ("  (default)" if m == default else ""), "model:" + m)
        if not auto and not pre:
            cur = "none"
        elif auto and not pre:
            cur = "last"
        elif not auto and len(pre) == 1:
            cur = "model:" + pre[0]
        else:
            what = (["last used"] if auto else []) + pre
            cb.addItem("Custom: " + " + ".join(what), "custom")
            cur = "custom"
        cb.setCurrentIndex(max(0, cb.findData(cur)))
        cb.blockSignals(False)

    def _on(_i: int) -> None:
        kind, _, name = str(cb.currentData()).partition(":")
        if kind == "custom":
            return
        auto, pre, models, _ = _state()
        want_auto = kind == "last"
        if auto != want_auto:
            patch_settings("llamacpp.auto_start", want_auto)
        for m in models:
            want = kind == "model" and m == name
            if (m in pre) != want:
                patch_settings(f"llamacpp.models.{m.replace('.', chr(92) + '.')}.preload", want)
        _fill()

    cb.activated.connect(_on)
    # models added / removed / renamed and any preload write land on deeper
    # paths than "llamacpp.models", so match by prefix
    bus = settings_bus()

    def _on_setting(path: str) -> None:
        if (path in ("llamacpp", "llamacpp.auto_start", "llamacpp.default_model", "llamacpp.models")
                or path.startswith("llamacpp.models.")):
            try:
                if not cb.view().isVisible():
                    _fill()
            except RuntimeError:
                _gone()

    def _gone(*_a) -> None:
        try:
            bus.settingChanged.disconnect(_on_setting)
        except (RuntimeError, TypeError, SystemError):
            pass
    bus.settingChanged.connect(_on_setting)
    cb.destroyed.connect(_gone)
    _fill()
    return _row(row_label("Load at Startup",
                          "What telecode loads when it starts. 'Last used' loads the model that was active "
                          "last time (the default model if there is none); a model name loads that model.",
                          "llamacpp.auto_start · models.<m>.preload"),
                _wrap_align(cb, Qt.AlignmentFlag.AlignLeft))


def _toggle_row(path: str, label: str, help_text: str = "",
                enabled_fn: Callable[[], bool] | None = None,
                cli: str = "", default: bool = False) -> QWidget:
    """Boolean toggle row. Writes settings.json + config.reload on change.

    `default` is what an ABSENT key shows. It has to be passed explicitly for
    any setting whose code-side default is True, otherwise a fresh install
    renders the toggle off while the code behaves as on.
    """
    t = Toggle()
    t.setChecked(bool(get_path(read_settings(), path, default)))
    if enabled_fn:
        t.setEnabled(enabled_fn())

    def _on(_state: int) -> None:
        patch_settings(path, t.isChecked())
    t.stateChanged.connect(_on)
    _follow_setting(path, t, lambda v: t.isChecked() != bool(v if v is not None else default)
                    and t.setChecked(bool(v if v is not None else default)))

    return _row(row_label(label, help_text, path, cli),
                _wrap_align(t, Qt.AlignmentFlag.AlignLeft))


def _tristate_row(path: str, label: str, help_text: str = "",
                  default_text: str = "Server default") -> QWidget:
    """On / Off / unset for a flag whose absence means "let the server decide".
    Unset removes the key, so the flag is not emitted at all."""
    cb = QComboBox()
    for disp, val in ((default_text, None), ("On", True), ("Off", False)):
        cb.addItem(disp, val)
    cb.setMaximumWidth(260)

    def _shown(v: Any) -> None:
        if v is None:
            i = 0
        else:
            i = 1 if v in (True, "on", "1", 1) else 2
        if cb.currentIndex() != i:
            cb.blockSignals(True)
            cb.setCurrentIndex(i)
            cb.blockSignals(False)
    _shown(get_path(read_settings(), path))

    def _on(i: int) -> None:
        val = cb.itemData(i)
        if val is None:
            remove_path(path)
        else:
            patch_settings(path, val)
    cb.activated.connect(_on)
    _follow_setting(path, cb, _shown)
    return _row(row_label(label, help_text, path), _wrap_align(cb, Qt.AlignmentFlag.AlignLeft))


def _wrap_align(widget: QWidget, alignment) -> QWidget:
    w = QWidget()
    l = QHBoxLayout(w)
    l.setContentsMargins(0, 0, 0, 0)
    l.addWidget(widget, 0, alignment)
    l.addStretch(1)
    return w


def _follow_setting(path: str, widget: QWidget, apply: Callable[[Any], None]) -> None:
    """Keep `widget` showing `path` when something else writes it (a button on the
    same page, another row of the same key). `apply(value)` only runs when the
    widget is not being edited; a widget that was destroyed with its page drops
    its own subscription."""
    def _on(changed: str) -> None:
        if changed != path:
            return
        try:
            if not widget.hasFocus():
                apply(get_path(read_settings(), path))
        except RuntimeError:
            try:
                settings_bus().settingChanged.disconnect(_on)
            except (RuntimeError, TypeError):
                pass
    bus = settings_bus()
    bus.settingChanged.connect(_on)

    def _gone(*_args: Any) -> None:
        # the widget went away with its page: drop the subscription now instead of at the next write of this key
        try:
            bus.settingChanged.disconnect(_on)
        except (RuntimeError, TypeError):
            pass
    widget.destroyed.connect(_gone)


def _number_row(path: str, label: str,
                minimum: float, maximum: float,
                step: float = 0.01, decimals: int = 2, unit: str = "",
                help_text: str = "", cli: str = "",
                default: float | None = None) -> QWidget:
    """Numeric row (text input + slider, linked). `default` shows when the key is unset."""
    ne = NumberEditor(minimum, maximum, step, decimals, unit)
    cur = get_path(read_settings(), path, minimum if default is None else default)
    try:
        ne.setValue(float(cur))
    except (TypeError, ValueError):
        ne.setValue(float(minimum))
    ne.valueChanged.connect(lambda v: patch_settings(path, v if decimals > 0 else int(round(v))))
    # Same cap as _line_row — keep the slider track from spanning the
    # entire window on wide displays, but don't pinch it so tight that
    # the slider has nowhere to drag.
    ne.setMaximumWidth(720)

    def _shown(v: Any) -> None:
        try:
            ne.setValue(float(minimum if v is None and default is None else (default if v is None else v)))
        except (TypeError, ValueError):
            pass
    _follow_setting(path, ne, _shown)
    return _row(row_label(label, help_text, path, cli), _wrap_align(ne, Qt.AlignmentFlag.AlignLeft))


def _enum_row(path: str, label: str, options: list[tuple[str, Any]],
              help_text: str = "", *, max_width: int | None = None) -> QWidget:
    """Dropdown row. options: list of (display, value)."""
    cb = QComboBox()
    cur = get_path(read_settings(), path)
    selected = 0
    for i, (disp, val) in enumerate(options):
        cb.addItem(disp, val)
        if cur == val:
            selected = i
    cb.setCurrentIndex(selected)
    cb.currentIndexChanged.connect(
        lambda i: patch_settings(path, cb.itemData(i))
    )
    if max_width is not None:
        cb.setMaximumWidth(max_width)
    return _row(row_label(label, help_text, path), _wrap_align(cb, Qt.AlignmentFlag.AlignLeft))


def _dependent(row: QWidget, parent_paths: list[str], predicate) -> QWidget:
    """Grey-out `row` whenever predicate(*current_parent_values) is False.

    Subscribes to the settings bus so the disabled state tracks live edits
    (made via the same tray UI, via patch_settings from anywhere, or via
    direct settings.json writes routed through the same helpers).

    `predicate` receives one positional arg per parent_path, in order.
    """

    def _evaluate() -> None:
        snap = read_settings()
        try:
            vals = [get_path(snap, p) for p in parent_paths]
            enabled = bool(predicate(*vals))
        except Exception:
            enabled = True
        row.setEnabled(enabled)

    bus = settings_bus()

    def _on_change(path: str) -> None:
        # Cheap match: re-evaluate only when one of our parents (or a
        # subpath of it) changed.
        for p in parent_paths:
            if path == p or path.startswith(p + ".") or p.startswith(path + "."):
                try:
                    _evaluate()
                except RuntimeError:      # the row went away with its form
                    _gone()
                return

    def _gone(*_a) -> None:
        try:
            bus.settingChanged.disconnect(_on_change)
        except (RuntimeError, TypeError, SystemError):
            pass

    bus.settingChanged.connect(_on_change)
    row.destroyed.connect(_gone)
    _evaluate()
    # Cache the disconnect lambda on the widget so it can be cleaned up by
    # Qt's garbage collector when the row is reparented away.
    row._dep_disconnect = lambda: bus.settingChanged.disconnect(_on_change)  # type: ignore[attr-defined]
    return row


def _cpu_detect_row() -> QWidget:
    """'Detect CPU cores' — reads which logical CPUs are performance cores and
    offers masks for them. Nothing is written until one of the two buttons is
    clicked; the current values are shown next to the result."""
    from llamacpp import cpu_topology
    mono = "font-family: 'JetBrains Mono', Consolas, monospace;"

    detect_btn = QPushButton("Detect CPU cores")
    p_btn = QPushButton("Use P-cores for decode")
    all_btn = QPushButton("Use all cores for batch")
    p_btn.setEnabled(False)
    all_btn.setEnabled(False)

    result = QLabel("Not detected yet.")
    result.setWordWrap(True)
    result.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    result.setStyleSheet(f"color: {FG}; {mono} font-size: 11px;")
    current = QLabel()
    current.setWordWrap(True)
    current.setStyleSheet(f"color: {FG_MUTE}; {mono} font-size: 11px;")

    info: dict[str, Any] = {}

    def _show_current(changed: str = "llamacpp.cpu_") -> None:
        if not changed.startswith("llamacpp.cpu_"):
            return
        try:
            snap = read_settings()
            current.setText(
                f"current: CPU Mask {get_path(snap, 'llamacpp.cpu_mask', '') or '(empty)'}   "
                f"Strict {'on' if get_path(snap, 'llamacpp.cpu_strict', False) else 'off'}   "
                f"CPU Mask (batch) {get_path(snap, 'llamacpp.cpu_mask_batch', '') or '(empty)'}")
        except RuntimeError:             # label destroyed with its page
            try:
                settings_bus().settingChanged.disconnect(_show_current)
            except (RuntimeError, TypeError):
                pass
    _show_current()
    settings_bus().settingChanged.connect(_show_current)

    def _detect() -> None:
        info.clear()
        info.update(cpu_topology.detect())
        text = cpu_topology.describe(info)
        if not info["hybrid"]:
            text += "\nNot a hybrid CPU: nothing to pin."
        result.setText(text)
        p_btn.setEnabled(bool(info["hybrid"]))
        all_btn.setEnabled(True)

    def _use_p() -> None:
        if info.get("hybrid"):
            patch_settings("llamacpp.cpu_mask", info["performance_mask_hex"])
            patch_settings("llamacpp.cpu_strict", True)

    def _use_all() -> None:
        if info:
            patch_settings("llamacpp.cpu_mask_batch", cpu_topology.all_cpus_mask())

    detect_btn.clicked.connect(_detect)
    p_btn.clicked.connect(_use_p)
    all_btn.clicked.connect(_use_all)

    box = QWidget()
    bl = QVBoxLayout(box)
    bl.setContentsMargins(0, 0, 0, 0)
    bl.setSpacing(8)
    btns = QWidget()
    btl = QHBoxLayout(btns)
    btl.setContentsMargins(0, 0, 0, 0)
    btl.setSpacing(8)
    for b in (detect_btn, p_btn, all_btn):
        btl.addWidget(b)
    btl.addStretch(1)
    bl.addWidget(btns)
    bl.addWidget(result)
    bl.addWidget(current)
    return _row(row_label("Detect CPU cores",
                          "Reads which logical CPUs are performance (P) and efficiency (E) cores. "
                          "'Use P-cores for decode' writes CPU Mask = the P-core mask and turns CPU Strict on; "
                          "'Use all cores for batch' writes CPU Mask (batch) = every core, so prompt "
                          "processing is not limited to the P-cores. Nothing is changed until you click one. "
                          "Restart the model to apply."),
                box)


def _gguf_inspector_card(p: str) -> QWidget:
    """'Inspect GGUF' for the model whose settings live under `p` — a read-only
    summary of the file's header (architecture, layers, experts, quant sizes) and,
    for MoE models, a suggested starting cache size. The suggestion is written
    only when 'Apply suggested cache size' is clicked."""
    import threading
    from PySide6.QtCore import QObject, Signal as _Signal
    from PySide6.QtWidgets import QPlainTextEdit

    class _Bridge(QObject):
        done = _Signal(object)           # summary dict, or an error string

    bridge = _Bridge()
    card, body = _card("GGUF Inspector",
                       "Reads the header of this model's GGUF (not the weights) and sizes its parts. "
                       "For MoE models it suggests a starting expert-cache size from the VRAM free right now.")
    inspect_btn = QPushButton("Inspect GGUF")
    apply_btn = QPushButton("Apply suggested cache size")
    apply_btn.setEnabled(False)
    mtp_btn = QPushButton("MTP layer to CPU")
    mtp_btn.setEnabled(False)
    scan_btn = QPushButton("Scan MoE & Super Weights")
    mtp_blocks: dict[str, int] = {}
    out = QPlainTextEdit()
    out.setReadOnly(True)
    out.setStyleSheet(
        f"background: {BG_ELEV}; color: {FG}; border: 1px solid {BORDER}; "
        f"border-radius: 6px; font-family: 'JetBrains Mono', Consolas, monospace; font-size: 11px;")
    out.setVisible(False)   # appears with the first result, sized to it
    suggestion: dict[str, Any] = {}

    def _show(text: str) -> None:
        out.setPlainText(text)
        _fit_text_box(out)
        out.setVisible(True)

    def _run(path: str, ctx: int) -> None:
        try:
            from llamacpp import gguf_info
            bridge.done.emit(gguf_info.summarize(path, ctx_size=ctx or None))
        except Exception as exc:
            bridge.done.emit(f"Could not read the GGUF: {exc}")

    def _finish(res: Any) -> None:
        inspect_btn.setEnabled(True)
        suggestion.clear()
        mtp_blocks.clear()
        mtp_btn.setEnabled(False)
        if isinstance(res, str):
            _show(res)
            apply_btn.setEnabled(False)
            return
        from llamacpp import gguf_info
        _show(gguf_info.format_summary(res))
        sg = res.get("suggested")
        if sg:
            suggestion.update(sg)
        apply_btn.setEnabled(bool(sg))
        mtp_blocks.update(res.get("mtp_blocks") or {})
        mtp_btn.setEnabled(bool(mtp_blocks))

    bridge.done.connect(_finish)

    def _inspect() -> None:
        from llamacpp import config as _lcfg
        snap = read_settings()
        raw = str(get_path(snap, f"{p}.path", "") or "").strip()
        if not raw:
            _show("This model has no GGUF Path set.")
            return
        try:
            ctx = int(float(get_path(snap, f"{p}.ctx_size", 0) or 0))
        except (TypeError, ValueError):
            ctx = 0
        inspect_btn.setEnabled(False)
        apply_btn.setEnabled(False)
        _show("Reading…")
        _path_ctx = (_lcfg.resolve_path(raw), ctx)
        submit(lambda: _run(*_path_ctx))

    def _apply() -> None:
        if suggestion:
            # the suggested size was computed with every expert layer on the CPU: set that, or the cache and the GPU experts overcommit the VRAM
            if suggestion.get("n_moe_layers"):
                patch_settings(f"{p}.n_cpu_moe", int(suggestion["n_moe_layers"]))
            patch_settings(f"{p}.moe_cache_mib", int(suggestion["moe_cache_mib"]))

    def _mtp_to_cpu() -> None:
        # one override_tensor entry per MTP block: the whole block stays in RAM, the main model is untouched
        cur = str(get_path(read_settings(), f"{p}.override_tensor", "") or "").strip()
        have = [x.strip() for x in cur.split(",") if x.strip()]
        for blk in mtp_blocks:
            entry = rf"^blk\.{blk}\.=CPU"
            if entry not in have:
                have.append(entry)
        patch_settings(f"{p}.override_tensor", ",".join(have))

    def _scan_moe() -> None:
        from llamacpp import config as _lcfg
        snap = read_settings()
        raw = str(get_path(snap, f"{p}.path", "") or "").strip()
        if not raw:
            _show("This model has no GGUF Path set.")
            return
        scan_btn.setEnabled(False)
        _show("Scanning GGUF tensors for MoE dead experts & Super Weights…")
        fpath = _lcfg.resolve_path(raw)

        def _worker() -> None:
            try:
                from tools.moe_scanner import scan_gguf
                rep = scan_gguf(fpath, top_n=10)
                lines = [
                    f"MoE & Super Weight Scan: {rep['architecture']} (experts={rep['expert_count']}, scanned={rep['tensors_scanned']})",
                    f"Super Weight Outliers: {len(rep['super_weight_outliers'])}",
                ]
                for o in rep["super_weight_outliers"][:6]:
                    lines.append(f"  ! {o['tensor']} exp={o['expert']} ratio={o['outlier_ratio']}x rms={o['rms']}")
                lines.append(f"Dead/Cold Experts: {len(rep['dead_experts'])}")
                for d in rep["dead_experts"][:6]:
                    lines.append(f"  - {d['tensor']} exp={d['expert']} rms={d['rms']} (med={d['layer_median_rms']})")
                lines.append("Top Bit-Sensitive Tensors:")
                for s in rep["top_bit_sensitive"][:6]:
                    lines.append(f"  * {s['tensor']} sens={s['bit_sensitivity']} ({s['type']})")
                bridge.done.emit("\n".join(lines))
            except Exception as exc:
                bridge.done.emit(f"MoE scan failed: {exc}")
            finally:
                scan_btn.setEnabled(True)

        submit(_worker)

    inspect_btn.clicked.connect(_inspect)
    apply_btn.clicked.connect(_apply)
    mtp_btn.clicked.connect(_mtp_to_cpu)
    scan_btn.clicked.connect(_scan_moe)
    btns = QWidget()
    bl = QHBoxLayout(btns)
    bl.setContentsMargins(0, 0, 0, 0)
    bl.setSpacing(8)
    bl.addWidget(inspect_btn)
    bl.addWidget(apply_btn)
    bl.addWidget(mtp_btn)
    bl.addWidget(scan_btn)
    bl.addStretch(1)
    body.addWidget(btns)
    body.addWidget(out)
    card._bridge = bridge                # keep the signal object alive with the card
    return card


def _model_load_card(window, p: str, key: str) -> QWidget:
    """How this model is read from disk (patch 0004): the fast loader switch, its readers and read size, and
    'Benchmark & tune', which loads the model once per setting (no other model loaded meanwhile) and writes the
    fastest into the settings. The text shows the benchmark table and what the last real load achieved."""
    import threading
    from PySide6.QtCore import QObject, Signal as _Signal
    from PySide6.QtWidgets import QPlainTextEdit

    class _Bridge(QObject):
        line = _Signal(str)     # a progress line from the benchmark thread
        done = _Signal(object)  # the benchmark's result dict

    bridge = _Bridge()
    card, body = _card("Model Load",
                       "How the weights are read from disk: parallel unbuffered reads at the drive's full speed, nothing "
                       "left in the file cache after unload. Benchmark & tune finds the fastest readers and read size "
                       "for this model on its drive; 0 = llama-server picks them while it loads.",
                       patch="0007-fast-load-and-cpu-kernels")
    body.addWidget(_shown_when(
        _enum_row_strs(f"{p}.table_memory", "N-gram Table",
                       [("(manual: Load Mode / Large Table Reading)", ""),
                        ("On disk: least RAM, full speed", "disk"),
                        ("In RAM: no disk reads while running", "ram"),
                        ("In RAM, locked: steady when RAM is short", "locked")],
                       "Where this model's lookup table (over 4 GiB, CPU only) lives. Sets load mode, table "
                       "reading and the CPU override together. On disk = about 11 GB less RAM at the same speed."),
        [f"{p}.path"], lambda pth: _has_lookup_table(pth, key)))
    on = lambda v: v is not False and v != 0
    body.addWidget(_toggle_row(f"{p}.fast_load", "Fast Loader",
                               "Read the weights with parallel unbuffered workers (LLAMA_FAST_READ). Off = llama.cpp's "
                               "ordinary single-thread reader, which also leaves the file in Windows' cache.", default=True))
    body.addWidget(_dependent(
        _number_row(f"{p}.load_readers", "Readers", 0, 32, 1, 0, "",
                    "Parallel read workers (LLAMA_FAST_READ_THREADS). 0 = tuned during each load (starts at 4, up to 8).",
                    default=0),
        [f"{p}.fast_load"], on))
    body.addWidget(_dependent(
        _number_row(f"{p}.load_chunk_mb", "Read Size", 0, 256, 8, 0, "MiB",
                    "Size of one read (LLAMA_FAST_READ_CHUNK_MB). 0 = 32 MiB.", default=0),
        [f"{p}.fast_load"], on))

    out = QPlainTextEdit()
    out.setReadOnly(True)
    out.setStyleSheet(
        f"background: {BG_ELEV}; color: {FG}; border: 1px solid {BORDER}; "
        f"border-radius: 6px; font-family: 'JetBrains Mono', Consolas, monospace; font-size: 11px;")
    out.textChanged.connect(lambda: _fit_text_box(out))

    def _summary() -> str:
        try:
            from llamacpp import load_bench
            return load_bench.format_summary(key)
        except Exception as exc:  # noqa: BLE001
            return f"(no load data: {exc})"

    out.setPlainText(_summary())
    bench_btn = QPushButton("Benchmark && tune")
    bench_btn.setProperty("class", "primary")
    stop_btn = QPushButton("Stop")
    stop_btn.setEnabled(False)
    auto_btn = QPushButton("Reset to auto")
    auto_btn.setProperty("class", "ghost")
    refresh_btn = QPushButton("Refresh")
    refresh_btn.setProperty("class", "ghost")
    stop_flag = threading.Event()

    def _line(s: str) -> None:
        out.appendPlainText(s)

    def _done(res: Any) -> None:
        bench_btn.setEnabled(True)
        stop_btn.setEnabled(False)
        if isinstance(res, dict) and res.get("ok"):
            patch_settings(f"{p}.load_readers", int(res["best"]["readers"]))
            patch_settings(f"{p}.load_chunk_mb", int(res["best"]["chunk_mb"]))
            out.setPlainText(_summary() + "\n\nSaved: the next load uses "
                             f"{res['best']['readers']} readers x {res['best']['chunk_mb']} MiB.")
        else:
            err = res.get("error") if isinstance(res, dict) else str(res)
            out.appendPlainText(f"\nBenchmark not finished: {err}")

    bridge.line.connect(_line)
    bridge.done.connect(_done)

    def _bench() -> None:
        loop = getattr(window, "bot_loop", None)
        if loop is None:
            out.setPlainText("telecode's event loop is not running.")
            return
        info = ("Benchmark & tune unloads the model that is running now and loads this one once per setting "
                "(9 settings + 2 repeats; about 10-15 s each for a 20 GB model). Requests that arrive meanwhile "
                "wait until it is done.\n\nStart?")
        if QMessageBox.question(card, "Benchmark model load", info,
                                QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel) != QMessageBox.StandardButton.Ok:
            return
        stop_flag.clear()
        bench_btn.setEnabled(False)
        stop_btn.setEnabled(True)
        out.setPlainText("Waiting for running requests, then unloading the current model...")

        async def _do():
            try:
                from process import get_supervisor
                from llamacpp import load_bench
                sup = await get_supervisor()
                res = await sup.run_exclusive(load_bench.benchmark, key, bridge.line.emit, stop_flag.is_set)
            except Exception as exc:  # noqa: BLE001
                res = {"ok": False, "error": str(exc)}
            bridge.done.emit(res)
        schedule(loop, _do())

    def _auto() -> None:
        patch_settings(f"{p}.load_readers", 0)
        patch_settings(f"{p}.load_chunk_mb", 0)
        out.setPlainText(_summary() + "\n\nReaders and read size back to automatic.")

    bench_btn.clicked.connect(_bench)
    stop_btn.clicked.connect(lambda: (stop_flag.set(), out.appendPlainText("Stopping after the current load...")))
    auto_btn.clicked.connect(_auto)
    refresh_btn.clicked.connect(lambda: out.setPlainText(_summary()))
    btns = QWidget()
    bl = QHBoxLayout(btns)
    bl.setContentsMargins(0, 0, 0, 0)
    bl.setSpacing(8)
    for b in (bench_btn, stop_btn, auto_btn, refresh_btn):
        bl.addWidget(b)
    bl.addStretch(1)
    body.addWidget(btns)
    body.addWidget(out)
    card._bridge = bridge  # keep the signal object alive with the card
    return card


def _has_spec(spec_value, *names: str) -> bool:
    """True if any of `names` is in the comma-separated spec_type value."""
    if not spec_value:
        return False
    active = {s.strip() for s in str(spec_value).split(",") if s.strip()}
    return any(n in active for n in names)


def _spec_value_is_active(spec_value) -> bool:
    """True iff spec_type is set to something other than empty/none."""
    raw = str(spec_value or "").strip().lower()
    if not raw:
        return False
    active = {s.strip() for s in raw.split(",") if s.strip()}
    return bool(active - {"none"})


_MUTEX_REGISTERED: set[tuple[str, ...]] = set()


def _mutex_bools(path_a: str, path_b: str) -> None:
    """Bind two boolean settings so turning one ON clears the other.

    Fires through the settings bus so the cross-clear works regardless of
    which UI control did the write. Idempotent — wires the listener at
    most once per (path_a, path_b) pair.
    """
    key = (path_a, path_b)
    if key in _MUTEX_REGISTERED:
        return
    _MUTEX_REGISTERED.add(key)

    bus = settings_bus()
    _busy = {"on": False}

    def _on_change(path: str) -> None:
        if _busy["on"]:
            return
        snap = read_settings()
        if path == path_a and bool(get_path(snap, path_a)):
            if bool(get_path(snap, path_b)):
                _busy["on"] = True
                try:
                    patch_settings(path_b, False)
                finally:
                    _busy["on"] = False
        elif path == path_b and bool(get_path(snap, path_b)):
            if bool(get_path(snap, path_a)):
                _busy["on"] = True
                try:
                    patch_settings(path_a, False)
                finally:
                    _busy["on"] = False

    bus.settingChanged.connect(_on_change)


def _mutex_spec_default_vs_type(sd_path: str = "llamacpp.spec_default", st_path: str = "llamacpp.spec_type") -> None:
    """spec_default ↔ spec_type checkboxes: enabling one clears the other.

    - spec_default=true → write spec_type="none"
    - spec_type becomes non-empty/non-none → write spec_default=false
    """
    key = (sd_path, st_path)
    if key in _MUTEX_REGISTERED:
        return
    _MUTEX_REGISTERED.add(key)

    bus = settings_bus()
    _busy = {"on": False}

    def _on_change(path: str) -> None:
        if _busy["on"]:
            return
        snap = read_settings()
        sd = bool(get_path(snap, sd_path))
        st = get_path(snap, st_path)
        if path == sd_path and sd and _spec_value_is_active(st):
            _busy["on"] = True
            try:
                patch_settings(st_path, "none")
            finally:
                _busy["on"] = False
        elif path == st_path and _spec_value_is_active(st) and sd:
            _busy["on"] = True
            try:
                patch_settings(sd_path, False)
            finally:
                _busy["on"] = False

    bus.settingChanged.connect(_on_change)


_SPEC_TYPE_OPTIONS: list[tuple[str, str, str]] = [
    # (key, display, tooltip)
    ("draft-simple",   "draft-simple",   "Standard speculative decoding with a small draft model."),
    ("draft-eagle3",   "draft-eagle3",   "EAGLE-3 tree-based draft. Needs an EAGLE-trained draft model."),
    ("draft-mtp",      "draft-mtp",      "Multi-Token Prediction heads built into the main model (Qwen3-Next / DeepSeek-V3). No draft model needed."),
    ("ngram-simple",   "ngram-simple",   "Prompt-lookup n-gram (cheapest; no draft model)."),
    ("ngram-map-k",    "ngram-map-k",    "Map-keyed n-gram variant."),
    ("ngram-map-k4v",  "ngram-map-k4v",  "Map-keyed n-gram with 4-value buckets."),
    ("ngram-mod",      "ngram-mod",      "Modular n-gram lookup, fits well alongside draft-mtp."),
    ("ngram-cache",    "ngram-cache",    "On-disk n-gram cache. Requires --lookup-cache-static/dynamic."),
    ("ngram-suffix",   "ngram-suffix",   "PATCHED BUILD (0005): continues the longest earlier match of the current suffix, in the request and in "
                                         "a history of earlier outputs; tried before the other drafters. Strong on agent loops and edits."),
]


def _spec_type_multi_row(path: str, label: str) -> QWidget:
    """Multi-select Spec Type. Serializes the selected checkboxes back to
    `settings[path]` as a comma-joined string (v9243+ --spec-type accepts a
    comma-separated list). Empty selection → "none"."""
    from PySide6.QtWidgets import QCheckBox, QGridLayout, QWidget as _W

    raw = str(get_path(read_settings(), path, "") or "").strip()
    selected: set[str] = set()
    if raw and raw.lower() != "none":
        selected = {s.strip() for s in raw.split(",") if s.strip()}

    host = _W()
    grid = QGridLayout(host)
    grid.setContentsMargins(0, 0, 0, 0)
    grid.setHorizontalSpacing(18)
    grid.setVerticalSpacing(4)

    boxes: list[tuple[str, QCheckBox]] = []

    def _commit() -> None:
        active = [k for k, cb in boxes if cb.isChecked()]
        patch_settings(path, ",".join(active) if active else "none")

    cols = 2
    for i, (key, disp, tip) in enumerate(_SPEC_TYPE_OPTIONS):
        cb = QCheckBox(disp)
        cb.setChecked(key in selected)
        cb.setToolTip(tip)
        cb.stateChanged.connect(lambda _s: _commit())
        boxes.append((key, cb))
        grid.addWidget(cb, i // cols, i % cols)

    help_text = ("--spec-type. Tick zero or more strategies — v9243+ stacks comma-separated values. "
                 "Tick nothing = 'none'. Use 'Spec Default' below to let the server auto-pick instead.")
    return _row(row_label(label, help_text, path, "--spec-type"), host)


def _idle_unload_row(path: str, default_sec: int = 300) -> QWidget:
    """Auto-unload composite: [Enabled] + [N s spinbox]. Stores one int:
        0          → disabled
        > 0        → unload after N seconds
    The last nonzero value is remembered across checkbox toggles so
    turning Auto-Unload off → on restores the previous duration."""
    from PySide6.QtWidgets import QCheckBox, QSpinBox, QWidget as _W
    cur = int(get_path(read_settings(), path, 0) or 0)
    w = _W()
    l = QHBoxLayout(w); l.setContentsMargins(0, 0, 0, 0); l.setSpacing(10)

    cb = QCheckBox("Auto-Unload")
    cb.setChecked(cur > 0)
    sp = QSpinBox()
    sp.setRange(1, 86400)
    sp.setSingleStep(30)
    sp.setSuffix(" s")
    sp.setEnabled(cur > 0)
    sp.setValue(cur if cur > 0 else default_sec)

    state = {"remembered": cur if cur > 0 else default_sec}

    def _on_spin(v: int) -> None:
        state["remembered"] = int(v)
        if cb.isChecked():
            patch_settings(path, int(v))
    sp.valueChanged.connect(_on_spin)

    def _on_cb(checked: bool) -> None:
        sp.setEnabled(checked)
        patch_settings(path, int(state["remembered"]) if checked else 0)
    cb.toggled.connect(_on_cb)

    l.addWidget(cb); l.addWidget(sp); l.addStretch(1)
    return w


# ══════════════════════════════════════════════════════════════════════
# Dispatch
# ══════════════════════════════════════════════════════════════════════

def build(section_id: str, window) -> QWidget:
    """Build a page. A builder may be a generator: it yields the (empty) page
    first and then `yield`s between cards, and the rest is filled in time
    slices on the event loop (qt_bg.drive) so the window never freezes while
    a big page is constructed."""
    import inspect as _inspect
    fn = _BUILDERS.get(section_id)
    if fn is None:
        return _placeholder(section_id)
    res = fn(window)
    if _inspect.isgenerator(res):
        page = next(res)
        drive(res, owner=page, first_now=False)
        return page
    return res


def _placeholder(name: str) -> QWidget:
    scroll, _, layout = _page()
    layout.addWidget(QLabel(f"Section '{name}' — coming soon"))
    layout.addStretch(1)
    return scroll


# ══════════════════════════════════════════════════════════════════════
# Status
# ══════════════════════════════════════════════════════════════════════

class _StatusPill(QLabel):
    """One pill of the window's status strip. Duck-types the old status tile
    (set_state / set_value / set_sub / set_viz) so the _refresh_* helpers
    below drive it unchanged; the detail line goes in the tooltip."""

    _COLORS = {"ok": OK, "warn": WARN, "err": ERR, "mute": FG_MUTE}

    def __init__(self, title: str) -> None:
        super().__init__()
        self._title, self._state, self._value = title, "mute", "—"
        self.setTextFormat(Qt.TextFormat.RichText)
        self.setStyleSheet(f"QLabel {{ background: {BG_CARD}; border: 1px solid {BORDER};"
                           f" border-radius: 10px; padding: 2px 10px; font-size: 11px; }}")
        self._render()

    def _render(self) -> None:
        c = self._COLORS.get(self._state, FG_MUTE)
        v = self._value if len(self._value) <= 28 else self._value[:27] + "…"
        self.setText(f"<span style='color:{c}'>●</span>&nbsp;"
                     f"<span style='color:{FG_DIM}'>{self._title}</span>&nbsp;"
                     f"<span style='color:{FG}'>{html_escape(v)}</span>")

    def set_state(self, state: str) -> None:
        self._state = state
        self._render()

    def set_value(self, text: str) -> None:
        if text and text[0] in "●○":
            text = text[1:].lstrip()
        self._value = text or "—"
        self._render()

    def set_sub(self, text: str) -> None:
        self.setToolTip(text or "")

    def set_viz(self, widget: QWidget | None) -> None:
        if widget is not None:          # the strip has no room for charts
            widget.deleteLater()


def build_status_strip() -> QFrame:
    """Live pills for llama.cpp / proxy / MCP / sessions / DocGraph / Telegram,
    shown under the window's title bar (this used to be the Status page).
    The window calls `.refresh()` every second."""
    strip = QFrame()
    strip.setObjectName("statusstrip")
    strip.setStyleSheet(f"QFrame#statusstrip {{ background: {BG}; border-bottom: 1px solid {BORDER}; }}")
    h = QHBoxLayout(strip)
    h.setContentsMargins(12, 5, 12, 5)
    h.setSpacing(8)
    pills: dict[str, _StatusPill] = {}
    for key, label in (("llama", "llama.cpp"), ("proxy", "Proxy"), ("mcp", "MCP"),
                       ("sessions", "Sessions"), ("docgraph", "DocGraph"), ("telegram", "Telegram")):
        pills[key] = _StatusPill(label)
        h.addWidget(pills[key])
    h.addStretch(1)

    def refresh() -> None:
        try:
            st = build_status()
        except Exception as exc:
            log.debug("status strip: build_status failed: %s", exc)
            return
        for key, fn, arg in (("llama", _refresh_llama, st.get("llama", {})),
                             ("proxy", _refresh_proxy, st.get("proxy", {})),
                             ("mcp", _refresh_mcp, st.get("mcp", {})),
                             ("sessions", _refresh_sessions, st.get("sessions", [])),
                             ("docgraph", _refresh_docgraph, st.get("docgraph", {}))):
            try:
                fn(pills[key], arg)
            except Exception as exc:
                log.debug("status strip: %s failed: %s", key, exc)
        try:
            _refresh_telegram(pills["telegram"])
        except Exception as exc:
            log.debug("status strip: telegram failed: %s", exc)

    strip.refresh = refresh  # type: ignore[attr-defined]
    refresh()
    return strip


# ── Per-section refreshers ────────────────────────────────────────────────

def _refresh_llama(tile: _StatusPill, llama: dict) -> None:
    if not llama.get("enabled"):
        tile.set_state("mute")
        tile.set_value("○ Disabled")
        tile.set_sub("")
        tile.set_viz(None)
        return
    if llama.get("alive"):
        tile.set_state("ok")
        tile.set_value(f"● {llama.get('active_model', '—')}")
        bits = []
        inflight = int(llama.get("inflight", 0) or 0)
        if inflight:
            bits.append(f"{inflight} in-flight")
        else:
            bits.append("Ready")
        tile.set_sub(" · ".join(bits))
        # (the pill has no room for the auto-unload bar; building it every
        # second only to discard it cost the Qt thread time)
        tile.set_viz(None)
    else:
        tile.set_state("mute")
        tile.set_value("○ Idle")
        tile.set_sub("Loads on first request")
        tile.set_viz(None)


def _refresh_proxy(tile: _StatusPill, proxy: dict) -> None:
    if not proxy.get("enabled"):
        tile.set_state("mute")
        tile.set_value("○ Disabled")
        tile.set_sub("")
        tile.set_viz(None)
        return
    tile.set_state("ok")
    tile.set_value(f"● :{proxy.get('port', '?')}")
    tile.set_sub("")
    tile.set_viz(None)


def _refresh_mcp(tile: _StatusPill, mcp: dict) -> None:
    if not mcp.get("enabled"):
        tile.set_state("mute")
        tile.set_value("○ Disabled")
        tile.set_sub("")
        tile.set_viz(None)
        return
    tile.set_state("ok")
    tile.set_value(f"● :{mcp.get('port', '?')}")
    tools = mcp.get("registered_tools", []) or []
    tile.set_sub(f"{len(tools)} tools registered")
    tile.set_viz(None)


def _refresh_sessions(tile: _StatusPill, sessions: list[dict]) -> None:
    alive = sum(1 for s in sessions if s.get("alive"))
    total = len(sessions)
    if total == 0:
        tile.set_state("mute")
    else:
        tile.set_state("ok" if alive else "warn")
    tile.set_value(f"{alive} / {total}")
    tile.set_sub("Active / Total")
    tile.set_viz(None)


def _model_chip(label: str, loaded: bool, idle_for: float,
                 unload_after: float) -> QWidget:
    """One model indicator chip: [● EMB · 12s] when loaded, [○ EMB · idle]
    when not. `idle_for` is seconds since last use; `unload_after` is the
    configured threshold (0 = never)."""
    chip = QWidget()
    h = QHBoxLayout(chip)
    h.setContentsMargins(6, 1, 8, 1); h.setSpacing(5)
    dot = QLabel("●" if loaded else "○")
    dot.setStyleSheet(
        f"color: {OK if loaded else FG_MUTE}; font-size: 9px;"
    )
    name = QLabel(label)
    name.setStyleSheet(
        f"color: {FG_DIM}; font-size: 10px; letter-spacing: 0.5px; font-weight: 600;"
    )
    if loaded:
        if unload_after > 0:
            remaining = max(0.0, unload_after - idle_for)
            tail = f"unload in {int(remaining)}s" if remaining > 0 else "unloading…"
        else:
            tail = f"idle {int(idle_for)}s" if idle_for >= 1 else "active"
    else:
        tail = "not loaded"
    sub = QLabel(tail)
    sub.setStyleSheet(f"color: {FG_MUTE}; font-size: 10px;")
    h.addWidget(dot); h.addWidget(name); h.addWidget(sub)
    chip.setStyleSheet(
        f"QWidget {{ background: {BG_ELEV}; border: 1px solid {BORDER}; "
        f"border-radius: 3px; }}"
    )
    return chip


def _make_model_chips(models: dict) -> QWidget | None:
    """Two-chip row for the docgraph tile viz slot: one for embeddings,
    one for the reranker. `models` is the `/api/admin/models_status`
    payload — None means the host is unreachable."""
    if not models:
        return None

    def _agg(entries: list, threshold: float) -> tuple[bool, float, float]:
        # Aggregate across pooled instances (usually 1 per class).
        # `loaded` = any loaded; `idle_for` = smallest idle age among
        # loaded entries (most-recently-used wins).
        loaded = any(bool(e.get("loaded")) for e in entries)
        idle_for = 0.0
        if loaded:
            candidates = [float(e.get("idle_for_sec", 0) or 0)
                          for e in entries if e.get("loaded")]
            if candidates:
                idle_for = min(candidates)
        return loaded, idle_for, float(threshold or 0.0)

    embed_entries  = list(models.get("embed",  []) or [])
    rerank_entries = list(models.get("rerank", []) or [])
    e_loaded, e_idle, e_after = _agg(embed_entries,
                                     models.get("embed_unload_after", 0))
    r_loaded, r_idle, r_after = _agg(rerank_entries,
                                     models.get("rerank_unload_after", 0))

    row = QWidget()
    h = QHBoxLayout(row)
    h.setContentsMargins(0, 0, 0, 0); h.setSpacing(6)
    h.addWidget(_model_chip("EMB",  e_loaded, e_idle, e_after))
    h.addWidget(_model_chip("RRK",  r_loaded, r_idle, r_after))
    h.addStretch(1)
    return row


def _refresh_docgraph(tile: _StatusPill, dg: dict) -> None:
    host = (dg.get("host") or {}) if isinstance(dg, dict) else {}
    if not host.get("enabled") and not host.get("alive"):
        tile.set_state("mute")
        tile.set_value("○ Disabled")
        tile.set_sub("")
        tile.set_viz(None)
        return
    err = host.get("last_error")
    alive = bool(host.get("alive"))
    if alive:
        tile.set_state("ok")
        tile.set_value(f"● :{host.get('port', '?')}")
    elif err:
        tile.set_state("err")
        tile.set_value("✗ Failed")
    else:
        tile.set_state("warn")
        tile.set_value("○ Stopped")

    # Roots total comes from the configured settings (since the live host
    # status doesn't carry the slug list — keeps this widget independent
    # of an HTTP probe).
    roots = list(get_path(read_settings(), "docgraph.roots", []) or [])
    roots = [r for r in roots if isinstance(r, dict) and (r.get("path") or "").strip()]
    n_roots = len(roots)
    n_watch = sum(1 for r in roots if r.get("watch"))
    bridged = int(host.get("bridged", 0) or 0)
    bits = []
    if n_roots:
        bits.append(f"{n_roots} root{'s' if n_roots != 1 else ''}")
    if n_watch:
        bits.append(f"{n_watch} watching")
    if bridged:
        bits.append(f"{bridged} tools bridged")
    if err and not alive:
        bits = [err]
    tile.set_sub(" · ".join(bits) if bits else ("alive" if alive else ""))

    # Embed + rerank load indicators come from /api/admin/models_status
    # (TTL-cached in docgraph/process.py). Only meaningful when the host
    # is alive — when it isn't, the probe returns None and we skip.
    tile.set_viz(_make_model_chips(dg.get("models")) if alive else None)


def _refresh_telegram(tile: _StatusPill) -> None:
    try:
        from bot.supervisor import status_snapshot
        snap = status_snapshot()
    except Exception:
        snap = {}
    alive = bool(snap.get("alive"))
    err   = snap.get("last_error") or ""
    if alive:
        tile.set_state("ok")
        tile.set_value("Polling")
        tile.set_sub("Receiving updates")
    elif err:
        tile.set_state("err")
        tile.set_value("Error")
        tile.set_sub(err[:80])
    else:
        tile.set_state("mute")
        tile.set_value("Stopped")
        tile.set_sub("Start via tray or settings")
    tile.set_viz(None)


# ══════════════════════════════════════════════════════════════════════
# llama.cpp
# ══════════════════════════════════════════════════════════════════════

# GPU vendor / CUDA major for the updater's auto-detect: nvidia-smi, seconds.
# The hardware does not change while telecode runs, so once is enough.
_DETECTED_VARIANT = None


def _detected_variant() -> BgValue:
    global _DETECTED_VARIANT
    if _DETECTED_VARIANT is None:
        from llamacpp import updater as _u
        _DETECTED_VARIANT = BgValue(_u.detect_variant, ttl=float("inf"), key="updater.detect_variant")
    return _DETECTED_VARIANT


def _installed_build_info() -> dict:
    """llama-server --version + the patch marker (hashes the installed files):
    seconds — worker thread only."""
    from llamacpp import updater as _u
    info: dict = {"version": _u.installed_version(), "install_dir": str(_u.install_dir()), "patch": {}}
    try:
        from llamacpp import patcher as _patcher
        info["patch"] = _patcher.installed_patch_info()
    except Exception as exc:
        log.debug("patch-state lookup for updater card failed: %s", exc)
    return info


def _llama_updater_card(window) -> QWidget:
    """Updater card — check GitHub releases + overlay new binaries.

    Variant: auto-detected on first open (saved to llamacpp.update.variant)
    with a dropdown for manual override. "Check for Updates" pulls the
    latest release info; "Update Now" downloads the matched zip and
    overlays it onto the directory containing llamacpp.binary, backing
    up any overwritten files into a per-install .bak-<ts>/ folder.
    """
    from PySide6.QtCore import QObject, Signal as _Signal
    from llamacpp import updater as upd

    class _UpdBridge(QObject):
        status = _Signal(str, float)        # message, ratio (0..1)
        check_done = _Signal(dict)          # {ok, tag, build, asset_name, error}
        install_done = _Signal(dict)        # {ok, asset, files_installed, files_replaced, backup, error}

    bridge = _UpdBridge()

    card, body = _card("Updater",
                       "Pull pre-built binaries from ggml-org/llama.cpp releases and overlay them on the install folder")

    # ── Variant row (auto-detect + dropdown) ──────────────────────────
    variant_box = QComboBox()
    variants = upd.variants_for_platform()
    variant_box.addItem("Auto-detect (recommended)", "")
    for key, label in variants:
        variant_box.addItem(label, key)

    saved_variant = str(get_path(read_settings(), "llamacpp.update.variant", "") or "")
    if saved_variant:
        for i in range(variant_box.count()):
            if variant_box.itemData(i) == saved_variant:
                variant_box.setCurrentIndex(i)
                break

    def _resolved_variant() -> str:
        """Worker thread only: auto-detect runs nvidia-smi."""
        chosen = variant_box.currentData() or ""
        return chosen if chosen else upd.detect_variant()

    auto_hint = QLabel("Auto-detect → checking…")
    auto_hint.setStyleSheet(f"color: {FG_MUTE}; font-size: 11px; padding-top: 2px;")

    def _show_auto_hint(detected) -> None:
        try:
            label = next((lbl for k, lbl in variants if k == detected), detected)
            auto_hint.setText(f"Auto-detect → {label}")
        except RuntimeError:
            pass
    _dv = _detected_variant()
    if _dv.value is not None:
        _show_auto_hint(_dv.value)
    else:
        _dv.on_update(_show_auto_hint)
        _dv.get()

    variant_col = QWidget()
    vc = QVBoxLayout(variant_col)
    vc.setContentsMargins(0, 0, 0, 0)
    vc.setSpacing(2)
    vc.addWidget(variant_box)
    vc.addWidget(auto_hint)

    def _on_variant_changed(_i: int) -> None:
        patch_settings("llamacpp.update.variant", variant_box.currentData() or "")
    variant_box.currentIndexChanged.connect(_on_variant_changed)

    body.addWidget(_row(row_label("Variant",
                                   "Which release zip to pull. Auto-detect probes nvidia-smi / GPU "
                                   "and falls back to Vulkan."),
                        variant_col))

    # ── Version rows ──────────────────────────────────────────────────
    cur_label = QLabel("—")
    cur_label.setStyleSheet(f"color: {FG}; font-family: 'JetBrains Mono', Consolas, monospace;")
    body.addWidget(_row(row_label("Installed",
                                   "Build number of the installed binary, and whether "
                                   "it carries telecode's patches. A patched build "
                                   "reports the same b-number as the release it was "
                                   "built from — and Update Now replaces it with the "
                                   "stock release."),
                        cur_label))

    latest_label = QLabel("—")
    latest_label.setStyleSheet(f"color: {FG}; font-family: 'JetBrains Mono', Consolas, monospace;")
    body.addWidget(_row(row_label("Latest available",
                                   "Run \"Check for Updates\" to fetch the latest release tag."),
                        latest_label))

    asset_label = QLabel("—")
    asset_label.setStyleSheet(f"color: {FG_MUTE}; font-family: 'JetBrains Mono', Consolas, monospace; font-size: 11px;")
    body.addWidget(_row(row_label("Matched asset",
                                   "Asset name that will be downloaded for the chosen variant."),
                        asset_label))

    install_dir_label = QLabel(str(upd.install_dir()))
    install_dir_label.setStyleSheet(f"color: {FG_MUTE}; font-family: 'JetBrains Mono', Consolas, monospace; font-size: 11px;")
    install_dir_label.setWordWrap(True)
    body.addWidget(_row(row_label("Install folder",
                                   "Directory holding llamacpp.binary — this is where the new files land."),
                        install_dir_label))

    # ── Actions + progress ───────────────────────────────────────────
    check_btn = QPushButton("Check for Updates")
    update_btn = QPushButton("Update Now")
    update_btn.setProperty("class", "primary")
    update_btn.setEnabled(False)

    status_lbl = QLabel("")
    status_lbl.setStyleSheet(f"color: {FG_MUTE}; font-size: 11.5px;")

    progress = QProgressBar()
    progress.setRange(0, 100)
    progress.setValue(0)
    progress.setTextVisible(False)
    progress.setFixedHeight(6)
    progress.hide()

    actions = QWidget()
    al = QHBoxLayout(actions)
    al.setContentsMargins(0, 0, 0, 0)
    al.setSpacing(8)
    al.addWidget(check_btn)
    al.addWidget(update_btn)
    al.addStretch(1)
    body.addWidget(actions)
    body.addWidget(status_lbl)
    body.addWidget(progress)

    # State shared with the action handlers (last-seen check result).
    _state: dict[str, Any] = {"release": None, "asset": None, "latest_build": None,
                              "companions": [], "variant_key": ""}

    # ── Status / signal handling ─────────────────────────────────────
    def _on_status(msg: str, ratio: float) -> None:
        status_lbl.setText(msg)
        if ratio > 0.0:
            progress.show()
            progress.setValue(max(0, min(100, int(ratio * 100))))
    bridge.status.connect(_on_status)

    def _refresh_installed() -> None:
        # --version + hashing the installed files: on a worker, never here
        if not cur_label.text() or cur_label.text() == "—":
            cur_label.setText("checking…")
        run_in_bg(_installed_build_info, lambda res, err: _show_installed(res, err),
                  key="updater.installed", owner=cur_label)

    def _show_installed(res, err) -> None:
        if err is not None or not isinstance(res, dict):
            cur_label.setText(f"(could not read the installed build: {err})")
            return
        v = res.get("version")
        _state["installed"] = v
        # A patched build reports the same b-number as the stock release it was
        # built from, so the number alone cannot distinguish them — say which.
        # It matters here specifically because Update Now REPLACES a patched
        # build with the stock release, silently reverting the custom binary.
        suffix = ""
        try:
            info = res.get("patch") or {}
            if info.get("patched"):
                # Naming every patch stopped fitting once a vendored fork
                # arrived (ten patches, one line each). The build id is a
                # digest of the installed files, so it also changes when the
                # series does — which the tag and commit do not.
                pats = info.get("patches") or []
                bid = info.get("build_id") or ""
                what = f"{len(pats)} patch{'es' if len(pats) != 1 else ''}"
                suffix = f"   ·  PATCHED ({what}" + (f"  ·  {bid}" if bid else "") + ")"
                cur_label.setToolTip("\n".join(
                    [f"tag {info.get('tag') or '?'}  commit {info.get('commit') or '?'}",
                     f"build id {bid or '?'}", ""] +
                    [f"  {n}" for n in pats]))
        except Exception as exc:
            log.debug("patch-state lookup for updater card failed: %s", exc)
        if v:
            cur_label.setText(f"b{v}{suffix}")
        else:
            cur_label.setText("(unknown — run `llama-server --version` to check)")
        install_dir_label.setText(res.get("install_dir") or "")

    def _on_check_done(res: dict) -> None:
        check_btn.setEnabled(True)
        if not res.get("ok"):
            latest_label.setText("—")
            asset_label.setText("—")
            update_btn.setEnabled(False)
            status_lbl.setText(f"Check failed: {res.get('error') or 'unknown error'}")
            return
        tag = res.get("tag") or ""
        build = res.get("build") or ""
        latest_label.setText(f"b{build}  ({tag})" if build else tag)
        asset_name = res.get("asset_name") or ""
        companions = res.get("companions") or []
        if asset_name:
            display = asset_name
            if companions:
                display += "\n  + " + "\n  + ".join(companions)
            asset_label.setText(display)
            cur = _state.get("installed")
            # Companions don't count: a CUDA build always lists its cudart zip,
            # which kept the button live on the build already installed.
            already_latest = bool(cur and build and cur == build)
            # Don't offer a re-install of the build that's already installed —
            # there's nothing to update to.
            update_btn.setEnabled(not already_latest)
            if already_latest:
                status_lbl.setText("Already on the latest build.")
            else:
                msg = "New build available." if cur != build else ""
                if companions:
                    msg = (msg + " " if msg else "") + f"Will also fetch {len(companions)} companion zip(s)."
                status_lbl.setText(msg)
        else:
            asset_label.setText("(no asset matches this variant)")
            update_btn.setEnabled(False)
            status_lbl.setText("No matching asset for the selected variant.")
    bridge.check_done.connect(_on_check_done)

    def _on_install_done(res: dict) -> None:
        check_btn.setEnabled(True)
        update_btn.setEnabled(True)
        if not res.get("ok"):
            status_lbl.setText(f"Update failed: {res.get('error') or 'unknown error'}")
            return
        msg = (f"Installed {res.get('asset')} → {res.get('files_installed', 0)} files "
               f"({res.get('files_replaced', 0)} replaced)")
        if res.get("backup"):
            msg += f" · backup: {res['backup']}"
        audit = res.get("audit") or {}
        if audit:
            if audit.get("ok"):
                msg += f"\n✓ {audit.get('summary')}"
            else:
                msg += (f"\n✗ {audit.get('summary')}\nllama-server may refuse to start with "
                        f"these settings. Fix the flags, or go back to the previous build: "
                        f"Version Manager → select the backup → Restore.")
        status_lbl.setText(msg)
        status_lbl.setStyleSheet(f"color: {ERR if audit and not audit.get('ok') else FG_MUTE};"
                                 f" font-size: 11.5px;")
        progress.setValue(100)
        _refresh_installed()
    bridge.install_done.connect(_on_install_done)

    # ── Button handlers ──────────────────────────────────────────────
    def _on_check() -> None:
        check_btn.setEnabled(False)
        status_lbl.setStyleSheet(f"color: {FG_MUTE}; font-size: 11.5px;")   # clear a red audit line
        update_btn.setEnabled(False)
        progress.hide()
        progress.setValue(0)
        status_lbl.setText("Fetching latest release info…")
        # auto-detect may run nvidia-smi: resolve the variant on a worker, then go
        run_in_bg(_resolved_variant, lambda vk, err: _start_check(vk or ""),
                  key="updater.variant", owner=check_btn)

    def _start_check(variant_key: str) -> None:
        async def _do() -> None:
            try:
                release = await upd.fetch_latest_release()
                tag = str(release.get("tag_name") or "")
                build = upd.build_from_tag(tag) or ""
                asset = upd.pick_asset(release, variant_key)
                companions: list[dict] = []
                # CUDA variants: pair with the cudart zip unless our system
                # already has a cudart64_<major>.dll whose file version is
                # >= the version the asset was built against. NVIDIA only
                # guarantees forward compatibility (newer cudart hosts older
                # binaries), so an asset built on 13.1 won't run on a
                # 13.0-only system.
                cuda_major = upd.cuda_major_of_variant(variant_key)
                if cuda_major is not None and asset is not None:
                    if not upd.cudart_satisfies(asset.get("name", "")):
                        cudart = upd.pick_cudart_asset(release, variant_key)
                        if cudart:
                            companions.append(cudart)
                _state["release"] = release
                _state["asset"] = asset
                _state["latest_build"] = build
                _state["companions"] = companions
                _state["variant_key"] = variant_key
                bridge.check_done.emit({
                    "ok": True,
                    "tag": tag,
                    "build": build,
                    "asset_name": (asset or {}).get("name", ""),
                    "companions": [c.get("name", "") for c in companions],
                })
            except Exception as exc:
                log.exception("llama.cpp updater: check failed")
                bridge.check_done.emit({"ok": False, "error": str(exc)})
        schedule(window.bot_loop, _do())
    check_btn.clicked.connect(_on_check)

    def _on_update() -> None:
        asset = _state.get("asset")
        if not asset:
            status_lbl.setText("Run \"Check for Updates\" first.")
            return
        cur = _state.get("installed")
        latest = _state.get("latest_build") or ""
        companions = _state.get("companions") or []
        total_size = (int(asset.get("size") or 0)
                      + sum(int(c.get("size") or 0) for c in companions))
        lines = [
            f"Download {asset.get('name')}",
            f"  size: ~{(int(asset.get('size') or 0)) / 1_048_576:.1f} MiB",
        ]
        for c in companions:
            lines.append(f"+ {c.get('name')} (~{(int(c.get('size') or 0)) / 1_048_576:.1f} MiB)")
        lines.append("")
        lines.append(f"Total: ~{total_size / 1_048_576:.1f} MiB")
        lines.append(f"Installs into: {upd.install_dir()}")
        lines.append(f"Installed: b{cur or '?'} → latest: b{latest or '?'}")
        lines.append("")
        lines.append("The running llama-server will be stopped; existing files "
                     "will be backed up under .bak-<timestamp>/ inside the install folder.")
        info = "\n".join(lines)
        resp = QMessageBox.question(card, "Update llama.cpp", info,
                                    QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
                                    QMessageBox.StandardButton.Ok)
        if resp != QMessageBox.StandardButton.Ok:
            return

        check_btn.setEnabled(False)
        update_btn.setEnabled(False)
        progress.show()
        progress.setValue(0)
        status_lbl.setText("Starting update…")

        def _progress(msg: str, ratio: float) -> None:
            # Called from the bot loop — funnel to the Qt thread via signal.
            bridge.status.emit(msg, ratio)

        async def _do() -> None:
            try:
                res = await upd.download_and_install(
                    asset,
                    companions=companions,
                    progress=_progress,
                )
                bridge.install_done.emit(res)
            except Exception as exc:
                log.exception("llama.cpp updater: install failed")
                bridge.install_done.emit({"ok": False, "error": str(exc)})
        schedule(window.bot_loop, _do())
    update_btn.clicked.connect(_on_update)

    _refresh_installed()
    # Exposed so the Patched Build card can refresh this one after install:
    # install() rewrites the patch marker this card reads, but the two cards
    # are siblings and neither owns the other.
    card._refresh_installed = _refresh_installed  # type: ignore[attr-defined]
    return card


def _llama_version_manager_card(window) -> QWidget:
    """Manage installed + backed-up llama.cpp versions, and check their CLI
    flag surfaces automatically.

    The updater leaves every replaced build in `<install_dir>/.bak-<ts>/`, so
    each backup is a real, runnable previous version. The dropdown lists the
    active binary + all backups; Restore / Delete sit next to it and act on a
    selected backup.

    Checks run by themselves, on a worker thread, never on the Qt thread:
      • selecting an entry  → audit telecode's emitted flags against that build
                              (+ for a backup, the flag diff active ↔ selected);
      • page shown          → audit of the active build;
      • a llamacpp.* edit   → re-audit (debounced 1.5 s), so a bad flag shows
                              while you are still on the page.
    Probed specs are cached per binary (path + size + mtime), so re-selecting
    is instant and a settings edit only re-runs the cheap cross-check. Automatic
    checks do not write cli_audit.log; "Re-run checks" re-probes and logs, like
    the old manual buttons. Probes fall back to the spec cached at update time
    when an old backup can't relaunch.
    """
    import asyncio as _asyncio
    import os as _os
    import threading as _threading
    from PySide6.QtCore import QObject, Signal, QEvent
    from PySide6.QtWidgets import QPlainTextEdit
    from llamacpp import flag_audit as fa
    from llamacpp import updater as upd

    mono = "font-family: 'JetBrains Mono', Consolas, monospace;"

    card, body = _card(
        "Version Manager",
        "Installed / backed-up llama.cpp versions. Every selection is checked "
        "automatically: telecode's flags against that build, and for a backup the "
        "flag diff against the active one. Updates and patched installs are "
        "audited right after they land (data/logs/cli_audit.log).",
    )

    info = QLabel("…")
    info.setWordWrap(True)
    info.setStyleSheet(f"color: {FG}; {mono} font-size: 11px;")
    body.addWidget(_row(row_label("Active",
                                   "Currently installed binary and its build."),
                        info))

    # ── Version row: dropdown + Restore + Delete ─────────────────────
    version_box = QComboBox()
    version_box.setMinimumWidth(360)
    restore_btn = QPushButton("Restore")
    restore_btn.setToolTip("Make the selected backup the active build (llama-server is "
                           "stopped first; the displaced files become a new backup).")
    delete_btn = QPushButton("Delete")
    delete_btn.setProperty("class", "danger")
    delete_btn.setToolTip("Delete the selected backup folder.")
    # .danger's red text would otherwise survive :disabled and read as clickable.
    delete_btn.setStyleSheet(f"QPushButton:disabled {{ color: {FG_MUTE}; }}")
    vrow = QWidget()
    vl = QHBoxLayout(vrow)
    vl.setContentsMargins(0, 0, 0, 0)
    vl.setSpacing(8)
    vl.addWidget(version_box, 1)
    vl.addWidget(restore_btn)
    vl.addWidget(delete_btn)
    body.addWidget(_row(row_label("Backup / version",
                                   "Active binary plus every .bak-<ts> the updater "
                                   "kept. Restore / Delete act on a selected backup."),
                        vrow))

    # ── Status line + Re-run ─────────────────────────────────────────
    status_lbl = QLabel("")
    status_lbl.setWordWrap(True)
    status_lbl.setStyleSheet(f"color: {FG_MUTE}; font-size: 11.5px;")
    rerun_btn = QPushButton("Re-run checks")
    rerun_btn.setProperty("class", "ghost")
    rerun_btn.setToolTip("Re-probe the binaries (ignores the cache) and append the "
                         "reports to data/logs/cli_audit.log.")
    srow = QWidget()
    sl = QHBoxLayout(srow)
    sl.setContentsMargins(0, 0, 0, 0)
    sl.setSpacing(8)
    sl.addWidget(status_lbl, 1)
    sl.addWidget(rerun_btn, 0, Qt.AlignmentFlag.AlignTop)
    body.addWidget(srow)

    results = QPlainTextEdit()
    results.setReadOnly(True)
    results.setStyleSheet(
        f"background: {BG_ELEV}; color: {FG}; border: 1px solid {BORDER}; "
        f"border-radius: 6px; {mono} font-size: 11px;"
    )
    results.setMinimumHeight(150)
    results.setPlaceholderText("Checks run automatically when a version is selected.")
    results.setVisible(False)   # only shown when there is something to read: problems, a flag diff, an error
    body.addWidget(results)

    # ── Helpers ───────────────────────────────────────────────────────
    def _set_status(text: str, ok: bool | None = None) -> None:
        color = FG_MUTE if ok is None else (OK if ok else ERR)
        status_lbl.setText(text)
        status_lbl.setStyleSheet(f"color: {color}; font-size: 11.5px;")

    def _selected() -> dict | None:
        return version_box.currentData()

    def _selected_target() -> tuple[str | None, str]:
        """(binary_path_or_None, version_hint) for the selected entry.
        None binary = active (flag_audit resolves it itself)."""
        sel = _selected() or {}
        if sel.get("kind") == "backup":
            binp = upd.backup_binary(sel["ts"])
            return (str(binp) if binp else None, sel.get("version") or "")
        return (None, "")

    def _refresh_info(v: dict | None, path: str = "") -> None:
        try:
            info.setText(f"{path}\nb{v['version'] or '?'} ({v['build'] or '?'})")
        except Exception as exc:
            info.setText(f"binary probe failed: {exc}")

    # ── Automatic checks (worker thread) ─────────────────────────────
    # Spec cache: binary signature -> probed snapshot. The probe (`--help` +
    # `--version`) is the slow part; the cross-check against the current
    # settings is cheap and always re-run, so a settings edit is never answered
    # from a stale result.
    _spec_cache: dict[tuple, dict] = {}
    _gen = [0]

    class _Bridge(QObject):
        done = Signal(int, object)

    bridge = _Bridge(card)

    def _bin_sig(path: str | None, version_hint: str) -> tuple:
        if path:
            try:
                st = _os.stat(path)
                return ("bin", _os.path.normcase(_os.path.abspath(path)), st.st_size, st.st_mtime_ns)
            except OSError:
                pass
        return ("cache", version_hint or "?")     # no runnable binary: version-cached spec

    _spec_lock = _threading.Lock()   # one probe per binary even when checks overlap

    def _spec(path: str | None, version_hint: str, force: bool) -> dict:
        key = _bin_sig(path, version_hint)
        with _spec_lock:
            if force or key not in _spec_cache:
                _spec_cache[key] = fa._spec_for(path, version_hint)
            return _spec_cache[key]

    def _check_job(gen: int, sel: dict, target: tuple[str | None, str], force: bool) -> None:
        out: dict = {"sel": sel}
        try:
            binp, vh = target
            active_path = fa.binary_path()
            is_backup = sel.get("kind") == "backup"
            spec_sel = _spec(binp if is_backup else active_path, vh, force)
            out["audit"] = fa.audit_config(binp, vh, spec=spec_sel, log=force)
            if is_backup:
                spec_act = _spec(active_path, "", force)
                out["compare"] = fa.compare(spec_a=spec_act, spec_b=spec_sel, log=force)
        except Exception as exc:
            out["error"] = f"{type(exc).__name__}: {exc}"
        bridge.done.emit(gen, out)

    def _run_checks(force: bool = False) -> None:
        sel = dict(_selected() or {"kind": "active"})
        _gen[0] += 1
        gen = _gen[0]
        what = ("the active build" if sel.get("kind") != "backup"
                else f"backup b{sel.get('version') or '?'}")
        _set_status(f"Checking {what}…", ok=None)

        def _job() -> None:
            target = (None, "")
            if sel.get("kind") == "backup":
                binp = upd.backup_binary(sel["ts"])
                target = (str(binp) if binp else None, sel.get("version") or "")
            _check_job(gen, sel, target, force)
        submit(_job)

    def _on_checked(gen: int, out: dict) -> None:
        if gen != _gen[0]:
            return                                 # a newer selection superseded it
        if out.get("error"):
            _set_status(f"✗ Check failed: {out['error']}", ok=False)
            results.setPlainText(out["error"])
            results.setVisible(True)
            return
        rep = out["audit"]
        n_bad = len(fa.problem_lines(rep))
        src = "" if rep.get("source", "live") == "live" else " (from cached spec)"
        is_backup = (out["sel"] or {}).get("kind") == "backup"
        who = f"Backup b{rep['version'] or '?'}" if is_backup else f"b{rep['version'] or '?'}"
        n_flags = rep.get("flag_count")
        n_flags = f"{n_flags} " if isinstance(n_flags, int) else ""
        details: list[str] = [] if rep["ok"] else [fa.format_audit(rep)]
        line = (f"✓ {who}{src}: all {n_flags}flags telecode emits are valid"
                if rep["ok"] else f"✗ {who}{src}: {n_bad} problem(s) — details below")
        cmp_ = out.get("compare")
        if cmp_:
            n_diff = len(cmp_["added"]) + len(cmp_["removed"]) + len(cmp_["changed"])
            if n_diff:
                line += (f" · vs active: {len(cmp_['added'])} added, {len(cmp_['removed'])} "
                         f"removed, {len(cmp_['changed'])} changed")
                details.append(fa.format_compare(cmp_))
            else:
                line += " · same flags as the active build"
        # the box only appears when there is something to read
        results.setPlainText("\n\n".join(details))
        results.setVisible(bool(details))
        _set_status(line, ok=bool(rep["ok"]))

    bridge.done.connect(_on_checked)

    # ── Version list ─────────────────────────────────────────────────
    _last_backup_sig: list = [object()]

    def _backup_sig() -> tuple:
        """Cheap disk-only fingerprint of the backup set (no `--version`
        probe). Used to skip the combobox rebuild on idle ticks so the
        dropdown only re-populates when a `.bak-<ts>` is actually added,
        removed, or restored."""
        try:
            return tuple(
                (b["ts"], b.get("mtime"), b.get("file_count"),
                 b.get("has_binary"), b.get("version"))
                for b in upd.list_backups()
            )
        except Exception:
            return ()

    def _reload_versions(force: bool = False) -> None:
        # Runs on every page tick so a backup created by an "Update Now" after
        # this card was built still shows up without restarting telecode. The
        # backup scan and the `--version` probe both run on a worker; the probe
        # only when the on-disk backup set changed. A tick while one runs is
        # dropped (the next tick asks again).
        if is_running("vm.versions") and not force:
            return
        last = _last_backup_sig[0]

        def _scan():
            sig = _backup_sig()
            if not force and sig == last:
                return None
            return {"sig": sig, "active": fa.detect_version(), "path": fa.binary_path(),
                    "backups": upd.list_backups()}
        run_in_bg(_scan, lambda res, err: _show_versions(res, err),
                  key="vm.versions", owner=version_box)

    def _show_versions(res, err) -> None:
        if err is not None:
            _set_status(f"Could not list versions: {err}", ok=False)
            return
        if res is None:
            return                              # nothing changed on disk
        _last_backup_sig[0] = res["sig"]
        version_box.blockSignals(True)
        prev = _selected()
        version_box.clear()
        av = res["active"]
        # The active binary changes exactly when the .bak-* set does (update /
        # restore), so refresh the "Active" label here too.
        _refresh_info(av, res["path"])
        version_box.addItem(f"Active · b{av['version'] or '?'} ({av['build'] or '?'})",
                            {"kind": "active"})
        import datetime as _dt
        for b in res["backups"]:
            when = _dt.datetime.fromtimestamp(b["mtime"]).strftime("%Y-%m-%d %H:%M") \
                if b.get("mtime") else b["ts"]
            run = "" if b["has_binary"] else "  [no binary]"
            version_box.addItem(
                f"Backup · b{b['version'] or '?'} · {when} · {b['file_count']} files{run}",
                {"kind": "backup", "ts": b["ts"], "version": b["version"],
                 "has_binary": b["has_binary"]})
        # Restore previous selection by ts where possible.
        if prev and prev.get("kind") == "backup":
            for i in range(version_box.count()):
                d = version_box.itemData(i)
                if d and d.get("kind") == "backup" and d.get("ts") == prev.get("ts"):
                    version_box.setCurrentIndex(i)
                    break
        version_box.blockSignals(False)
        _sync_buttons()
        _run_checks()          # the set changed (update / restore / delete): re-check

    def _sync_buttons() -> None:
        sel = _selected() or {}
        is_backup = sel.get("kind") == "backup"
        restore_btn.setEnabled(is_backup)
        delete_btn.setEnabled(is_backup)

    # ── Restore / Delete ─────────────────────────────────────────────
    def _on_restore() -> None:
        sel = _selected() or {}
        if sel.get("kind") != "backup":
            return
        ts = sel["ts"]
        loop = getattr(window, "bot_loop", None)
        _set_status("Restoring… (llama-server is stopped first)")
        restore_btn.setEnabled(False)
        delete_btn.setEnabled(False)

        def _job() -> dict:
            # Stop the supervisor first — Windows locks the running exe/DLLs.
            # The wait for the bot loop happens here, on the worker.
            try:
                from process import _SUPERVISOR  # type: ignore
                if _SUPERVISOR and loop is not None and _SUPERVISOR.alive():
                    _asyncio.run_coroutine_threadsafe(_SUPERVISOR.stop(), loop).result(timeout=60)  # up to 20 s of it saves the conversations
            except Exception as exc:
                log.warning("supervisor stop before restore failed: %s", exc)
            return upd.restore_backup(ts)

        def _done(res, err) -> None:
            _sync_buttons()
            if err is not None:
                _set_status(f"Restore failed: {err}", ok=False)
                results.setPlainText(str(err))
                results.setVisible(True)
                return
            redo = res.get("redo_backup")
            tail = f" (previous build saved to {redo})" if redo else ""
            version_box.setCurrentIndex(0)     # show the (new) active build's check
            _reload_versions(force=True)
            _set_status(f"Restored b{res.get('restored_version') or '?'} — "
                        f"{res['files_restored']} files{tail}. Reload the model to use it.",
                        ok=True)
        run_in_bg(_job, _done, key="vm.restore", owner=version_box)

    def _on_delete() -> None:
        sel = _selected() or {}
        if sel.get("kind") != "backup":
            return
        ts = sel["ts"]
        if QMessageBox.question(
                card, "Delete Backup",
                f"Delete backup b{sel.get('version') or '?'} ({ts})? "
                "It can no longer be restored.") != QMessageBox.StandardButton.Yes:
            return
        def _done(_res, err) -> None:
            if err is not None:
                _set_status(f"Delete failed: {err}", ok=False)
                return
            _reload_versions(force=True)
            _set_status(f"Deleted backup {ts}.", ok=None)
        run_in_bg(lambda: upd.delete_backup(ts), _done, key="vm.delete", owner=version_box)

    restore_btn.clicked.connect(_on_restore)
    delete_btn.clicked.connect(_on_delete)
    rerun_btn.clicked.connect(lambda: _run_checks(force=True))
    version_box.currentIndexChanged.connect(lambda _: (_sync_buttons(), _run_checks()))

    # Settings that feed argv changed → re-audit, debounced.
    _debounce = QTimer(card)
    _debounce.setSingleShot(True)
    _debounce.setInterval(1500)
    _debounce.timeout.connect(lambda: _run_checks())
    bus = settings_bus()

    def _on_setting(path: str) -> None:
        if path == "llamacpp" or path.startswith("llamacpp."):
            try:
                _debounce.start()
            except RuntimeError:
                _gone()

    def _gone(*_) -> None:
        try:
            bus.settingChanged.disconnect(_on_setting)
        except (RuntimeError, TypeError, SystemError):
            pass
    bus.settingChanged.connect(_on_setting)
    card.destroyed.connect(_gone)

    # Page shown again → re-check (instant from the spec cache).
    class _ShowWatch(QObject):
        def eventFilter(self, obj, ev):  # noqa: N802
            if ev.type() == QEvent.Type.Show:
                _run_checks()
            return False
    _show_watch = _ShowWatch(card)
    card.installEventFilter(_show_watch)

    _reload_versions(force=True)  # populates the list + "Active", runs the first check
    # Let the owning page re-scan for new backups on its refresh tick.
    card.reload_versions = _reload_versions  # type: ignore[attr-defined]
    return card


def _llama_patch_build_card(window) -> QWidget:
    """Build llama.cpp from source with telecode's patch series applied.

    Shaped as *verify a patch against upstream*, not *maintain a fork*: every
    run resets a disposable checkout to an upstream tag and re-applies
    patches/llama.cpp/*.patch on top. A patch that stops applying has usually
    landed upstream — that is a result, so it is reported rather than forced.

    The install step overlays the same directory the release updater writes to
    and leaves the same .bak-<ts> snapshot, so Version Manager → Restore undoes
    a custom build exactly like a bad release. The converse is the standing
    trap: an "Update Now" silently replaces a custom build, which is why the
    status line reports whether what is installed is what was built.
    """
    import sys as _sys
    import threading
    from PySide6.QtCore import QObject, Signal as _Signal
    from PySide6.QtWidgets import QPlainTextEdit
    from llamacpp import patcher

    mono = "font-family: 'JetBrains Mono', Consolas, monospace;"

    class _PatchBridge(QObject):
        line = _Signal(str)
        done = _Signal(str, dict)   # step, result

    bridge = _PatchBridge()

    card, body = _card(
        "Patched Build",
        "Clone llama.cpp at an upstream tag, apply patches/llama.cpp/*.patch, "
        "build, and install over the release binary. Used to verify a patch "
        "before it is proposed upstream — not to maintain a permanent fork.",
    )

    body.addWidget(_line_row(
        "llamacpp.custom_build.source_dir", "Source Folder",
        str(patcher.source_dir()),
        "Where llama.cpp is checked out. Empty = <settings>/build/llama.cpp. "
        "A full checkout is several GB, so point this at a drive with room. "
        "The tree is disposable — every fetch hard-resets it."))
    body.addWidget(_line_row(
        "llamacpp.custom_build.tag", "Upstream Tag", "empty = latest release",
        "Tag to build, e.g. b10733. Empty tracks whatever the release updater "
        "considers current, so a patched build matches the release it replaces."))
    body.addWidget(_toggle_row(
        "llamacpp.custom_build.cuda", "CUDA",
        "Build with GGML_CUDA=ON. On by default — a CPU-only build of a CUDA "
        "install is a silent, large performance regression. Turn off only for "
        "a deliberately CPU-only build.",
        default=True))
    # Each patch is an add-on: off leaves it out of the next build.
    body.addWidget(_patch_list())

    status = QLabel("…")
    status.setWordWrap(True)
    status.setStyleSheet(f"color: {FG}; {mono} font-size: 11px;")
    body.addWidget(_row(row_label("Status",
                                   "Checkout, applied patches, and whether the "
                                   "installed binary is the one that was built."),
                        status))

    # Two actions, not five: fetch/apply/build is one job whose intermediate
    # states are either useless or a bug, and installing is the separate,
    # consequential step that overwrites the binary you are running.
    build_btn = QPushButton("Build Patched")
    build_btn.setProperty("class", "primary")
    install_btn = QPushButton("Install")

    actions = QWidget()
    al = QHBoxLayout(actions)
    al.setContentsMargins(0, 0, 0, 0)
    al.setSpacing(8)
    al.addWidget(build_btn)
    al.addWidget(install_btn)
    al.addStretch(1)
    body.addWidget(actions)

    out = QPlainTextEdit()
    out.setReadOnly(True)
    out.setMaximumBlockCount(4000)
    out.setStyleSheet(
        f"background: {BG_ELEV}; color: {FG}; border: 1px solid {BORDER}; "
        f"border-radius: 6px; {mono} font-size: 11px;"
    )
    out.setMinimumHeight(200)
    out.setPlaceholderText("Build output appears here.")
    body.addWidget(out)

    _busy = [False]

    def _set_busy(v: bool) -> None:
        _busy[0] = v
        for b in (build_btn, install_btn):
            b.setEnabled(not v)

    def _clean_patch_name(p: str) -> str:
        base = p.split("/")[-1]
        base = re.sub(r"^\d+-", "", base)
        if base.endswith(".patch"):
            base = base[:-6]
        return base

    def _format_patches_summary(all_pats: list[str], applied_pats: list[str]) -> str:
        if not all_pats:
            return "none"
        applied_set = set(applied_pats)
        groups: dict[str, list[str]] = {}
        for p in all_pats:
            g = p.split("/", 1)[0] if "/" in p else "telecode"
            groups.setdefault(g, []).append(p)

        if len(all_pats) <= 2 and list(groups.keys()) == ["telecode"]:
            names = [_clean_patch_name(p) for p in all_pats]
            return f"{len(applied_pats)}/{len(all_pats)} applied ({', '.join(names)})"

        parts = []
        for g, p_list in groups.items():
            g_app = sum(1 for p in p_list if p in applied_set)
            g_tot = len(p_list)
            if g_app == g_tot:
                parts.append(f"{g_tot} {g}")
            else:
                parts.append(f"{g_app}/{g_tot} {g}")
        return f"{len(applied_pats)}/{len(all_pats)} applied ({', '.join(parts)})"

    def _refresh() -> None:
        # git, cmake / VS / CUDA discovery and hashing the installed files:
        # seconds, so a worker computes it and _show_status paints it
        if status.text() in ("…", ""):
            status.setText("checking…")
        run_in_bg(patcher.status, lambda st, err: _show_status(st, err),
                  key="patcher.status", owner=status)

    def _show_status(st, err) -> None:
        if err is not None:
            status.setText(f"status failed: {err}")
            status.setToolTip("")
            return
        tc = st["toolchain"]
        missing = [k for k in ("git", "cmake") if not tc.get(k)]
        if _sys.platform == "win32" and not tc.get("vcvars"):
            missing.append("Visual Studio C++ tools")
        lines = []
        if st["source_present"]:
            dirty = "  [dirty]" if st["dirty"] else ""
            lines.append(f"{'checkout:':<11}{st['checked_out'] or '?'} ({st['head'] or '?'}){dirty}")
            lines.append(f"{'origin:':<11}{st.get('origin') or '?'}")
        else:
            lines.append(f"{'checkout:':<11}none — Fetch first")

        applied = st.get("patches_applied") or []
        all_patches = st.get("patches") or []
        lines.append(f"{'patches:':<11}{_format_patches_summary(all_patches, applied)}")

        if st.get("built_binary"):
            b_status = "yes (installed)" if st["build_is_installed"] else "yes — NOT the installed binary"
            lines.append(f"{'built:':<11}{b_status}")
        else:
            lines.append(f"{'built:':<11}no")

        ip = st.get("installed_patch") or {}
        ver = f"b{st.get('installed_version') or '?'}"
        if ip.get("patched"):
            pats = ip.get("patches") or []
            bid = ip.get("build_id") or ""
            if len(pats) <= 1:
                p_name = _clean_patch_name(pats[0]) if pats else "custom"
                detail = f"{p_name}" + (f"  ·  {bid}" if bid else "")
            else:
                detail = f"{len(pats)} patches" + (f"  ·  {bid}" if bid else "")
            lines.append(f"{'installed:':<11}{ver}  ·  PATCHED ({detail})")
        else:
            lines.append(f"{'installed:':<11}{ver}  ·  {ip.get('reason') or 'stock'}")

        if missing:
            lines.append(f"{'missing:':<11}{', '.join(missing)}")
        status.setText("\n".join(lines))

        # Tooltip with full breakdown on hover
        tt_lines = []
        if st["source_present"]:
            tt_lines.append(f"Checkout: {st['checked_out'] or '?'} ({st['head'] or '?'})"
                            + ("  [dirty]" if st["dirty"] else ""))
            tt_lines.append(f"Origin:   {st.get('origin') or '?'}")
            tt_lines.append("")
        if all_patches:
            applied_set = set(applied)
            tt_lines.append(f"Series patches ({len(applied)}/{len(all_patches)} applied):")
            for p in all_patches:
                mark = "[x]" if p in applied_set else "[ ]"
                tt_lines.append(f"  {mark} {p}")
            tt_lines.append("")
        if ip.get("patched"):
            tt_lines.append("Installed binary (patched):")
            if ip.get("tag") or ip.get("commit"):
                tt_lines.append(f"  tag {ip.get('tag') or '?'}  commit {ip.get('commit') or '?'}")
            if ip.get("build_id"):
                tt_lines.append(f"  build id {ip.get('build_id')}")
            for p in ip.get("patches") or []:
                tt_lines.append(f"    • {p}")
        elif ip.get("reason"):
            tt_lines.append(f"Installed binary: {ip.get('reason')}")
        status.setToolTip("\n".join(tt_lines).strip() if tt_lines else "")

        install_btn.setEnabled(bool(st["built_binary"]) and not _busy[0])

    bridge.line.connect(lambda t: out.appendPlainText(t))

    def _on_done(step: str, res: dict) -> None:
        _set_busy(False)
        if res.get("ok"):
            out.appendPlainText(f"== {step}: OK")
        else:
            where = f" at {res['step']}" if res.get("step") else ""
            out.appendPlainText(f"== {step}: FAILED{where} — {res.get('error') or res}")
        if res.get("failed"):
            for f in res["failed"]:
                out.appendPlainText(f"   !! {f['patch']}: {f['reason']}")
        audit = res.get("audit") or {}
        if step == "install" and audit:
            if audit.get("ok"):
                out.appendPlainText(f"== flag audit: OK — {audit.get('summary')}")
            else:
                out.appendPlainText(f"== flag audit: {len(audit.get('problems') or [])} PROBLEM(S) "
                                    f"— llama-server may refuse to start with these settings:")
                for pr in audit.get("problems") or []:
                    out.appendPlainText(f"   !! {pr}")
                out.appendPlainText("   Fix the flags, or undo the install: Version Manager → "
                                    "select the backup → Restore.")
        _refresh()
        if step == "install" and res.get("ok"):
            # install() rewrites the patch marker, which the Updater card above
            # also reads. Without this it keeps showing the previous build --
            # and that card is precisely where you look to check whether the
            # patched build is still installed.
            cb = getattr(card, "_on_installed", None)
            if cb:
                try:
                    cb()
                except Exception as exc:
                    log.debug("updater-card refresh after install failed: %s", exc)
    bridge.done.connect(_on_done)

    def _run(step: str, fn) -> None:
        if _busy[0]:
            return
        _set_busy(True)
        out.appendPlainText(f"\n== {step} …")

        def _worker() -> None:
            try:
                res = fn(progress=bridge.line.emit)
            except Exception as exc:
                res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            bridge.done.emit(step, res)

        submit(_worker)

    def _tag() -> str:
        return str(get_path(read_settings(), "llamacpp.custom_build.tag", "") or "").strip()

    build_btn.clicked.connect(
        lambda: _run("build patched",
                     lambda progress: patcher.build_patched(progress, tag=_tag())))
    def _install() -> None:
        # Windows locks a running exe and its DLLs, so the server has to go
        # down before the copy — same reason Version Manager -> Restore stops
        # it. Done here rather than in patcher.install() because the supervisor
        # is async and only the tray has the bot loop.
        def _job(progress):
            loop = getattr(window, "bot_loop", None)
            try:
                from process import _SUPERVISOR  # type: ignore
            except Exception:
                _SUPERVISOR = None
            if _SUPERVISOR is None or loop is None:
                return patcher.install(progress)
            # Exclusive: running requests finish first, and none can start llama-server again on half-copied files.
            progress("waiting for running requests, then stopping llama-server (its exe and DLLs are locked while it runs)")
            import asyncio as _a
            return _a.run_coroutine_threadsafe(_SUPERVISOR.run_exclusive(patcher.install, progress), loop).result()
        _run("install", _job)

    install_btn.clicked.connect(_install)

    _refresh()
    card._refresh_patch_build = _refresh  # type: ignore[attr-defined]
    return card


def _speed_test_card(window) -> tuple[QFrame, Callable[[], None]]:
    """Speed Test (Diagnostics tab): prompt-eval + generation throughput against
    llama-server, bypassing the proxy. Returns (card, refresh_cap)."""
    # ── Speed Test card ──────────────────────────────────────────────
    from PySide6.QtCore import QObject, Signal as _Signal
    from tray.qt_theme import BG_ELEV as _BG_ELEV

    class _BenchBridge(QObject):
        finished = _Signal(dict)
        progress = _Signal(str)

    bench = _BenchBridge()

    sp_card, sp_body = _card("Speed Test",
                             "Benchmark prompt-eval and generation throughput against llama-server (bypasses proxy)")

    ctx_editor = NumberEditor(0, 262144, 256, 0, "tok")
    ctx_editor.setValue(2048)
    prompt_hint = QLabel("")
    prompt_hint.setStyleSheet(f"color: {FG_MUTE}; font-size: 11px; padding-top: 2px;")

    prompt_col = QWidget()
    pc_l = QVBoxLayout(prompt_col)
    pc_l.setContentsMargins(0, 0, 0, 0)
    pc_l.setSpacing(2)
    pc_l.addWidget(ctx_editor)
    pc_l.addWidget(prompt_hint)
    sp_body.addWidget(_row(row_label("Prompt Tokens",
                                      "Synthetic prompt size to feed for prompt-eval timing. "
                                      "Capped at the active model's ctx_size minus gen tokens "
                                      "and a small chat-template overhead."),
                            prompt_col))

    gen_editor = NumberEditor(8, 4096, 8, 0, "tok")
    gen_editor.setValue(128)
    sp_body.addWidget(_row(row_label("Generated Tokens",
                                      "How many tokens to generate (gen-speed sample). "
                                      "Larger = more accurate gen rate but slower test."),
                            gen_editor))
    _TMPL_OVERHEAD = 512  # chat-template + BOS/role tokens headroom

    def _active_ctx_size() -> tuple[str, int]:
        try:
            from llamacpp import config as _lc
            from process import _SUPERVISOR as _sup
            # Same resolution as the benchmark itself: the model actually
            # loaded, else the default.
            m = (_sup.active_model() if (_sup and _sup.alive()) else "") or _lc.default_model()
            ctx = _lc.effective_ctx_size(m)
            return m, ctx
        except Exception:
            return "", 0

    def _update_prompt_cap() -> None:
        model, ctx = _active_ctx_size()
        n_pred = int(gen_editor.value())
        cap = max(256, ctx - n_pred - _TMPL_OVERHEAD) if ctx > 0 else 262144
        ctx_editor.setRange(0, float(cap))
        if ctx > 0:
            prompt_hint.setText(
                f"max {cap:,} tok · model ctx {ctx:,} · reserved {n_pred + _TMPL_OVERHEAD:,} "
                f"(gen {n_pred:,} + overhead {_TMPL_OVERHEAD:,})"
            )
        else:
            prompt_hint.setText("no active model — slider uncapped")
        if ctx_editor.value() > cap:
            ctx_editor.setValue(cap)

    gen_editor.valueChanged.connect(lambda *_: _update_prompt_cap())
    _update_prompt_cap()

    # Follow model swaps: re-evaluate the cap while the card is on screen.
    _cap_timer = QTimer(sp_card)
    _cap_timer.setInterval(2000)
    _cap_timer.timeout.connect(
        lambda: _update_prompt_cap() if sp_card.isVisible() else None)
    _cap_timer.start()

    ctrl_w = QWidget()
    ctrl_layout = QHBoxLayout(ctrl_w)
    ctrl_layout.setContentsMargins(0, 0, 0, 0)
    ctrl_layout.setSpacing(8)
    run_btn = QPushButton("Run Test")
    run_btn.setProperty("class", "primary")
    sp_status = QLabel("")
    sp_status.setStyleSheet(f"color: {FG_MUTE}; font-size: 11.5px;")
    ctrl_layout.addWidget(run_btn)
    ctrl_layout.addWidget(sp_status, 1)
    sp_body.addWidget(ctrl_w)

    sp_results = QLabel("")
    sp_results.setTextFormat(Qt.TextFormat.RichText)
    sp_results.setWordWrap(True)
    sp_results.setStyleSheet(
        f"color: {FG};"
        f" background: {_BG_ELEV};"
        f" border: 1px solid {BORDER};"
        f" border-radius: 6px;"
        f" padding: 10px 12px;"
        f" font-family: 'JetBrains Mono', Consolas, 'Cascadia Mono', monospace;"
        f" font-size: 12px;"
    )
    sp_results.hide()
    sp_body.addWidget(sp_results)

    def _on_bench_finished(res: dict) -> None:
        run_btn.setEnabled(True)
        if not res.get("ok"):
            sp_status.setText(f"Error: {res.get('error') or 'failed'}")
            sp_results.hide()
            return
        wall_s = float(res.get("wall_ms", 0)) / 1000.0
        model = res.get("model") or "?"
        sp_status.setText(f"Done in {wall_s:.2f}s · model: {model}")

        actual = int(res.get("actual_prompt_tokens", 0))
        pn = int(res.get("prompt_n", 0)); pps = float(res.get("prompt_per_second", 0)); pms = float(res.get("prompt_ms", 0))
        gn = int(res.get("predicted_n", 0)); gps = float(res.get("predicted_per_second", 0)); gms = float(res.get("predicted_ms", 0))
        total_tok = pn + gn
        total_s = (pms + gms) / 1000.0 if (pms + gms) > 0 else wall_s

        def _fmt_tps(v: float) -> str:
            return f"<b style='color:{OK}'>{v:,.1f}</b> tok/s"

        rows = [
            f"<b>Prompt Eval</b> &nbsp; {pn:,} tok &nbsp;·&nbsp; {_fmt_tps(pps)} &nbsp;·&nbsp; {pms:,.0f} ms"
            + (f" &nbsp;<span style='color:{FG_MUTE}'>(requested {actual:,})</span>" if actual and actual != pn else ""),
            f"<b>Generation</b> &nbsp; {gn:,} tok &nbsp;·&nbsp; {_fmt_tps(gps)} &nbsp;·&nbsp; {gms:,.0f} ms",
            f"<b>Combined</b> &nbsp;&nbsp;&nbsp; {total_tok:,} tok &nbsp;·&nbsp; {total_s:.2f} s wall &nbsp;·&nbsp; "
            f"first-token latency ≈ <b>{pms:,.0f} ms</b>",
        ]
        sp_results.setText("<br>".join(rows))
        sp_results.show()

    def _on_bench_progress(msg: str) -> None:
        sp_status.setText(msg)

    bench.finished.connect(_on_bench_finished)
    bench.progress.connect(_on_bench_progress)

    def _run_bench() -> None:
        target = int(ctx_editor.value())
        n_pred = int(gen_editor.value())
        run_btn.setEnabled(False)
        bench.progress.emit(f"Running ({target:,} prompt tok → {n_pred:,} gen tok)…")
        sp_results.hide()

        async def _do() -> None:
            try:
                from llamacpp.benchmark import run_speed_test
                res = await run_speed_test(target, n_predict=n_pred)
            except Exception as exc:
                res = {"ok": False, "error": str(exc)}
            bench.finished.emit(res)

        schedule(window.bot_loop, _do())

    run_btn.clicked.connect(_run_bench)
    return sp_card, _update_prompt_cap


def _llama(window) -> QWidget:
    scroll, content, layout = _page()
    yield scroll

    # Master card: Enabled + active model + actions
    master, body = _card("llama.cpp", "Local model supervisor")
    body.addWidget(_tag_legend())
    yield
    # Enabled toggle
    body.addWidget(_toggle_row("llamacpp.enabled",
                               "Enabled",
                               "Master switch. Disabling does not stop an already-running model — restart telecode."))
    yield
    body.addWidget(_section_header("Active Model"))
    yield

    # Model swap dropdown
    model_box = QComboBox()
    _last_models_sig: list = [None]
    _user_selected_model: list[str | None] = [None]

    def _refresh_models() -> None:
        view = model_box.view()
        if view and view.isVisible():
            return

        models = list(get_path(read_settings(), "llamacpp.models", {}) or {})
        from process import _SUPERVISOR as sup
        from llamacpp import config as cfg
        active = sup.active_model() if (sup and sup.alive()) else ""
        target_model = active or _user_selected_model[0] or cfg.default_model()

        sig = (tuple(models), active, target_model)
        if sig == _last_models_sig[0]:
            return
        _last_models_sig[0] = sig

        current_items = [model_box.itemText(i) for i in range(model_box.count())]
        if current_items != models:
            model_box.blockSignals(True)
            model_box.clear()
            for m in models:
                model_box.addItem(m, m)
            model_box.blockSignals(False)

        if target_model in models:
            idx = models.index(target_model)
            if model_box.currentIndex() != idx:
                model_box.blockSignals(True)
                model_box.setCurrentIndex(idx)
                model_box.blockSignals(False)

    _refresh_models()

    def _on_model_chosen(_i: int) -> None:
        m = model_box.currentData()
        if not m:
            return
        # Selection only — nothing loads until "Load Now".
        _user_selected_model[0] = m
    model_box.currentIndexChanged.connect(_on_model_chosen)
    body.addWidget(_row(row_label("Model", "Pick a registered model, then press Load Now to swap to it."), model_box))
    yield

    # Actions row
    action_row = QWidget()
    ar = QHBoxLayout(action_row)
    ar.setContentsMargins(0, 0, 0, 0)
    ar.setSpacing(8)
    load_btn = QPushButton("Load Now")
    load_btn.setProperty("class", "primary")
    unload_btn = QPushButton("Unload")
    unload_btn.setProperty("class", "danger")
    restart_btn = QPushButton("Restart")

    def _load():
        async def _do():
            from process import get_supervisor
            from llamacpp import config as cfg
            sup = await get_supervisor()
            chosen = model_box.currentData() or cfg.default_model()
            await sup.ensure_model(chosen)
        schedule(window.bot_loop, _do())
    def _unload():
        async def _do():
            from process import get_supervisor
            sup = await get_supervisor()
            await sup.stop()
        schedule(window.bot_loop, _do())
    def _restart():
        async def _do():
            from process import get_supervisor
            sup = await get_supervisor()
            await sup.stop()
            await sup.start_default()
        schedule(window.bot_loop, _do())
    load_btn.clicked.connect(_load)
    unload_btn.clicked.connect(_unload)
    restart_btn.clicked.connect(_restart)

    ar.addWidget(load_btn)
    yield
    ar.addWidget(unload_btn)
    yield
    ar.addWidget(restart_btn)
    yield
    ar.addStretch(1)
    body.addWidget(action_row)
    yield

    body.addWidget(_section_header("Lifecycle"))
    yield
    body.addWidget(_load_at_startup_row())
    yield
    body.addWidget(_row(row_label("Idle Unload",
        "Stop llama-server after N seconds of no requests. Next request "
        "(proxy or tray Load) respawns it. Checkbox = master on/off; the "
        "spinbox is remembered across toggles.",
        "llamacpp.idle_unload_sec"),
        _idle_unload_row("llamacpp.idle_unload_sec", 300)))
    yield
    body.addWidget(_number_row("llamacpp.ready_timeout_sec", "Ready Timeout",
                               30, 900, 30, 0, "s",
                               "Max time to wait for /health to return ok after spawn."))
    yield

    layout.addWidget(master)
    yield

    # ── Builds: Updater / Version Manager / Patched Build as tabs ─────
    updater_card = _llama_updater_card(window)
    yield
    version_manager_card = _llama_version_manager_card(window)
    yield
    patch_build_card = _llama_patch_build_card(window)
    yield
    # Installing a patched build changes what the Updater card reports, so let
    # it push a refresh up rather than leaving a stale build number on screen.
    patch_build_card._on_installed = getattr(  # type: ignore[attr-defined]
        updater_card, "_refresh_installed", None)
    builds_card, builds_body = _card("Builds",
                                     "llama.cpp releases, the installed version and its backups, and the patched build")
    yield
    from PySide6.QtWidgets import QTabBar
    # A QTabBar over plain show/hide pages rather than a QTabWidget: a stacked
    # widget is as tall as its tallest page and breaks the wrapped labels'
    # height-for-width, so short tabs came out stretched.
    builds_bar = QTabBar()
    builds_bar.setDrawBase(False)
    builds_bar.setExpanding(False)
    builds_pages: list[QWidget] = []
    for _bc, _bt in ((updater_card, "Updater"), (version_manager_card, "Versions"),
                     (patch_build_card, "Patched build")):
        # the tab is the frame now: drop the inner card border, keep its header text
        _bc.setProperty("class", "tabpage")
        _bc.setStyleSheet("QFrame[class=\"tabpage\"] { background: transparent; border: none; }")
        builds_bar.addTab(_bt)
        builds_pages.append(_bc)
    builds_body.setContentsMargins(6, 4, 6, 6)
    builds_body.setSpacing(0)
    builds_body.addWidget(builds_bar)
    yield
    for _bc in builds_pages:
        builds_body.addWidget(_bc)
    yield

    def _show_builds_tab(i: int) -> None:
        for k, w in enumerate(builds_pages):
            w.setVisible(k == i)
    builds_bar.currentChanged.connect(_show_builds_tab)
    _show_builds_tab(0)
    layout.addWidget(builds_card)
    yield

    # Advanced: rarely changed server settings, collapsed by default.
    _adv_box, _adv_l = _expander("Advanced",
                                 "scheduling · timeouts · server defaults · structured output")
    yield
    adv_card, adv_body = _card("Advanced Server Settings", "llamacpp.* — rarely changed (restart required)")
    yield
    _sched_w, sched = _group("Scheduling — do not change without measuring")
    yield
    _tmo_w, tmo = _group("Timeouts & watchdog")
    yield
    _sdef_w, sdef = _group("Server defaults")
    yield
    for _w in (_sdef_w, _tmo_w, _sched_w):
        adv_body.addWidget(_w)
    yield
    _adv_l.addWidget(adv_card)
    yield

    # Server (binary + binding)
    srv_card, srv_body = _card("Server", "llamacpp.* — binary + binding (restart required)")
    yield
    srv_body.addWidget(_line_row("llamacpp.binary", "Binary Path", "llama-server",
                                  "Path to llama-server executable. Bare name = use PATH."))
    yield
    srv_body.addWidget(_line_row("llamacpp.host", "Host", "127.0.0.1",
                                  "0.0.0.0 to expose on LAN. Internal callers always use 127.0.0.1."))
    yield
    srv_body.addWidget(_number_row("llamacpp.port", "Port", 1024, 65535, 1, 0))
    yield
    srv_body.addWidget(_password_row("llamacpp.api_key", "API Key",
                                      "leave empty to disable",
                                      "Optional --api-key. Clients must send Authorization: Bearer <key>."))
    yield
    srv_body.addWidget(_number_row("llamacpp.timeout", "HTTP Timeout", 0, 86400, 30, 0, "s",
                                    "--timeout: server read/write timeout. 0 = use llama-server default (600s)."))
    yield
    srv_body.addWidget(_pair_list_row("llamacpp.extra_args", "Extra CLI Args",
                                  "Global — appended to every model's spawn, after that model's own "
                                  'Extra Args (Models → Advanced → Extra CLI Args), so for a flag set in both the '
                                  'global one usually wins. One [flag, value] pair per row '
                                  '— leave value empty for flag-only switches.'))
    yield
    srv_body.addWidget(_kv_row("llamacpp.env", "Environment Variables",
                               "Set on every llama-server process; a model's own Environment (Models → "
                               "Advanced) merges on top and wins. " + _ENV_HELP,
                               key_placeholder="NAME", value_placeholder="value", suggestions=_ENV_SUGGEST))
    yield
    layout.addWidget(srv_card)
    yield

    # Spawn / compute card — server-wide, not per-model
    spawn_card, spawn_body = _card("Spawn / Compute",
                                    "llamacpp.* — CPU, batching, memory, GPU layout (restart required)")
    yield
    spawn_body.addWidget(_number_row("llamacpp.threads",        "Threads",           1,  128, 1, 0, "",
                                      "--threads: CPU threads for generation."))
    yield
    spawn_body.addWidget(_number_row("llamacpp.threads_batch",  "Threads (batch)",   0,  128, 1, 0, "",
                                      "--threads-batch: CPU threads for prompt processing. 0 = match --threads."))
    yield
    sdef.addWidget(_enum_row("llamacpp.numa",             "NUMA Strategy",
                                    [("(no tweaks)", ""),
                                     ("Distribute", "distribute"),
                                     ("Isolate", "isolate"),
                                     ("Numactl", "numactl")],
                                    "--numa: attempt optimizations that help on some NUMA systems."))
    yield
    spawn_body.addWidget(_toggle_row("llamacpp.async_decode",   "Async Scheduling Pipeline",
                                      "DeepInfer Zero-Overhead Scheduling (Patch 0002): defers GPU-blocking synchronization to sampling, "
                                      "allowing the CPU worker thread to process task queues and token routing concurrently with GPU forward kernels."))
    yield
    spawn_body.addWidget(_enum_row_strs("llamacpp.cuda_sync_mode", "CUDA Host Sync Mode",
                                         [("Driver default (auto)", ""),
                                          ("Blocking fence (lowest CPU/power)", "blocking"),
                                          ("Yield time slice", "yield"),
                                          ("Busy spin (lowest latency)", "spin")],
                                         "GGML_CUDA_SYNC_MODE: how the host thread waits on GPU synchronization. "
                                         "Blocking sleeps on a WDDM event (0% host CPU during GPU waits) instead of spinning a P-core."))
    yield
    spawn_body.addWidget(_toggle_row("llamacpp.thermal_pace", "Thermal & Load Pacing",
                                     "LLAMA_SERVER_THERMAL_PACE: gently trims multi-slot speculative/PP burst width when host CPU (>=85%) "
                                     "or GPU temperature (>=84C) nears throttling. On when unset."))
    yield
    spawn_body.addWidget(_number_row("llamacpp.dvfs_decode_max_mhz", "Decode SM Clock Cap (DVFS)", 0, 3200, 100, 0, " MHz",
                                     "GreenLLM-style phase DVFS: cap GPU SM clocks during pure-decode turns (0 = disabled; unlocks for prefill)."))
    yield
    # One setting replaces --mlock / --no-mmap / --direct-io, all three of which
    # upstream deprecated. The values are a closed set, verified by probing the
    # binary: combinations beyond mmap+mlock are rejected outright, so this is a
    # choice rather than a set of switches.
    spawn_body.addWidget(_enum_row_strs("llamacpp.load_mode", "Load Mode",
                                      [("(server default — auto)", ""),
                                       ("auto — mmap unless unsupported", "auto"),
                                       ("mmap — memory-map the model", "mmap"),
                                       ("mlock — pin in RAM, no mmap", "mlock"),
                                       ("mmap+mlock — both", "mmap+mlock"),
                                       ("dio — DirectIO during load", "dio"),
                                       ("none — no special handling", "none")],
                                      "--load-mode: how the model is read and held. Replaces the "
                                      "deprecated Mlock / No mmap / Direct I/O toggles. mlock keeps the "
                                      "weights resident so they are never paged out; dio bypasses the OS "
                                      "page cache during load and is mutually exclusive with mlock."))
    yield

    sdef.addWidget(_number_row("llamacpp.seed",           "Seed",             -1, 2147483647, 1, 0, "",
                                      "--seed: -1 = random."))
    yield
    sdef.addWidget(_number_row("llamacpp.keep",           "Keep Tokens",       0, 8192, 32, 0, "tok",
                                      "--keep: tokens from prompt always kept when truncating."))
    yield

    spawn_body.addWidget(_section_header("Power / Safety"))
    yield
    spawn_body.addWidget(_toggle_row("llamacpp.prevent_sleep", "Prevent Sleep While Running",
                                      "Keeps Windows awake (no sleep or idle suspend) while llama-server is working "
                                      "on at least one request, and lets it sleep again as soon as it is idle or the "
                                      "model unloads. Off by default; no effect on other systems."))
    yield
    spawn_body.addWidget(_toggle_row("llamacpp.win_power_throttle_off", "Windows: No Power Throttling",
                                      "Opts llama-server out of Windows power throttling (EcoQoS) after it starts. On hybrid "
                                      "Intel CPUs Windows can park a background-looking process on the E-cores; Strata measured "
                                      "+18% decode with it off. Off by default; Windows only."))
    yield
    spawn_body.addWidget(_enum_row_strs("llamacpp.win_process_priority", "Windows: Process Priority",
                                         [("Leave as is (default)", ""), ("Normal", "normal"), ("Above normal", "above_normal"),
                                          ("High", "high"), ("Below normal", "below_normal"), ("Idle", "idle")],
                                         "Priority class set on llama-server after it starts (not the --prio thread priority). "
                                         "Normal is what Strata uses; a process started from Task Scheduler can inherit a low class "
                                         "and load models far slower."))
    yield
    spawn_body.addWidget(_toggle_row("llamacpp.ram_floor", "Windows: Keep Server Memory Resident",
                                      "After each load, llama-server's private memory (weights kept in RAM, KV in RAM, buffers) becomes "
                                      "its minimum working set, raised as it grows, so Windows does not trim it and the server does not "
                                      "fault it back in. Follows the loaded model; memory-mapped files (the n-gram shard) stay pageable. "
                                      "A soft floor: Windows can still reclaim it when RAM truly runs out. Off by default; Windows only."))
    yield
    tmo.addWidget(_number_row("llamacpp.watchdog_sec", "Watchdog: Restart After", 0, 3600, 10, 0, "s",
                                      "Restart llama-server when its /health has not answered for this many seconds (checked every 5 s). A server that is busy "
                                      "loading or generating still answers; one hung in the driver does not, and without this every request would wait on it. "
                                      "0 = off."))
    yield
    tmo.addWidget(_number_row("llamacpp.switch_max_wait_sec", "Model Switch: Max Wait", 0, 3600, 10, 0, "s",
                                      "A request for another model waits until the loaded model's requests in flight finish (they are never "
                                      "cut). New requests for the loaded model still start meanwhile, until the switch has waited this long; "
                                      "then they queue behind it. 0 = switch as soon as the in-flight requests end."))
    yield
    tmo.addWidget(_number_row("llamacpp.unload_confirm_timeout_sec", "Unload: Confirm Within", 1, 600, 5, 0, "s",
                                      "After stopping llama-server, wait up to this long for the process to exit and nvidia-smi to show "
                                      "its GPU memory released. The next model never starts while the old one still holds the GPU: "
                                      "the load fails with an error instead."))
    yield
    spawn_body.addWidget(_number_row("llamacpp.min_free_vram_mib", "Min Free VRAM Before Load", 0, 262144, 256, 0, "MiB",
                                      "Do not start llama-server unless the first NVIDIA GPU has at least this much free "
                                      "memory; the request fails with a clear error instead of the driver spilling the model "
                                      "into shared system memory (much slower). 0 = no check. Skipped (logged once) when "
                                      "nvidia-smi is not available."))
    yield

    spawn_body.addWidget(_number_row("llamacpp.vram_ceiling_mib", "VRAM Ceiling (kill above)", 0, 262144, 256, 0, "MiB",
                                      "Kill llama-server the moment the memory in use on the first NVIDIA GPU passes this value, checked every half "
                                      "second from the start on (the model load included). A GPU that runs full can hard-crash a machine; a killed "
                                      "server only costs a reload (the request that was waiting fails, the next one starts it again). Counts the whole "
                                      "GPU, other programs included. 11878 = 11.6 GB. 0 = off. Needs nvidia-smi."))
    yield

    spawn_body.addWidget(_dependent(
        _toggle_row("llamacpp.preflight_vram", "Check the Memory Plan Before Start",
                    "Before every start, run llama-server for a few seconds without loading the weights and read the memory it plans to use (the model, the "
                    "KV cache, the compute buffers, the draft / MTP context and the head subset, all counted by llama.cpp itself). When that plus what other "
                    "programs already use passes the VRAM Ceiling, the start is refused with the numbers instead of loading until the GPU is full. "
                    "The plan is for exactly this command line, so it counts the parallel slots, the compute buffers and the draft context. "
                    "Costs a few seconds per start. Needs the VRAM Ceiling above and nvidia-smi."),
        ["llamacpp.vram_ceiling_mib"], lambda c: float(c or 0) > 0))
    yield
    spawn_body.addWidget(_dependent(
        _number_row("llamacpp.preflight_overhead_mib", "Memory Plan: CUDA Runtime", 0, 4096, 64, 0, "MiB",
                    "Added to the plan by the check above: the memory the CUDA runtime itself takes (context, cuBLAS workspaces, graph pools) which llama.cpp's "
                    "plan does not count. Measured 440-450 MiB with the 27B on this machine.", default=512),
        ["llamacpp.preflight_vram"], lambda c: bool(c)))
    yield

    sched.addWidget(_line_row("llamacpp.cpu_mask", "CPU Mask",
                                    "hex, e.g. c03c03 — empty = all cores",
                                    "--cpu-mask: hex affinity mask for the generation thread pool. Bit 0 = CPU 0. "
                                    "On hybrid Intel CPUs the P-cores are not contiguous, so a mask is needed where "
                                    "a range won't do. Empty = every core."))
    yield
    sched.addWidget(_line_row("llamacpp.cpu_range", "CPU Range",
                                    "lo-hi, e.g. 0-7",
                                    "--cpu-range: contiguous CPU range for the generation pool. Complements CPU Mask; "
                                    "leave empty if using a mask."))
    yield
    sched.addWidget(_line_row("llamacpp.cpu_mask_batch", "CPU Mask (batch)",
                                    "hex — empty = same as CPU Mask",
                                    "--cpu-mask-batch: affinity mask for the prompt-processing pool. "
                                    "WARNING: llama-server defaults this to --cpu-mask. If CPU Mask pins generation to "
                                    "P-cores only, set this explicitly (e.g. ffffff) or prefill loses the E-cores too."))
    yield
    sched.addWidget(_line_row("llamacpp.cpu_range_batch", "CPU Range (batch)",
                                    "lo-hi, e.g. 0-23",
                                    "--cpu-range-batch: contiguous CPU range for the prompt-processing pool."))
    yield
    sched.addWidget(_toggle_row("llamacpp.cpu_strict", "CPU Strict",
                                      "--cpu-strict <0|1>: pin threads strictly to selected cores (default 0)."))
    yield
    sched.addWidget(_toggle_row("llamacpp.cpu_strict_batch", "CPU Strict (batch)",
                                      "--cpu-strict-batch: same as --cpu-strict but for prompt-processing threads."))
    yield
    sched.addWidget(_cpu_detect_row())
    yield
    sched.addWidget(_number_row("llamacpp.prio",             "Priority",         -1, 3, 1, 0, "",
                                      "--prio: process/thread priority. -1=low, 0=normal, 1=medium, 2=high, 3=realtime."))
    yield
    sched.addWidget(_number_row("llamacpp.prio_batch",       "Priority (batch)", -1, 3, 1, 0, "",
                                      "--prio-batch: priority for prompt-processing threads."))
    yield
    sched.addWidget(_number_row("llamacpp.poll",             "Polling",           0, 100, 5, 0, "",
                                      "--poll <0..100>: polling intensity when waiting for work. 0=no polling, 50=default."))
    yield
    sched.addWidget(_number_row("llamacpp.poll_batch",       "Polling (batch)",   0, 100, 5, 0, "",
                                      "--poll-batch: polling for the batch pool."))
    yield
    sdef.addWidget(_toggle_row("llamacpp.repack",           "Weight Repack",
                                      "--repack / --no-repack: pack weights for faster CPU kernels (default enabled).", default=True))
    yield
    sdef.addWidget(_toggle_row("llamacpp.op_offload",       "Op Offload",
                                      "--op-offload / --no-op-offload: offload host tensor ops to device (default enabled).", default=True))
    yield
    sdef.addWidget(_number_row("llamacpp.n_predict",         "N-Predict (default)", -1, 1048576, 64, 0, "tok",
                                      "--n-predict: server-wide default cap on tokens generated. -1 = unlimited."))
    yield
    sdef.addWidget(_toggle_row("llamacpp.prefill_assistant", "Prefill Assistant",
                                      "--prefill-assistant / --no-prefill-assistant: when the last message of a request is "
                                      "an assistant message, continue it (Claude-style prefill) instead of starting a new "
                                      "turn. Server default: enabled.", default=True))
    yield
    sdef.addWidget(_toggle_row("llamacpp.perf", "Performance Timings",
                                      "--perf / --no-perf: print libllama's internal timing breakdown to the llama log "
                                      "(server default: off). Cheap, handy when tuning."))
    yield
    layout.addWidget(spawn_card)
    yield


    # Caching card: Cache Prompt is server-wide; everything that depends on the model's architecture (checkpoints for
    # DeltaNet / SWA, the SWA cache size, which conversation cache can work with an MTP / draft context) is in the
    # per-model matrix below it, which is THE control for llamacpp.<k> and llamacpp.models.<m>.<k> of its rows.
    cache_card, cache_body = _card("Caching",
                                    "llamacpp.* (Global) · llamacpp.models.<m>.* (per model override) - prompt cache, "
                                    "checkpoints, LMCache")
    yield
    sdef.addWidget(_toggle_row("llamacpp.kv_offload",     "KV Offload (GPU)",
                                      "--kv-offload / --no-kv-offload: keep KV cache on GPU. Toggle off to stay on CPU.", default=True))
    yield
    cache_body.addWidget(_toggle_row("llamacpp.cache_prompt",   "Cache Prompt",
                                      "--cache-prompt / --no-cache-prompt: reuse KV across requests with shared prefixes.", default=True))
    yield
    sdef.addWidget(_toggle_row("llamacpp.context_shift",  "Context Shift",
                                      "--context-shift / --no-context-shift: rotate the KV ring buffer instead of erroring on context overflow."))
    yield
    sdef.addWidget(_toggle_row("llamacpp.warmup",         "Warmup",
                                      "--warmup / --no-warmup: run a token-less warmup pass at load (default enabled).", default=True))
    yield
    sdef.addWidget(_number_row("llamacpp.sleep_idle_seconds", "Sleep Idle After", 0, 86400, 60, 0, "s",
                                      "--sleep-idle-seconds: send the server to a low-power sleep after N seconds of idleness. "
                                      "Note: telecode's own idle_unload still runs and will fully stop llama-server first."))
    yield
    sdef.addWidget(_line_row("llamacpp.slot_save_path",   "Slot Save Path",
                                    "./data/slots",
                                    "--slot-save-path: directory for /slots/save & /slots/restore."))
    yield
    sdef.addWidget(_patch_dep(
        _line_row("llamacpp.prefix_log", "Log: Prompt Prefix Reuse", "",
                  "--prefix-log (patch 0005): one JSON line per prompt to this file, saying where the prompt left the slot "
                  "cache (reused tokens, checkpoint, recompute). Empty = off. Diagnostics only."),
        "0005-"))
    yield
    sdef.addWidget(_patch_dep(
        _toggle_row("llamacpp.routing_trace", "MoE & QSA Routing Trace",
                    "--routing-trace (patches 0002/0003): opt-in zero-overhead router & sparse-indexer telemetry "
                    "exposed at /diag/routing and the web Model Lab.", default=False),
        "0002-"))
    yield
    sdef.addWidget(_patch_dep(
        _toggle_row("llamacpp.live_weights", "Live Weight Editor API",
                    "--live-weights (patch 0001): expose authenticated in-memory tensor read/edit/undo/restore and "
                    "live layer-masking to the Model Lab (/lab).", default=False),
        "0001-"))
    yield
    sdef.addWidget(_dependent(
        _line_row("llamacpp.live_weights_token", "Live Weights Auth Token", "",
                  "--live-weights-token (patch 0001): optional fixed secret for X-Telecode-Owner (empty = automatic "
                  "ephemeral per-spawn token)."),
        ["llamacpp.live_weights"], lambda on: bool(on)))
    yield
    _lab_btn = QPushButton("Open TeleLab (/lab)")
    _lab_btn.setToolTip("Open TeleLab in your browser (Live Weight Editor, LoRA Mixer, GGUF Patcher, Damage Maps & DGM Eval).")
    def _open_lab() -> None:
        import webbrowser
        port = int(get_path(read_settings(), "proxy.port", 1235) or 1235)
        webbrowser.open(f"http://127.0.0.1:{port}/lab")
    _lab_btn.clicked.connect(_open_lab)
    sdef.addWidget(_lab_btn)
    yield
    from tray.qt_sampling_matrix import build_cache_matrix
    cache_body.addWidget(build_cache_matrix())
    yield
    cache_body.addWidget(_line_row("llamacpp.lmcache_disk_dir", "LMCache Disk Folder", "./data/lmcache",
                                   "--lmcache-disk-dir: folder for LMCache's disk tier (used by the models whose LMCache Disk "
                                   "Tier is on)."))
    yield
    layout.addWidget(cache_card)
    yield

    # Structured output card
    so_card, so_body = _card("Structured Output",
                             "llamacpp.inference.structured_output.* — global: the proxy adds this JSON "
                             "schema / GBNF grammar to every request for every model, overriding a model's "
                             "own --grammar (Models → Advanced → Grammar). A schema the client sends wins over this.")
    yield
    so_body.addWidget(_toggle_row("llamacpp.inference.structured_output.enabled",
                                   "Enabled",
                                   "Force JSON schema or GBNF grammar on every generation."))
    yield
    # Inert unless structured output is enabled.
    so_body.addWidget(_dependent(
        _json_row("llamacpp.inference.structured_output.schema",
                                 "JSON Schema", default=None, height=140,
                                 help_text="JSON Schema object — overrides response shape via response_format."),
        ["llamacpp.inference.structured_output.enabled"], lambda e: bool(e)))
    yield
    # Inert unless structured output is enabled.
    so_body.addWidget(_dependent(
        _code_row("llamacpp.inference.structured_output.grammar",
                                 "GBNF Grammar", "(empty)",
                                 "Inline GBNF — alternative to JSON Schema.",
                                 height=180, highlighter=_GbnfHighlighter),
        ["llamacpp.inference.structured_output.enabled"], lambda e: bool(e)))
    yield
    _adv_l.addWidget(so_card)
    yield

    # (Reasoning card removed — its drop_prior_thinking toggle moved into the
    # Proxy Behavior card; reasoning.enabled and reasoning.emit_thinking_blocks
    # are per-model only now and live in the Models tab.)

    # ── Reasoning Effort Map card ────────────────────────────────────
    from PySide6.QtWidgets import QInputDialog as _QInputDialog, QMessageBox as _QMessageBox
    from tray.qt_theme import BG_ELEV as _BG_ELEV_MAP

    map_card, map_body = _card("Reasoning Effort Map (token budget)",
        "Per-request effort presets — selected when the client sends "
        "reasoning_effort: \"low\"/\"medium\"/... Sets llama.cpp's "
        "thinking_budget_tokens (a server body param, model-agnostic). "
        "It does NOT set the template's reasoning_effort string — that "
        "vocabulary is model-specific, so it lives on the Models tab. Global; "
        "a model's own --reasoning-budget (Models → Reasoning → Server "
        "flags) takes precedence.")
    yield

    map_body.addWidget(_toggle_row("llamacpp.inference.thinking_budget.enabled",
        "Enable Token Budget",
        "Off by default. When off, the proxy never sends thinking_budget_tokens "
        "and llama.cpp's own default applies (unrestricted). Turn on only to "
        "impose a hard cap on reasoning tokens per request. The presets below "
        "have no effect while this is off."))
    yield

    # The presets only mean anything while the budget layer is on, so grey the
    # whole lot out with it. setEnabled propagates to children, so wrapping the
    # two containers covers every row plus the add-bar.
    _budget_path = "llamacpp.inference.thinking_budget.enabled"
    _budget_on = lambda en: bool(en)

    rows_host = QWidget()
    rows_layout = QVBoxLayout(rows_host)
    rows_layout.setContentsMargins(0, 0, 0, 0)
    rows_layout.setSpacing(8)
    map_body.addWidget(_dependent(rows_host, [_budget_path], _budget_on))
    yield

    add_bar = QWidget()
    ab = QHBoxLayout(add_bar)
    ab.setContentsMargins(0, 4, 0, 0)
    ab.setSpacing(8)
    add_key_edit = QLineEdit()
    add_key_edit.setPlaceholderText("preset key (e.g. ultra)")
    add_key_edit.setMinimumWidth(360)
    add_preset_btn = QPushButton("+ Add")
    add_preset_btn.setProperty("class", "primary")
    add_preset_btn.setMaximumWidth(80)
    ab.addWidget(add_key_edit, 1)
    yield
    ab.addWidget(add_preset_btn)
    yield
    ab.addStretch(1)
    map_body.addWidget(_dependent(add_bar, [_budget_path], _budget_on))
    yield

    from config import STANDARD_EFFORT_KEYS as _STD_EFFORT_KEYS

    def _build_effort_row(key: str, data: dict) -> QWidget:
        ek = key.replace(".", r"\.")
        base = f"llamacpp.inference.reasoning_effort_map.{ek}"
        is_standard = key.lower() in _STD_EFFORT_KEYS

        row = QFrame()
        row.setObjectName("effRow")   # a bare QFrame rule would box every QLabel inside too
        row.setStyleSheet(
            f"QFrame#effRow {{ background: {_BG_ELEV_MAP}; border: 1px solid {BORDER};"
            f" border-radius: 6px; }}"
        )
        rl = QHBoxLayout(row)
        rl.setContentsMargins(10, 6, 10, 6)
        rl.setSpacing(10)

        # Name column — QLabel for standard keys, QLineEdit for custom (renamable)
        if is_standard:
            label_html = (
                f"<b style='color:{FG}'>{key}</b>"
                f" <span style='color:{FG_MUTE}; font-weight:normal; font-size:10.5px;'>· standard</span>"
            )
            head = QLabel(label_html)
            head.setTextFormat(Qt.TextFormat.RichText)
            head.setMinimumWidth(140)
        else:
            head = QLineEdit(key)
            head.setMinimumWidth(140)
            head.setMaximumWidth(180)
            head.setStyleSheet(
                f"QLineEdit {{ background: transparent; border: 1px solid transparent;"
                f" color: {FG}; font-weight: bold; padding: 2px 4px; }}"
                f" QLineEdit:focus {{ border: 1px solid {BORDER}; background: {BG_ELEV}; }}"
            )
            head.setToolTip("Custom preset — edit name to rename. Standard keys (none/minimal/low/medium/high/max/adaptive) cannot be renamed.")

            def _commit_rename(old=key, e=head):
                new = e.text().strip()
                if not new or new == old:
                    e.setText(old)
                    return
                if new.lower() in _STD_EFFORT_KEYS:
                    _QMessageBox.warning(content, "Reserved",
                                         f"'{new}' is a standard key — choose a different name.")
                    e.setText(old)
                    return
                if not re.match(r"^[A-Za-z0-9_-]+$", new):
                    _QMessageBox.warning(content, "Invalid Key",
                                         "Use letters, digits, underscore, or dash only.")
                    e.setText(old)
                    return
                existing = get_path(read_settings(), "llamacpp.inference.reasoning_effort_map", {}) or {}
                if new in existing:
                    _QMessageBox.warning(content, "Exists",
                                         f"Preset '{new}' already exists.")
                    e.setText(old)
                    return
                cur_data = existing.get(old, {})
                old_ek = old.replace(".", r"\.")
                new_ek = new.replace(".", r"\.")
                remove_path(f"llamacpp.inference.reasoning_effort_map.{old_ek}")
                patch_settings(f"llamacpp.inference.reasoning_effort_map.{new_ek}", cur_data)
                _refresh_effort_map()
            head.editingFinished.connect(_commit_rename)

        # Budget Tokens — key absent means "unlimited" (model decides),
        # key present means "cap at N tokens" (auto-clamped to >= 1 at emit
        # time because llama-server silently drops `0` in the body).
        has_budget = "thinking_budget_tokens" in data
        current_value = int(data.get("thinking_budget_tokens", 4096) or 4096)
        if current_value < 1:
            current_value = 4096

        unl_lbl = QLabel("Unlimited"); unl_lbl.setStyleSheet(f"color: {FG_DIM};")
        unl = Toggle()
        unl.setChecked(not has_budget)
        unl.setToolTip("When on, omits thinking_budget_tokens — model decides how long to think.")

        tbt_lbl = QLabel("Budget"); tbt_lbl.setStyleSheet(f"color: {FG_DIM};")
        tbt = NumberEditor(1, 262144, 256, 0, "tok")
        tbt.setValue(float(current_value))

        # "Unlimited" indicator that replaces the Budget editor when active.
        inf_lbl = QLabel("∞")
        inf_lbl.setStyleSheet(f"color: {ACCENT}; font-size: 18px; font-weight: 600;")
        inf_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)

        def _apply_visibility(is_unlimited: bool):
            tbt_lbl.setVisible(not is_unlimited)
            tbt.setVisible(not is_unlimited)
            inf_lbl.setVisible(is_unlimited)

        # Initial state: only HIDE. These widgets have no parent yet, and
        # setVisible(True) on a parentless widget shows it as its own top-level
        # window — the blank box that flashed up when opening the llama.cpp page
        # (one per effort row). Unhidden ones appear with the row they join.
        if not has_budget:
            tbt_lbl.hide()
            tbt.hide()
        else:
            inf_lbl.hide()

        def _on_unl_changed(_state, b=base, editor=tbt, toggle=unl):
            if toggle.isChecked():
                remove_path(f"{b}.thinking_budget_tokens")
                _apply_visibility(True)
            else:
                v = max(1, int(editor.value() or 4096))
                if int(editor.value() or 0) != v:
                    editor.setValue(float(v))
                patch_settings(f"{b}.thinking_budget_tokens", v)
                _apply_visibility(False)

        unl.stateChanged.connect(_on_unl_changed)
        tbt.valueChanged.connect(
            lambda v, b=base: patch_settings(f"{b}.thinking_budget_tokens", max(1, int(v)))
        )

        rm_btn = QPushButton("Remove")
        rm_btn.setProperty("class", "danger")
        rm_btn.setMaximumWidth(90)
        if is_standard:
            rm_btn.setEnabled(False)
            rm_btn.setToolTip("Standard Claude Code / OpenAI effort key — cannot be deleted. Edit Budget inline.")

        rl.addWidget(head)
        rl.addWidget(unl_lbl)
        rl.addWidget(unl)
        rl.addWidget(tbt_lbl)
        rl.addWidget(tbt, 1)
        rl.addWidget(inf_lbl, 1)
        rl.addWidget(rm_btn)

        def _on_remove(_checked=False, b=base, k=key):
            if _QMessageBox.question(content, "Remove Preset",
                                      f"Delete reasoning effort preset '{k}'?") \
                    != _QMessageBox.StandardButton.Yes:
                return
            remove_path(b)
            _refresh_effort_map()
        rm_btn.clicked.connect(_on_remove)

        return row

    def _refresh_effort_map() -> None:
        # Clear existing rows
        while rows_layout.count():
            item = rows_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        emap = get_path(read_settings(), "llamacpp.inference.reasoning_effort_map", {}) or {}
        if not isinstance(emap, dict) or not emap:
            empty_lbl = QLabel("No presets — add one below.")
            empty_lbl.setStyleSheet(f"color: {FG_MUTE}; font-size: 11.5px; padding: 6px;")
            rows_layout.addWidget(empty_lbl)
            return
        
        # Standard keys in canonical (ascending-effort) order, custom keys
        # alphabetically after them. Derived from STANDARD_EFFORT_KEYS rather
        # than hardcoded: a literal copy here went stale when `xhigh` was
        # added, dropping it into the unknown-key bucket so it rendered after
        # `max` instead of before it.
        sort_order = {k: i for i, k in enumerate(_STD_EFFORT_KEYS)}

        def _sort_key(k: str):
            k_low = k.lower()
            if k_low in sort_order:
                return (0, sort_order[k_low])
            return (1, k_low)


        sorted_keys = sorted(emap.keys(), key=_sort_key)

        def _rows():
            for k in sorted_keys:
                v = emap[k]
                rows_layout.addWidget(_build_effort_row(k, v if isinstance(v, dict) else {}))
                yield
        prev = getattr(rows_host, "_rows_drive", None)
        if prev is not None:
            prev.cancel()
        rows_host._rows_drive = drive(_rows(), owner=rows_host)   # a row per slice

    def _on_add_preset() -> None:
        key = (add_key_edit.text() or "").strip()
        if not key:
            key, ok = _QInputDialog.getText(content, "Add Effort Preset",
                                             "Preset key (e.g. ultra):")
            if not ok:
                return
            key = key.strip()
        if not key:
            return
        if not re.match(r"^[A-Za-z0-9_-]+$", key):
            _QMessageBox.warning(content, "Invalid Key",
                                  "Use letters, digits, underscore, or dash only.")
            return
        existing = get_path(read_settings(), "llamacpp.inference.reasoning_effort_map", {}) or {}
        if key in existing:
            _QMessageBox.warning(content, "Exists", f"Preset '{key}' already exists.")
            return
        patch_settings(f"llamacpp.inference.reasoning_effort_map.{key}", {
            "thinking_budget_tokens": 4096,
        })
        add_key_edit.clear()
        _refresh_effort_map()

    add_preset_btn.clicked.connect(_on_add_preset)
    _refresh_effort_map()
    # Sampling defaults for Global + every model in one matrix (it is THE control for llamacpp.inference.<k>
    # and models.<m>.inference_defaults.<k>); here with the other server-wide inference defaults, so the
    # Models page stays per model
    from tray.qt_sampling_matrix import build_sampling_matrix
    sm_card, sm_body = _card("Sampling Defaults",
                             "llamacpp.inference.* (Global) · llamacpp.models.<m>.inference_defaults.* (per model override)")
    yield
    sm_body.addWidget(build_sampling_matrix())
    yield
    layout.addWidget(sm_card)
    yield
    layout.addWidget(map_card)
    yield
    layout.addWidget(_adv_box)
    yield


    layout.addStretch(1)

    # Refresh on timer (models list may change from settings.json edit)
    def refresh() -> None:
        _refresh_models()
        from process import _SUPERVISOR as sup
        alive = bool(sup and sup.alive())
        load_btn.setEnabled(not alive)
        unload_btn.setEnabled(alive)
        restart_btn.setEnabled(alive)
        # Pick up backups created after this page was first built (e.g. by an
        # "Update Now") — cheap no-op unless the .bak-* set changed on disk.
        reload_versions = getattr(version_manager_card, "reload_versions", None)
        if callable(reload_versions):
            reload_versions()
    scroll.refresh = refresh  # type: ignore[attr-defined]
    refresh()
    return scroll


# ══════════════════════════════════════════════════════════════════════
# Proxy
# ══════════════════════════════════════════════════════════════════════

def _proxy(window) -> QWidget:
    scroll, _, layout = _page()
    yield scroll

    # One card per group, matching the llama.cpp pages. This page used to be
    # a single "Proxy" card with eight bare section-header labels inside it.
    def _sec(title: str, sub: str = "") -> QVBoxLayout:
        _c, _b = _card(title, sub)
        layout.addWidget(_c)
        return _b

    master, body = _card("Proxy", "proxy.enabled — Anthropic + OpenAI HTTP surface")
    yield
    body.addWidget(_toggle_row("proxy.enabled", "Enabled",
                                "Serves /v1/messages and /v1/chat/completions. Port change needs restart."))
    yield
    body.addWidget(_toggle_row("proxy.debug", "Debug Logging",
                                "Write a record of every finished request to data/logs/requests/req_*.json — headers, model, timing, and the intercepts the proxy performed. This is where to look when ToolSearch or a managed tool did not fire. Note the directory is cleared on every telecode start, so reproduce the problem before restarting."))
    yield

    layout.addWidget(master)
    yield

    body = _sec("Network", "proxy.host / proxy.port / proxy.protocols — where the proxy listens")
    yield
    body.addWidget(_line_row("proxy.host", "Host", "127.0.0.1"))
    yield
    body.addWidget(_number_row("proxy.port", "Port", 1024, 65535, 1, 0))
    yield

    # Protocols — multi-checkbox
    proto_row = QWidget()
    prl = QHBoxLayout(proto_row)
    prl.setContentsMargins(0, 0, 0, 0)
    prl.setSpacing(16)
    for proto in ["anthropic", "openai", "gemini"]:
        t = Toggle()
        current = set(get_path(read_settings(), "proxy.protocols", []) or [])
        t.setChecked(proto in current)
        def _make_toggle(name=proto, widget=t):
            def _h(_s: int) -> None:
                protos = set(get_path(read_settings(), "proxy.protocols", []) or [])
                if widget.isChecked():
                    protos.add(name)
                else:
                    protos.discard(name)
                patch_settings("proxy.protocols", sorted(protos))
            return _h
        t.stateChanged.connect(_make_toggle())
        sub = QHBoxLayout()
        sub.setSpacing(6)
        cell = QWidget()
        cl = QHBoxLayout(cell)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(6)
        cl.addWidget(t)
        lbl = QLabel(format_protocol(proto))
        lbl.setProperty("class", "toggle_label")
        cl.addWidget(lbl)
        prl.addWidget(cell)
    yield
    prl.addStretch(1)
    body.addWidget(_row(row_label("Protocols",
                                  "Which client APIs to serve. Anthropic is /v1/messages, "
                                  "OpenAI is /v1/chat/completions + /v1/responses, "
                                  "Gemini is /v1beta/models/*.", "proxy.protocols"),
                        proto_row))
    yield
    body.addWidget(_list_row("proxy.cors_origins", "CORS Origins",
                              "Allowed origins for the proxy HTTP server (one per line).",
                              "https://example.com"))
    yield

    # Every request-transform setting in one matrix: rows = settings, columns =
    # Global + one per client profile (match order), key column and header
    # frozen. It is THE control for these keys at both scopes, and it also
    # manages the profiles themselves (add / edit match / reorder / remove in
    # the column headers) — see tray/qt_proxy_matrix.py.
    from tray.qt_proxy_matrix import build_behavior_matrix
    body = _sec("Behavior",
                "proxy.* and proxy.client_profiles[] — how a request is transformed on its way "
                "upstream, globally and per client")
    yield
    behavior_matrix = build_behavior_matrix()
    body.addWidget(behavior_matrix)
    yield

    body = _sec("Limits", "proxy.max_roundtrips / proxy.ping_interval / proxy.max_request_mb — per-request ceilings")
    yield
    body.addWidget(_number_row("proxy.max_roundtrips", "Max Round-Trips",
                                1, 50, 1, 0, "",
                                "How many intercept/tool rounds before giving up per request."))
    yield
    body.addWidget(_number_row("proxy.ping_interval", "Ping Interval",
                                1, 60, 1, 0, "s",
                                "Anthropic `event: ping` frame cadence during long generations."))
    yield
    body.addWidget(_number_row("proxy.max_request_mb", "Max Request Size",
                                1, 1024, 1, 0, "MiB",
                                "Largest request body accepted (default 32 = the Anthropic API's own "
                                "limit, enough for any Claude Code request; 200k tokens of text is ~1 MB). "
                                "Raise it for clients sending base64 video. Applies on restart."))
    yield
    body.addWidget(_number_row("proxy.max_concurrent_upstream", "Max Concurrent Upstream",
                                -1, 64, 1, 0, "",
                                "Max concurrent requests sent to llama-server (0 = auto-match the active "
                                "model's parallel slots; -1 = unlimited). Excess requests queue in priority "
                                "order (fast warm turns > heavy PP > cold starts > 1-shot side calls).", default=0))
    yield
    body.addWidget(_number_row("proxy.heavy_delta_chars", "Heavy PP Delta Threshold",
                                0, 262144, 1000, 0, "chars",
                                "Warm turns adding at least this many chars queue in the heavy-PP lane so "
                                "small fast turns keep reserved slot headroom (0 = off).", default=12000))
    yield
    body.addWidget(_toggle_row("proxy.uniform_template_effort", "Uniform Subagent Template Effort",
                                "Share one chat-template effort line across all sessions/subagents of the same "
                                "model (stopping token-9 prefix breaks; per-turn thinking budget still applies).",
                                default=True))
    yield

    body = _sec("Model Mapping", "proxy.model_mapping — rewrite body.model on each request")
    yield
    body.addWidget(_kv_row("proxy.model_mapping", "Aliases",
                            "One ALIAS=target per line. Useful for pointing Claude/OpenAI "
                            "clients at your local model without changing the client.",
                            typed=False))
    yield
    body.addWidget(_toggle_row(
        "proxy.claude_alias_to_loaded", "Claude Names → Loaded Model",
        "Any claude-* model name (mapped or not) goes to the model already "
        "running, so subagents and workflow agents never force a swap. The "
        "aliases above only decide when nothing is loaded.", default=True))
    yield

    # Triggers — the one scheduler; its thread runs inside the proxy.
    hb_card, hb = _card("Triggers",
                         "triggers.* / heartbeat.* — the one scheduler (schedules, webhooks, file watch)")
    yield
    hb.addWidget(_toggle_row("heartbeat.enabled", "Fire HEARTBEAT.md triggers",
                              "Agents' HEARTBEAT.md entries compile to triggers; they fire on their schedule "
                              "only while this is on. Other triggers always fire while the proxy runs."))
    yield
    hb.addWidget(_number_row("triggers.tick_seconds", "Tick Interval",
                             5, 600, 5, 0, "s",
                             "How often the scheduler checks for due triggers (file watch polls every 2 s)."))
    yield
    hb.addWidget(_number_row("triggers.max_fires_per_tick", "Max Fires / Tick",
                             1, 50, 1, 0, "",
                             "At most this many scheduled fires start per tick; the rest wait for the next."))
    yield
    hb.addWidget(_number_row("heartbeat.ephemeral_ttl_seconds", "Fresh Session TTL",
                             60, 86400, 60, 0, "s",
                             "A fire with session: fresh runs in a throwaway session deleted after this long."))
    yield
    layout.addWidget(hb_card)
    yield

    # Valkey L3 KV Cache — proxy.valkey_cache.*
    vcard, vbody = _card("Valkey L3 KV Cache & Prefix Router",
                         "proxy.valkey_cache.* — optional RESP2 remote L3 KV store (Valkey 9.2 PHSET/PHGET or Redis fallback) "
                         "monitored in Observe.")
    yield
    vbody.addWidget(_toggle_row("proxy.valkey_cache.enabled", "Enable Valkey L3 KV cache",
                                "Off by default; restart or reload config after changing URL.", default=False))
    yield
    vbody.addWidget(_dependent(
        _line_row("proxy.valkey_cache.url", "Valkey / Redis URL", "redis://127.0.0.1:6379",
                  "RESP endpoint (redis://host:port or valkey://host:port)."),
        ["proxy.valkey_cache.enabled"], lambda on: bool(on)))
    yield
    vbody.addWidget(_dependent(
        _number_row("proxy.valkey_cache.ttl_sec", "KV Chunk TTL", 0, 604800, 60, 3600, "s",
                    "0 = no expiry; prevents stale eviction storms."),
        ["proxy.valkey_cache.enabled"], lambda on: bool(on)))
    yield
    vbody.addWidget(_dependent(
        _number_row("proxy.valkey_cache.chunk_mb", "Max Chunk Size", 1, 32, 1, 16, "MiB",
                    "Strict <= 32 MiB chunks keep single-threaded Valkey I/O responsive."),
        ["proxy.valkey_cache.enabled"], lambda on: bool(on)))
    yield
    vbody.addWidget(_dependent(
        _number_row("proxy.valkey_cache.max_skew", "Router Queue Skew Cap", 1, 32, 1, 3, "",
                    "Max active-request skew before CacheAwareRouter spills away from the prefix-hot worker."),
        ["proxy.valkey_cache.enabled"], lambda on: bool(on)))
    yield
    layout.addWidget(vcard)
    yield

    # Tailscale Funnel — public HTTPS URL for this machine + copy + live status
    ts_card, ts_refresh = _tailscale_funnel_card()
    yield
    layout.addWidget(ts_card)
    yield

    layout.addStretch(1)
    # Window calls refresh() every 1s; tailscale_status is TTL-cached so this is cheap.
    def _refresh() -> None:
        ts_refresh(force=False)
        behavior_matrix.tick()
    scroll.refresh = _refresh  # type: ignore[attr-defined]
    return scroll


def _tailscale_funnel_card() -> tuple[QFrame, Any]:
    """Proxy-tab card showing the Tailscale Funnel URL + Copy button + live status."""
    from PySide6.QtWidgets import QApplication

    card, body = _card("Tailscale Funnel",
                       "Public HTTPS URL for this machine's proxy, served via Tailscale Funnel")
    body.addWidget(_toggle_row("proxy.tailscale_funnel", "Reachable from the internet",
                               "Off by default. The proxy has no login: while this is on, anyone who finds the address can use "
                               "your models, agents, tasks and files. Needed for the Claude Office add-ins. Applies right away."))
    _funnel_live()

    # Status row: colored dot + label + manual refresh
    status_w = QWidget()
    srow = QHBoxLayout(status_w)
    srow.setContentsMargins(0, 0, 0, 0)
    srow.setSpacing(8)
    dot = QLabel("●")
    status_lbl = QLabel("Checking…")
    status_lbl.setProperty("class", "toggle_label")
    refresh_btn = QPushButton("Refresh")
    srow.addWidget(dot, 0, Qt.AlignmentFlag.AlignVCenter)
    srow.addWidget(status_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
    srow.addStretch(1)
    srow.addWidget(refresh_btn)
    body.addWidget(status_w)

    # URL row: read-only selectable field + Copy
    url_w = QWidget()
    urow = QHBoxLayout(url_w)
    urow.setContentsMargins(0, 0, 0, 0)
    urow.setSpacing(8)
    url_le = QLineEdit()
    url_le.setReadOnly(True)
    url_le.setPlaceholderText("(unavailable — Tailscale not connected)")
    copy_btn = QPushButton("Copy")
    urow.addWidget(url_le, 1)
    urow.addWidget(copy_btn)
    body.addWidget(url_w)

    def _copy() -> None:
        txt = url_le.text().strip()
        if not txt:
            return
        QApplication.clipboard().setText(txt)
        copy_btn.setText("Copied!")
        QTimer.singleShot(1200, lambda: copy_btn.setText("Copy"))

    copy_btn.clicked.connect(_copy)

    def refresh(force: bool = False) -> None:
        st = tailscale_status(force=force)
        dns = st.get("dns_name", "")
        url = tailscale_funnel_url(dns, 443)  # proxy funnel = https 443
        if url_le.text() != url:
            url_le.setText(url)
        copy_btn.setEnabled(bool(url))

        proxy_enabled = bool(get_path(read_settings(), "proxy.enabled", False))
        if get_path(read_settings(), "proxy.tailscale_funnel", False) is not True:
            dot.setStyleSheet(f"color: {FG_MUTE};")
            status_lbl.setText("Off: not reachable from the internet")
        elif st.get("connected"):
            dot.setStyleSheet(f"color: {OK};")
            status_lbl.setText("Connected — funnel live"
                               if proxy_enabled
                               else "Connected — enable the proxy to serve the funnel")
        elif st.get("pending"):
            dot.setStyleSheet(f"color: {WARN};")
            status_lbl.setText("Checking…")
        else:
            dot.setStyleSheet(f"color: {ERR};")
            status_lbl.setText(st.get("error") or "Not connected")

    refresh_btn.clicked.connect(lambda: refresh(force=True))
    refresh()
    return card, refresh


# ══════════════════════════════════════════════════════════════════════
# MCP / Managed / Telegram / Voice / Computer / Sessions / Logs
# ══════════════════════════════════════════════════════════════════════

def _mcp(window) -> QWidget:
    import pkgutil
    import os
    import mcp_server.tools as _tools_pkg
    from proxy.runtime_state import set_tool, is_mcp_tool_enabled

    scroll, _, layout = _page()
    card, body = _card("MCP Server",
                       "mcp_server.* — streamable-HTTP MCP for outside clients. Each module switch under "
                       "Registered Tools loads that module at startup (changing one needs a restart); off "
                       "removes its tools from the MCP server AND from the proxy's Managed Tools below.")
    body.addWidget(_toggle_row("mcp_server.enabled", "Enabled",
                                "Streamable HTTP MCP server for external clients. Starts / stops right "
                                "away; host/port changes need a restart."))
    _mcp_live_start()

    body.addWidget(_section_header("Network"))
    # Nothing is bound while the MCP server is off.
    body.addWidget(_dependent(
        _line_row("mcp_server.host", "Host", "127.0.0.1"),
        ["mcp_server.enabled"], lambda e: bool(e)))
    # Nothing is bound while the MCP server is off.
    body.addWidget(_dependent(
        _number_row("mcp_server.port", "Port", 1024, 65535, 1, 0),
        ["mcp_server.enabled"], lambda e: bool(e)))
    # Nothing is bound while the MCP server is off.
    body.addWidget(_dependent(
        _list_row("mcp_server.cors_origins", "CORS Origins",
                              "Allowed origins for the MCP HTTP server (one per line). Empty = no CORS.",
                              "https://example.com"),
        ["mcp_server.enabled"], lambda e: bool(e)))

    body.addWidget(_section_header("Registered Tools"))
    tools_wrap = QWidget()
    tw = QVBoxLayout(tools_wrap)
    tw.setContentsMargins(0, 0, 0, 0)
    tw.setSpacing(10)
    body.addWidget(tools_wrap)
    layout.addWidget(card)
    layout.addStretch(1)

    # Cache for toggles so refresh can sync state
    toggles: dict[str, Toggle] = {}

    def _rebuild() -> None:
        for i in reversed(range(tw.count())):
            w = tw.itemAt(i).widget()
            if w: w.deleteLater()
        toggles.clear()

        pkg_dir = os.path.dirname(_tools_pkg.__file__)
        tool_modules = [name for _, name, _ in pkgutil.iter_modules([pkg_dir])]

        if not tool_modules:
            l = QLabel("—  No tool modules found")
            l.setStyleSheet(f"color: {FG_MUTE};")
            tw.addWidget(l)
            return

        for name in sorted(tool_modules):
            enabled = is_mcp_tool_enabled(name)
            t = Toggle()
            t.setChecked(enabled)
            def _toggle(_s, n=name, widget=t):
                set_tool("mcp_tools", n, widget.isChecked())
            t.stateChanged.connect(_toggle)
            toggles[name] = t

            tw.addWidget(_row(row_label(humanize(name), "", name),
                               _wrap_align(t, Qt.AlignmentFlag.AlignLeft)))


    def refresh() -> None:
        # For now, just sync toggles with runtime_state
        from proxy.runtime_state import load
        current_state = load().get("mcp_tools", {})
        for name, t in toggles.items():
            enabled = current_state.get(name, True)
            if t.isChecked() != enabled:
                t.blockSignals(True)
                t.setChecked(enabled)
                t.blockSignals(False)

    _rebuild()
    scroll.refresh = refresh  # type: ignore[attr-defined]
    return scroll


def _managed(window) -> QWidget:
    scroll, _, layout = _page()
    card, body = _card("Managed Tools (live, proxy only)",
                       "Proxy-injected tools — WebSearch, code_execution, speak, transcribe, + bridged MCP. "
                       "A switch here is a live, proxy-only filter: a tool must also be in the request's "
                       "Inject Managed Tools list (Proxy → Behavior → Inject Managed Tools, Global or the "
                       "matching client profile's column) and "
                       "registered at all (MCP Server → Registered Tools above loads the module; DocGraph tools need "
                       "its host; design_* need TeleDesign → Offer design tools to local models).")
    rows_wrap = QVBoxLayout()
    rows_wrap.setSpacing(10)
    body.addLayout(rows_wrap)

    layout.addWidget(card)

    layout.addStretch(1)

    # name -> Toggle widget, so refresh can sync state without rebuilding.
    toggles: dict[str, Toggle] = {}
    # prefix -> (master Toggle, [child names]) for grouped sections.
    group_toggles: dict[str, tuple[Toggle, list[str]]] = {}
    # Tracks last tool ordering so we only tear down on actual changes.
    last_names: list[str] = []
    empty_label: QLabel | None = None

    def _rebuild(tools: list[dict]) -> None:
        nonlocal empty_label
        for i in reversed(range(rows_wrap.count())):
            w = rows_wrap.itemAt(i).widget()
            if w:
                w.deleteLater()
        toggles.clear()
        group_toggles.clear()
        empty_label = None
        if not tools:
            empty_label = QLabel("No managed tools registered.")
            empty_label.setStyleSheet(f"color: {FG_MUTE};")
            rows_wrap.addWidget(empty_label)
            return
        from proxy.runtime_state import set_tool
        # Group rows by leading prefix so families (e.g. docgraph_*) render
        # under a single header with └─ child indentation, like the Kokoro
        # endpoint hangs off Speak. Prefix has to appear at least twice to
        # qualify; lone tools render as flat top-level rows.
        from collections import Counter
        prefixes = Counter()
        for t in tools:
            n = t.get("name", "")
            if "_" in n:
                prefixes[n.split("_", 1)[0]] += 1
        group_prefixes = {p for p, c in prefixes.items() if c >= 2}
        seen_groups: set[str] = set()

        # Buffer for the docgraph group — rendered as a 2-column grid above
        # the rest of the managed tools instead of one tall column.
        docgraph_cells: list[tuple[QWidget, QWidget]] = []

        def _flush_docgraph_grid() -> None:
            if not docgraph_cells:
                return
            for start in range(0, len(docgraph_cells), 2):
                chunk = docgraph_cells[start:start + 2]
                row_w = QWidget()
                hl = QHBoxLayout(row_w)
                hl.setContentsMargins(0, 0, 0, 0)
                hl.setSpacing(14)
                for (lw, tw) in chunk:
                    cell = QWidget()
                    cl = QHBoxLayout(cell)
                    cl.setContentsMargins(0, 0, 0, 0)
                    cl.setSpacing(6)
                    cl.addWidget(lw, 1)
                    cl.addWidget(_wrap_align(tw, Qt.AlignmentFlag.AlignLeft), 0)
                    hl.addWidget(cell, 1)
                # Pad short final row so cell widths stay consistent
                for _ in range(2 - len(chunk)):
                    hl.addWidget(QWidget(), 1)
                rows_wrap.addWidget(row_w)
            docgraph_cells.clear()

        docgraph_tools = [t for t in tools if t.get("name", "").startswith("docgraph_")]
        other_tools = [t for t in tools if not t.get("name", "").startswith("docgraph_")]

        def _render_docgraph_group() -> None:
            if not docgraph_tools:
                return
            prefix = "docgraph"
            seen_groups.add(prefix)
            hdr_label = QLabel(humanize(prefix))
            hdr_label.setStyleSheet(
                f"color: {FG}; font-size: 13px; font-weight: 500; "
                f"text-transform: uppercase; letter-spacing: 0.06em; "
                f"padding-top: 4px;"
            )
            children = [x.get("name", "") for x in docgraph_tools]
            any_on = any(bool(x.get("enabled", True)) for x in docgraph_tools)
            grp_toggle = Toggle()
            grp_toggle.setChecked(any_on)

            def _grp_toggle(_s: int, names=tuple(children), gw=grp_toggle) -> None:
                on = gw.isChecked()
                for cn in names:
                    cw = toggles.get(cn)
                    if cw is None:
                        continue
                    if cw.isChecked() != on:
                        cw.setChecked(on)

            grp_toggle.stateChanged.connect(_grp_toggle)
            group_toggles[prefix] = (grp_toggle, list(children))
            rows_wrap.addWidget(_row(hdr_label,
                                      _wrap_align(grp_toggle, Qt.AlignmentFlag.AlignLeft)))

            for t in docgraph_tools:
                name = t.get("name", "?")
                enabled = t.get("enabled", True)
                t_widget = Toggle()
                t_widget.setChecked(enabled)

                def _toggle(_s: int, n=name, tw=t_widget) -> None:
                    set_tool("managed_tools", n, tw.isChecked())

                t_widget.stateChanged.connect(_toggle)
                toggles[name] = t_widget

                tail = name[len(prefix) + 1:] if name.startswith(prefix + "_") else name
                label_w = row_label(f"  └─ {humanize(tail)}", "", name)
                docgraph_cells.append((label_w, t_widget))

            _flush_docgraph_grid()

        _render_docgraph_group()

        for t in other_tools:
            name = t.get("name", "?")
            nl = name.lower()
            enabled = t.get("enabled", True)

            prefix = name.split("_", 1)[0] if "_" in name else ""
            in_group = prefix in group_prefixes

            # Leaving the docgraph block — flush whatever we collected
            # before rendering the next (non-docgraph) row.
            if in_group and prefix not in seen_groups:
                seen_groups.add(prefix)
                hdr_label = QLabel(humanize(prefix))
                hdr_label.setStyleSheet(
                    f"color: {FG}; font-size: 13px; font-weight: 500; "
                    f"text-transform: uppercase; letter-spacing: 0.06em; "
                    f"padding-top: 4px;"
                )
                # Master toggle for the whole group: ON if any child is on,
                # toggling sets every child to that state.
                children = [x.get("name", "") for x in tools
                            if x.get("name", "").startswith(prefix + "_")]
                any_on = any(
                    bool(x.get("enabled", True)) for x in tools
                    if x.get("name", "") in children
                )
                grp_toggle = Toggle()
                grp_toggle.setChecked(any_on)

                def _grp_toggle(_s: int, names=tuple(children), gw=grp_toggle) -> None:
                    on = gw.isChecked()
                    for cn in names:
                        cw = toggles.get(cn)
                        if cw is None:
                            continue
                        if cw.isChecked() != on:
                            cw.setChecked(on)  # cascades through child stateChanged
                grp_toggle.stateChanged.connect(_grp_toggle)
                group_toggles[prefix] = (grp_toggle, list(children))
                rows_wrap.addWidget(_row(hdr_label,
                                          _wrap_align(grp_toggle, Qt.AlignmentFlag.AlignLeft)))

            t_widget = Toggle()
            t_widget.setChecked(enabled)
            def _toggle(_s: int, n=name, tw=t_widget) -> None:
                set_tool("managed_tools", n, tw.isChecked())
            t_widget.stateChanged.connect(_toggle)
            toggles[name] = t_widget

            if in_group:
                # Tail of the name after the prefix, humanized.
                tail = name[len(prefix) + 1:] if name.startswith(prefix + "_") else name
                label_text = f"  └─ {humanize(tail)}"
            else:
                label_text = humanize(name)

            label_w = row_label(label_text, "", name)
            rows_wrap.addWidget(_row(label_w,
                                      _wrap_align(t_widget, Qt.AlignmentFlag.AlignLeft)))


    def refresh() -> None:
        nonlocal last_names
        tools = build_status().get("managed", [])
        names = [t.get("name", "?") for t in tools]
        if names != last_names:
            _rebuild(tools)
            last_names = names
            return
        # Same set of tools — just sync check state without animating or
        # re-triggering the stateChanged -> set_tool write.
        for t in tools:
            name = t.get("name", "?")
            enabled = bool(t.get("enabled", True))
            tw = toggles.get(name)
            if tw is None or tw.isChecked() == enabled:
                continue
            tw.blockSignals(True)
            tw.setChecked(enabled)
            tw.blockSignals(False)
        # Reflect mixed/all-on/all-off state on the group master toggles.
        for prefix, (gw, children) in group_toggles.items():
            on_states = [bool(toggles[c].isChecked()) for c in children if c in toggles]
            if not on_states:
                continue
            any_on = any(on_states)
            if gw.isChecked() != any_on:
                gw.blockSignals(True)
                gw.setChecked(any_on)
                gw.blockSignals(False)
    scroll.refresh = refresh  # type: ignore[attr-defined]
    refresh()
    return scroll


def _telegram(window) -> QWidget:
    scroll, _, layout = _page()

    # ── Live controls card ────────────────────────────────────────────
    from tray.qt_docgraph import _status_pill, _run  # reuse same helpers
    from tray.qt_theme import OK, ERR, FG_MUTE

    ctrl_card, cb = _card("Bot Control", "Start · Stop · Restart the Telegram polling loop")

    cb.addWidget(_toggle_row("telegram.auto_start",
                              "Auto-start",
                              "Start the bot automatically when Telecode launches.", default=True))
    cb.addWidget(_toggle_row("telegram.auto_restart",
                              "Auto-restart",
                              "Re-start polling if the updater stops unexpectedly.", default=True))

    actions_w = QWidget()
    ar = QHBoxLayout(actions_w)
    ar.setContentsMargins(0, 0, 0, 0); ar.setSpacing(8)
    start_btn   = QPushButton("▶ Start"); start_btn.setProperty("class", "primary")
    stop_btn    = QPushButton("Stop");    stop_btn.setProperty("class", "danger")
    restart_btn = QPushButton("Restart")
    ar.addWidget(start_btn); ar.addWidget(stop_btn); ar.addWidget(restart_btn)
    ar.addStretch(1)
    cb.addWidget(_row(row_label("Actions"), actions_w))

    def _bot_status_text() -> tuple[bool, str]:
        try:
            from bot.supervisor import status_snapshot
            s = status_snapshot()
        except Exception as exc:
            return False, f"err: {exc}"
        if s.get("alive"):
            return True, "polling"
        err = s.get("last_error")
        if err:
            return False, f"error: {err[:60]}"
        return False, "stopped"

    status_pill, refresh_pill = _status_pill(_bot_status_text)
    cb.addWidget(_row(row_label("Status"), status_pill))

    def _refresh_ctrl() -> None:
        try:
            from bot.supervisor import status_snapshot
            s = status_snapshot()
            alive = bool(s.get("alive"))
            busy  = bool(s.get("busy"))
        except Exception:
            alive = busy = False
        start_btn.setEnabled(not alive and not busy)
        stop_btn.setEnabled(alive and not busy)
        restart_btn.setEnabled(alive and not busy)
        refresh_pill()

    def _on_start():
        async def _go():
            from bot.supervisor import get_supervisor
            sup = get_supervisor()
            if sup:
                await sup.start()
        _run(window, _go)

    def _on_stop():
        async def _go():
            from bot.supervisor import get_supervisor
            sup = get_supervisor()
            if sup:
                await sup.stop()
        _run(window, _go)

    def _on_restart():
        async def _go():
            from bot.supervisor import get_supervisor
            sup = get_supervisor()
            if sup:
                await sup.restart()
        _run(window, _go)

    start_btn.clicked.connect(_on_start)
    stop_btn.clicked.connect(_on_stop)
    restart_btn.clicked.connect(_on_restart)
    _refresh_ctrl()
    layout.addWidget(ctrl_card)

    # ── Credentials / access card ─────────────────────────────────────
    bot_card, bb = _card("Telegram Bot", "telegram.* — token + group + access")
    bb.addWidget(_password_row("telegram.bot_token", "Bot Token", "123456:ABC-DEF...",
                                "From @BotFather. Restart required after change."))
    bb.addWidget(_number_row("telegram.group_id", "Group ID",
                              -10000000000000.0, 10000000000000.0, 1, 0, "",
                              "Numeric chat id (negative for supergroups). Restart required."))
    bb.addWidget(_int_list_row("telegram.allowed_user_ids", "Allowed User IDs",
                                "Whitelist of Telegram user ids. Empty = anyone in the group.",
                                "one user_id per line"))
    layout.addWidget(bot_card)

    scroll.refresh = _refresh_ctrl  # type: ignore[attr-defined]

    paths_card, pb = _card("Paths", "paths.store_path — relative paths anchor to the settings.json directory")
    pb.addWidget(_line_row("paths.store_path", "Store Path", "./data/telecode.json",
                            "Topic mapping JSON — survives restarts."))
    layout.addWidget(paths_card)

    stream_card, sb = _card("Streaming", "Telegram message edit + PTY flush tuning")
    sb.addWidget(_number_row("streaming.max_message_length", "Max Message Length",   500, 4096, 100, 0))
    sb.addWidget(_number_row("streaming.idle_timeout_sec",   "Session Idle Timeout", 60, 86400, 60, 0, "s"))
    sb.addWidget(_number_row("streaming.idle_sec",           "PTY Idle Threshold",   0.3, 10.0, 0.1, 1, "s",
                              "Global default. Tools → <tool> → Streaming Overrides can override it per tool."))
    sb.addWidget(_number_row("streaming.max_wait_sec",       "PTY Max Wait",         1.0, 30.0, 0.5, 1, "s",
                              "Global default. Tools → <tool> → Streaming Overrides can override it per tool."))
    sb.addWidget(_toggle_row("streaming.dump_raw_pty",       "Dump Raw PTY",
                              "Write raw PTY bytes to data/logs/pty_<cmd>_<timestamp>.bin + .txt for diagnosing missing-output issues. Restart the bot after toggling."))
    layout.addWidget(stream_card)

    cap_card, cb = _card("Capture", "Screen image / video intervals")
    cb.addWidget(_number_row("capture.image_interval", "Image Interval", 1, 300, 1, 0, "s"))
    cb.addWidget(_number_row("capture.video_interval", "Video Chunk",    10, 600, 10, 0, "s"))
    layout.addWidget(cap_card)


    layout.addStretch(1)
    return scroll


def _audio(window) -> QWidget:
    """Unified STT + TTS section. Both talk to the same VoxType server
    (or any OpenAI-compatible STT/TTS endpoint) via different routes
    on a shared base URL — single port, two cards."""
    from voice.health import get_status as _voice_status

    scroll, _, layout = _page()

    # ── STT card ────────────────────────────────────────────────────
    stt_card, stt_body = _card("STT",
                                "Speech-to-text via OpenAI /v1/audio/transcriptions")
    stt_body.addWidget(_toggle_row("voice.stt.enabled", "Enabled", default=True, help_text=
                                    "Speech-to-text for Telegram voice messages and the transcribe "
                                    "tool (MCP and proxy)."))

    stt_pill = QLabel("⚪ untested")
    stt_pill.setProperty("class", "stat_pill")
    stt_pill.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
    stt_body.addWidget(_row(row_label("Health",
                                        "Reflects the outcome of the most recent transcribe request. "
                                        "No background probing — status only changes when a voice message is processed."),
                             _wrap_align(stt_pill, Qt.AlignmentFlag.AlignLeft)))

    # No endpoint to talk to while STT is off.
    stt_body.addWidget(_dependent(
        _line_row("voice.stt.base_url", "Endpoint",
                                   "http://127.0.0.1:6600/v1",
                                   "Host + port of the STT server (VoxType by default). "
                                   "VoxType picks the STT model from its own settings — "
                                   "telecode only addresses the endpoint. The one STT endpoint: "
                                   "Telegram voice messages and the transcribe tool (MCP and "
                                   "proxy) both use it."),
        ["voice.stt.enabled"], lambda e: bool(e)))

    # STT Test button
    from voice.stt import transcribe as _stt_transcribe, HELLO_WORLD_AUDIO
    stt_test_btn = QPushButton("Run Test")
    stt_test_btn.setFixedWidth(80)
    stt_test_btn.setProperty("class", "ghost")

    def _run_stt_test() -> None:
        stt_test_btn.setEnabled(False)
        stt_test_btn.setText("Testing...")

        async def _run() -> None:
            try:
                await _stt_transcribe(HELLO_WORLD_AUDIO, filename="test.wav", timeout=5.0)
                refresh()
            except Exception as e:
                log.warning("STT test failed: %s", e)
            finally:
                stt_test_btn.setEnabled(True)
                stt_test_btn.setText("Run Test")

        schedule(window.bot_loop, _run())

    stt_test_btn.clicked.connect(_run_stt_test)
    stt_body.addWidget(_row(row_label("Test",
                                        "Send a sample 'Hello World' audio to verify the endpoint."),
                             _wrap_align(stt_test_btn, Qt.AlignmentFlag.AlignLeft)))

    layout.addWidget(stt_card)

    # ── TTS card ────────────────────────────────────────────────────
    tts_card, tts_body = _card("TTS",
                                "Text-to-speech via OpenAI /v1/audio/speech")
    tts_body.addWidget(_toggle_row("voice.tts.enabled", "Enabled", default=True, help_text=
                                    "Allow telecode to synthesise audio via the TTS endpoint — "
                                    "the speak tool (MCP and proxy) and the test below."))

    tts_pill = QLabel("⚪ untested")
    tts_pill.setProperty("class", "stat_pill")
    tts_pill.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
    tts_body.addWidget(_row(row_label("Health",
                                        "Updated by real /v1/audio/speech calls. No background probing."),
                             _wrap_align(tts_pill, Qt.AlignmentFlag.AlignLeft)))

    # No endpoint to talk to while TTS is off.
    tts_body.addWidget(_dependent(
        _line_row("voice.tts.base_url", "Endpoint",
                                   "http://127.0.0.1:6600/v1",
                                   "Host + port of the TTS server (VoxType by default). "
                                   "VoxType picks the TTS model + voice from its own "
                                   "settings — telecode only addresses the endpoint. The one TTS "
                                   "endpoint: the speak tool (MCP and proxy) uses it too."),
        ["voice.tts.enabled"], lambda e: bool(e)))

    # TTS Test button — synthesizes a short phrase and stores the WAV.
    from voice.tts import synthesize as _tts_synthesize, HELLO_WORLD_TEXT
    tts_test_btn = QPushButton("Run Test")
    tts_test_btn.setFixedWidth(80)
    tts_test_btn.setProperty("class", "ghost")

    def _run_tts_test() -> None:
        tts_test_btn.setEnabled(False)
        tts_test_btn.setText("Testing...")

        async def _run() -> None:
            try:
                await _tts_synthesize(HELLO_WORLD_TEXT, timeout=10.0)
                refresh()
            except Exception as e:
                log.warning("TTS test failed: %s", e)
            finally:
                tts_test_btn.setEnabled(True)
                tts_test_btn.setText("Run Test")

        schedule(window.bot_loop, _run())

    tts_test_btn.clicked.connect(_run_tts_test)
    tts_body.addWidget(_row(row_label("Test",
                                        "Synthesise a short phrase to verify the endpoint."),
                             _wrap_align(tts_test_btn, Qt.AlignmentFlag.AlignLeft)))

    layout.addWidget(tts_card)

    def _paint_pill(pill: QLabel, configured: bool, last_checked: bool,
                     reachable: bool) -> None:
        if not configured:
            pill.setText("⚫ disabled")
            pill.setProperty("class", "stat_pill")
        elif not last_checked:
            pill.setText("⚪ untested")
            pill.setProperty("class", "stat_pill")
        elif reachable:
            pill.setText("🟢 reachable")
            pill.setProperty("class", "stat_pill stat_pill_ok")
        else:
            pill.setText("🔴 last call failed")
            pill.setProperty("class", "stat_pill stat_pill_err")
        pill.style().unpolish(pill); pill.style().polish(pill)

    def refresh() -> None:
        vs = _voice_status()
        _paint_pill(stt_pill, vs.stt_configured, vs.stt_last_checked, vs.stt_reachable)
        _paint_pill(tts_pill, vs.tts_configured, vs.tts_last_checked, vs.tts_reachable)

    scroll.refresh = refresh  # type: ignore[attr-defined]
    refresh()

    layout.addStretch(1)
    return scroll


def _sessions(window) -> QWidget:
    scroll, _, layout = _page()
    card, body = _card("Active Sessions")
    table = QTableWidget(0, 5)
    table.setHorizontalHeaderLabels(["Backend", "Key", "User", "Thread", "Age"])
    table.verticalHeader().setVisible(False)
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    table.setAlternatingRowColors(True)
    table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
    body.addWidget(table)

    actions = QWidget()
    al = QHBoxLayout(actions)
    al.setContentsMargins(0, 0, 0, 0)
    kill_sel = QPushButton("Kill Selected")
    kill_sel.setProperty("class", "danger")
    kill_all = QPushButton("Kill All")
    kill_all.setProperty("class", "danger")
    al.addStretch(1)
    al.addWidget(kill_sel)
    al.addWidget(kill_all)
    body.addWidget(actions)

    def _kill_selected():
        row = table.currentRow()
        if row < 0:
            return
        uid = int(table.item(row, 2).data(Qt.ItemDataRole.UserRole))
        key = table.item(row, 1).text()
        async def _do():
            from bot.rate import _session_mgr
            if _session_mgr is not None:
                await _session_mgr.kill_session(uid, key)
        schedule(window.bot_loop, _do())
    def _kill_all():
        async def _do():
            from bot.rate import _session_mgr
            if _session_mgr is None: return
            for uid in list(_session_mgr._sessions.keys()):
                await _session_mgr.kill_all_sessions(uid)
        schedule(window.bot_loop, _do())
    kill_sel.clicked.connect(_kill_selected)
    kill_all.clicked.connect(_kill_all)

    layout.addWidget(card)
    layout.addStretch(1)

    def refresh() -> None:
        sessions = build_status().get("sessions", [])
        table.setRowCount(len(sessions))
        for i, s in enumerate(sessions):
            vals = [
                s.get("backend", "?"),
                s.get("key", "?"),
                str(s.get("user_id", "?")),
                str(s.get("thread_id", "—")),
                f"{int(s.get('age_sec', 0) // 60)}m",
            ]
            for j, v in enumerate(vals):
                item = QTableWidgetItem(v)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                table.setItem(i, j, item)
            # store user_id on the User column cell for kill-by-row
            table.item(i, 2).setData(Qt.ItemDataRole.UserRole, s.get("user_id"))
        kill_sel.setEnabled(bool(sessions))
        kill_all.setEnabled(bool(sessions))
    scroll.refresh = refresh  # type: ignore[attr-defined]
    refresh()
    return scroll


def _logs(window) -> QWidget:
    """Live-tailing log viewer with level coloring."""
    import os, re, subprocess, sys as _s
    from PySide6.QtCore import QRegularExpression
    from PySide6.QtGui import (
        QTextCharFormat, QColor, QSyntaxHighlighter, QFont, QTextCursor,
    )
    from PySide6.QtWidgets import QPlainTextEdit, QCheckBox
    from tray.qt_helpers import settings_path as _sp
    from tray.qt_theme import ACCENT, WARN, ERR, OK, FG_DIM, FG_MUTE, BG_ELEV

    LOG_FILES = [
        "telecode.log", "telecode.log.prev",
        "llama.log",    "llama.log.prev",
        "proxy.log",    "proxy.log.prev",
        "mcp.log",      "mcp.log.prev",
        "bot.log",      "bot.log.prev",
        "voice.log",    "voice.log.prev",
        "docgraph.log",        "docgraph.log.prev",
        "docgraph_index.log",  "docgraph_index.log.prev",
        "docgraph_wiki.log",   "docgraph_wiki.log.prev",
        "docgraph_watch.log",  "docgraph_watch.log.prev",
        "docgraph_serve.log",  "docgraph_serve.log.prev",
        "docgraph_daemon.log", "docgraph_daemon.log.prev",
        "cli_audit.log",
        "tray-bot.stderr.log",
    ]
    MAX_TAIL_BYTES = 512 * 1024  # last ~512 KB is plenty for UI

    def _get_log_files():
        """Get all standard log files + any in task_logs + raw PTY dumps."""
        out = list(LOG_FILES)
        try:
            task_log_dir = _sp().parent / "data" / "task_logs"
            if task_log_dir.exists():
                for f in task_log_dir.iterdir():
                    if f.is_file() and f.suffix in (".log", ".jsonl"):
                        out.append(f"task_logs/{f.name}")
        except Exception:
            pass
        # Raw PTY dumps (.txt only — .bin is binary, not viewable)
        try:
            logs_dir = _sp().parent / "data" / "logs"
            if logs_dir.exists():
                pty_dumps = sorted(
                    (f for f in logs_dir.iterdir()
                     if f.is_file() and f.name.startswith("pty_") and f.suffix == ".txt"),
                    key=lambda f: f.stat().st_mtime,
                    reverse=True,
                )
                for f in pty_dumps[:20]:  # cap at 20 most recent
                    out.append(f.name)
        except Exception:
            pass
        # Per-repo docgraph mcp child logs: docgraph_mcp_<slug>.log
        try:
            logs_dir = _sp().parent / "data" / "logs"
            if logs_dir.exists():
                for f in sorted(logs_dir.iterdir(), key=lambda f: f.name):
                    name = f.name
                    if (f.is_file() and name.startswith("docgraph_mcp_")
                            and (name.endswith(".log") or name.endswith(".log.prev"))):
                        out.append(name)
        except Exception:
            pass
        return out

    class LogHighlighter(QSyntaxHighlighter):
        """Color timestamps, levels, logger names, tracebacks, numbers."""
        def __init__(self, doc):
            super().__init__(doc)
            def fmt(color: str, bold: bool = False) -> QTextCharFormat:
                f = QTextCharFormat()
                f.setForeground(QColor(color))
                if bold:
                    f.setFontWeight(QFont.Weight.DemiBold)
                return f
            self._rules = [
                # timestamp: 2026-04-19 13:00:32,913
                (QRegularExpression(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}[,\.]?\d*"), fmt(FG_MUTE)),
                # level tokens
                (QRegularExpression(r"\b(CRITICAL|FATAL)\b"), fmt("#e6a39c", True)),
                (QRegularExpression(r"\b(ERROR|ERR)\b"),      fmt(ERR, True)),
                (QRegularExpression(r"\b(WARN(ING)?)\b"),     fmt(WARN, True)),
                (QRegularExpression(r"\b(INFO)\b"),           fmt(ACCENT, True)),
                (QRegularExpression(r"\b(DEBUG|TRACE)\b"),    fmt(FG_DIM, True)),
                # logger name in brackets: [telecode.tray]
                (QRegularExpression(r"\[[\w\.\-]+\]"), fmt(OK)),
                # python traceback
                (QRegularExpression(r'^\s*File\s+".+?",\s+line\s+\d+.*$'), fmt("#c495d4")),
                (QRegularExpression(r"^\s*Traceback \(most recent call last\):.*$"), fmt(ERR, True)),
                (QRegularExpression(r"^\s*\w*(Error|Exception):.*$"), fmt(ERR)),
                # URLs
                (QRegularExpression(r"https?://\S+"), fmt(ACCENT)),
                # JSON Highlighting (for JSONL task logs)
                (QRegularExpression(r'"[^"\\]*(?:\\.[^"\\]*)*"\s*:'), fmt(ACCENT, True)),   # keys
                (QRegularExpression(r':\s*"[^"\\]*(?:\\.[^"\\]*)*"'), fmt(OK)),              # string vals
                (QRegularExpression(r'\b(true|false|null)\b'),        fmt(WARN, True)),      # keywords
                # numbers (soft)
                (QRegularExpression(r"\b\d+(\.\d+)?\b"), fmt("#b8c4b8")),
            ]

        def highlightBlock(self, text: str) -> None:
            # every insert into a line styles the whole line again: a long JSON line took seconds. Its start is enough
            text = text[:1000]
            for rx, f in self._rules:
                it = rx.globalMatch(text)
                while it.hasNext():
                    m = it.next()
                    self.setFormat(m.capturedStart(), m.capturedLength(), f)

    scroll, _, layout = _page()
    card, body = _card("Logs", "Live-tailing viewer · auto-refreshes")

    # ── Top bar: file picker + actions ───────────────────────────────
    top = QHBoxLayout()
    top.setSpacing(8)

    picker = QComboBox()

    def _fill_picker(files) -> None:
        cur = picker.currentText()
        picker.blockSignals(True)
        picker.clear()
        for n in files:
            picker.addItem(n)
        if cur in files:
            picker.setCurrentText(cur)
        picker.blockSignals(False)

    def _refresh_picker():
        # task_logs/ holds a file per task (thousands): list it on a worker
        run_in_bg(_get_log_files, lambda files, err: _fill_picker(files or list(LOG_FILES)),
                  key=f"logs.list.{id(picker)}", owner=picker)

    _fill_picker(list(LOG_FILES))       # the standard logs at once, the rest when listed
    _refresh_picker()
    picker.setMinimumWidth(240)

    size_label = QLabel("—")
    size_label.setStyleSheet(f"color: {FG_MUTE}; font-size: 11px;")

    refresh_picker_btn = QPushButton("↻")
    refresh_picker_btn.setToolTip("Refresh file list")
    refresh_picker_btn.setProperty("class", "ghost icon")
    refresh_picker_btn.setFixedWidth(30)
    refresh_picker_btn.clicked.connect(_refresh_picker)

    follow_cb = Toggle()
    follow_cb.setChecked(True)
    follow_lbl = QLabel("Follow")
    follow_lbl.setProperty("class", "toggle_label")

    clear_btn = QPushButton("Clear View")
    clear_btn.setProperty("class", "ghost")
    open_btn = QPushButton("Open Externally")
    open_btn.setProperty("class", "ghost")
    reveal_btn = QPushButton("Reveal Folder")
    reveal_btn.setProperty("class", "ghost")

    top.addWidget(picker)
    top.addWidget(refresh_picker_btn)
    top.addWidget(size_label)
    top.addStretch(1)
    top.addWidget(follow_lbl)
    top.addWidget(follow_cb)
    top.addSpacing(8)
    top.addWidget(clear_btn)
    top.addWidget(open_btn)
    top.addWidget(reveal_btn)
    body.addLayout(top)

    # ── Viewer ───────────────────────────────────────────────────────
    viewer = QPlainTextEdit()
    viewer.setReadOnly(True)
    viewer.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
    viewer.setStyleSheet(
        f"QPlainTextEdit {{ background: {BG_ELEV}; border: 1px solid {BORDER};"
        f" border-radius: 6px; font-family: 'JetBrains Mono', Consolas, monospace;"
        f" font-size: 11.5px; padding: 6px 8px; selection-background-color: {ACCENT};"
        f" selection-color: #000; }}"
    )
    viewer.setMinimumHeight(480)
    highlighter = LogHighlighter(viewer.document())
    body.addWidget(viewer, 1)

    # ── State + helpers ──────────────────────────────────────────────
    state: dict[str, Any] = {"path": None, "pos": 0, "size": 0}

    def _log_path(name: str):
        if name.startswith("task_logs/"):
            return _sp().parent / "data" / "task_logs" / name[10:]
        return _sp().parent / "data" / "logs" / name

    def _human_bytes(n: int) -> str:
        size: float = float(n)
        for unit in ("B", "KB", "MB", "GB"):
            if size < 1024:
                return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
            size /= 1024
        return f"{size:.1f} TB"

    def _pretty_json(text: str) -> str:
        """Best-effort line-by-line JSON pretty print (for JSONL files)."""
        import json
        lines = text.splitlines()
        out = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            if line.startswith("{") and line.endswith("}"):
                try:
                    data = json.loads(line)
                    out.append(json.dumps(data, indent=2, ensure_ascii=False))
                except Exception:
                    out.append(line)
            else:
                out.append(line)
        return "\n".join(out)

    # File reads and the JSON pretty-print run on a worker; the text goes into
    # the viewer in ~24 KB slices (qt_bg.drive), because the level highlighter
    # styles every inserted line in Python and 512 KB at once froze the window.
    _gen = [0]

    def _read_initial(path):
        if not path.exists():
            return {"missing": True}
        size = path.stat().st_size
        start = max(0, size - MAX_TAIL_BYTES)
        with open(path, "rb") as f:
            f.seek(start)
            if start > 0:
                f.readline()  # drop partial line
            data = f.read()
            pos = f.tell()
        text = data.decode("utf-8", errors="replace")
        if path.suffix in (".json", ".jsonl"):
            text = _pretty_json(text)
        if start > 0:
            text = f"… (showing last {_human_bytes(len(data))} of {_human_bytes(size)}) …\n" + text
        return {"text": text, "size": size, "pos": pos}

    def _append_slices(text: str, gen: int, replace: bool):
        if replace:
            viewer.clear()
        # small slices: every inserted line runs the highlighter's regexes on the Qt thread, and one 24 KiB slice of
        # long lines (stack traces) held it for seconds on a busy machine
        step = 4 * 1024
        for i in range(0, len(text), step):
            if gen != _gen[0]:
                return                     # another file was picked meanwhile
            at_bottom = follow_cb.isChecked() or (
                viewer.verticalScrollBar().value() >= viewer.verticalScrollBar().maximum() - 2)
            cursor = viewer.textCursor()
            cursor.movePosition(QTextCursor.MoveOperation.End)
            cursor.insertText(text[i:i + step])
            if at_bottom:
                viewer.moveCursor(QTextCursor.MoveOperation.End)
            yield

    def _load_initial(path):
        _gen[0] += 1
        gen = _gen[0]
        viewer.clear()
        size_label.setText("loading…")

        def _done(res, err) -> None:
            if gen != _gen[0]:
                return
            if err is not None:
                viewer.setPlainText(f"[error reading {path}: {err}]")
                return
            if res.get("missing"):
                viewer.setPlainText(f"[file not found: {path}]")
                state["pos"] = 0
                state["size"] = 0
                size_label.setText("—")
                return
            state["pos"], state["size"] = res["pos"], res["size"]
            size_label.setText(_human_bytes(res["size"]))
            drive(_append_slices(res["text"], gen, replace=True), owner=viewer)
        run_in_bg(lambda: _read_initial(path), _done, key=f"logs.read.{id(viewer)}", owner=viewer)

    def _read_tail(path, pos):
        if not path.exists():
            return None
        size = path.stat().st_size
        if size < pos:
            return {"reload": True}        # rotation / truncation
        if size == pos:
            return None
        with open(path, "rb") as f:
            f.seek(pos)
            data = f.read(4 * MAX_TAIL_BYTES)
            new_pos = f.tell()
        text = data.decode("utf-8", errors="replace")
        if path.suffix in (".json", ".jsonl"):
            text = _pretty_json(text)
        return {"text": text, "size": size, "pos": new_pos}

    def _tail():
        path = state.get("path")
        key = f"logs.read.{id(viewer)}"
        if path is None or is_running(key):
            return
        gen = _gen[0]
        pos = state.get("pos", 0)

        def _done(res, err) -> None:
            if err is not None or res is None or gen != _gen[0]:
                return
            if res.get("reload"):
                _load_initial(path)
                return
            state["pos"], state["size"] = res["pos"], res["size"]
            size_label.setText(_human_bytes(res["size"]))
            text = res["text"]
            doc = viewer.document()   # its last character, without copying the whole text on every tail
            if text and doc.characterCount() > 1 and doc.characterAt(doc.characterCount() - 2) != "\u2029":
                text = "\n" + text
            drive(_append_slices(text, gen, replace=False), owner=viewer)
        run_in_bg(lambda: _read_tail(path, pos), _done, key=key, owner=viewer)

    def _on_pick(idx: int):
        name = picker.itemText(idx)
        state["path"] = _log_path(name)
        state["pos"] = 0
        _load_initial(state["path"])

    def _open_external():
        p = state.get("path")
        if not p:
            return
        try:
            if _s.platform == "win32":
                os.startfile(str(p))
            elif _s.platform == "darwin":
                subprocess.Popen(["open", str(p)])
            else:
                subprocess.Popen(["xdg-open", str(p)])
        except Exception:
            pass

    def _reveal():
        p = state.get("path")
        if not p:
            return
        folder = p.parent
        try:
            if _s.platform == "win32":
                subprocess.Popen(["explorer", "/select,", str(p)]) if p.exists() else os.startfile(str(folder))
            elif _s.platform == "darwin":
                subprocess.Popen(["open", "-R", str(p)]) if p.exists() else subprocess.Popen(["open", str(folder)])
            else:
                subprocess.Popen(["xdg-open", str(folder)])
        except Exception:
            pass

    picker.currentIndexChanged.connect(_on_pick)
    clear_btn.clicked.connect(viewer.clear)
    # the shell / explorer can take a while to answer: never on the Qt thread
    open_btn.clicked.connect(lambda: submit(_open_external))
    reveal_btn.clicked.connect(lambda: submit(_reveal))

    # Initial load
    _on_pick(0)

    # Tail timer — owned by the page widget so it stops when the page is destroyed
    tail_timer = QTimer(scroll)
    tail_timer.setInterval(1000)
    tail_timer.timeout.connect(_tail)
    tail_timer.start()

    layout.addWidget(card)
    return scroll


# ══════════════════════════════════════════════════════════════════════
# Models (llamacpp.models.*) — add/remove + full field editor
# ══════════════════════════════════════════════════════════════════════

# NOTE: Server-wide flags (threads, mlock, no_mmap, etc.) live ONLY at top-level `llamacpp.*`
# (parallel / kv_unified / kv_unified_per_slot are per model, see config._migrate_slot_keys). They are intentionally
# absent here — adding them to a per-model block would have no effect because
# argv.build_argv() reads them from the top-level config, not from this dict.
_MODEL_DEFAULTS: dict[str, Any] = {
    "path": "",
    "mmproj": "",
    "ctx_size": 4096,
    "parallel": 1,
    "kv_unified": True,
    # 99 = "all layers on GPU"; llama-server caps to the model's actual layer
    # count. Matches settings.example.json's recommended baseline. Users with
    # tight VRAM can lower this or flip fit on (which suppresses --n-gpu-layers
    # entirely so the auto-fitter can pick).
    "n_gpu_layers": 99,
    "flash_attn": "auto",
    "cache_type_k": "f16",
    "cache_type_v": "f16",
    "n_cpu_moe": 0,
    "jinja": True,
    "fit": False,
    "fit_ctx": 0,
    "fit_target": 0,
    "inference_defaults": {
        "temperature": 0.7,
        "top_p": 0.95,
        "top_k": 40,
        "min_p": 0.0,
        "presence_penalty": 0.0,
        "repeat_penalty": 1.0,
        "frequency_penalty": 0.0,
        "max_tokens": -1,
        "stop": [],
        "reasoning": {
            "enabled": False,
            "start": "<think>",
            "end": "</think>",
            "emit_thinking_blocks": False,
        },
    },
}

_CACHE_TYPES = [
    ("f32", "f32"), ("f16", "f16"), ("bf16", "bf16"),
    ("q8_0", "q8_0"), ("q5_1", "q5_1"), ("q5_0", "q5_0"),
    ("q4_1", "q4_1"), ("q4_0", "q4_0"), ("iq4_nl", "iq4_nl"),
]


def _line_row(path: str, label: str, placeholder: str = "",
              help_text: str = "", cli: str = "") -> QWidget:
    """Free-text string row."""
    le = QLineEdit()
    le.setPlaceholderText(placeholder)
    le.setText(str(get_path(read_settings(), path, "") or ""))
    le.editingFinished.connect(lambda: patch_settings(path, le.text()))
    # Cap so the input doesn't stretch across a wide settings window,
    # but stay generous enough that values like model names or URL
    # endpoints aren't visibly pinched. 720 matches the natural reading
    # width of a wide value (model paths, full URLs) without making
    # short values like "127.0.0.1" sit in a sparse row.
    le.setMaximumWidth(720)
    _follow_setting(path, le, lambda v: le.setText(str(v or "")) if le.text() != str(v or "") else None)
    return _row(row_label(label, help_text, path, cli), _wrap_align(le, Qt.AlignmentFlag.AlignLeft))


def _readonly_row(path: str, label: str, where: str, default: str = "") -> QWidget:
    """Read-only mirror of a setting edited elsewhere: current value + where to
    change it. One editable control per key — every other page uses this."""
    val = QLabel()
    val.setStyleSheet(f"color: {FG_MUTE};")
    val.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)

    def _sync(changed: str = path) -> None:
        if changed != path:
            return
        try:
            val.setText(str(get_path(read_settings(), path, default) or default or "—"))
        except RuntimeError:             # label destroyed with its page / row
            try:
                settings_bus().settingChanged.disconnect(_sync)
            except (RuntimeError, TypeError):
                pass
    _sync()
    settings_bus().settingChanged.connect(_sync)
    return _row(row_label(label, f"Change it under {where}.", path),
                _wrap_align(val, Qt.AlignmentFlag.AlignLeft))


def _code_row(path: str, label: str, placeholder: str = "",
              help_text: str = "", *, height: int = 160,
              highlighter: type | None = None) -> QWidget:
    """Multi-line free-text editor with monospace font + optional highlighter."""
    from PySide6.QtWidgets import QPlainTextEdit
    from PySide6.QtGui import QFontDatabase
    te = QPlainTextEdit()
    te.setFixedHeight(height)
    mono = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
    mono.setPointSize(10)
    te.setFont(mono)
    te.setPlaceholderText(placeholder)
    te.setPlainText(str(get_path(read_settings(), path, "") or ""))
    if highlighter is not None:
        highlighter(te.document())

    def _commit():
        patch_settings(path, te.toPlainText())
    _debounced_commit(te, _commit, delay_ms=600)
    return _row(row_label(label, help_text, path), te)


def _make_rule_highlighter(rules: list[tuple[str, str, bool]]) -> type:
    """Build a QSyntaxHighlighter subclass from (regex, color, bold) tuples.

    Later rules win on overlap (last setFormat call overrides)."""
    from PySide6.QtGui import QSyntaxHighlighter, QTextCharFormat, QColor, QFont
    from PySide6.QtCore import QRegularExpression as QRE

    compiled = []
    for pattern, color, bold in rules:
        f = QTextCharFormat()
        f.setForeground(QColor(color))
        if bold:
            f.setFontWeight(QFont.Weight.Bold)
        compiled.append((QRE(pattern), f))

    class _RuleBased(QSyntaxHighlighter):
        def highlightBlock(self, text):
            for pattern, fmt in compiled:
                it = pattern.globalMatch(text)
                while it.hasNext():
                    m = it.next()
                    self.setFormat(m.capturedStart(), m.capturedLength(), fmt)

    return _RuleBased


# GBNF: comments → strings/char-classes → operators → rule heads
_GbnfHighlighter = _make_rule_highlighter([
    (r'"(?:[^"\\]|\\.)*"',                "#a8cc7c", False),  # terminal strings
    (r"\[(?:[^\]\\]|\\.)*\]",            "#c495d4", False),  # char classes
    (r"[*+?|()]",                         "#efb080", True),   # quantifiers / alt
    (r"::=",                              "#efb080", True),   # rule operator
    (r"^\s*[A-Za-z_][A-Za-z0-9_-]*(?=\s*::=)",
                                          "#83d6c5", True),   # rule head
    (r"#[^\n]*",                          "#6d6d6d", False),  # comments
])

# Jinja: comments → strings → keywords → tag delimiters (last so they win)
_JinjaHighlighter = _make_rule_highlighter([
    (r"'(?:[^'\\]|\\.)*'",                "#a8cc7c", False),
    (r'"(?:[^"\\]|\\.)*"',                "#a8cc7c", False),
    (r"\b(?:if|elif|else|endif|for|endfor|in|not|and|or|is|set|"
     r"endset|block|endblock|extends|include|macro|endmacro|with|"
     r"endwith|true|false|none|loop|self)\b",
                                          "#efb080", True),
    (r"\{#.*?#\}",                        "#6d6d6d", False),
    (r"\{%-?|-?%\}|\{\{-?|-?\}\}",       "#83d6c5", True),
])


_ENV_SUGGEST: dict[str, str] = {
    "GGML_CUDA_REGISTER_HOST": "1: pin (page-lock) memory-mapped weights; speeds expert uploads to the GPU",
    "GGML_OP_OFFLOAD_MIN_BATCH": "64: smallest batch streamed to the GPU instead of the CPU (default 32)",
    "LLAMA_ATTN_ROT_DISABLE": "1: disable automatic rotation of a quantized KV cache",
    "GGML_CUDA_DISABLE_GRAPHS": "1: no CUDA graphs (debugging, or when graphs misbehave)",
    "GGML_CUDA_GRAPH_OPT": "1: multi-stream CUDA graph optimization (off by default)",
    "GGML_CUDA_GRAPH_VARIANTS": "8: max cached CUDA graph shape variants before eviction",
    "GGML_CUDA_GRAPH_WHOLE_MAX_TOKENS": "32: max tokens captured as one unchunked whole CUDA graph (default 32)",
    "GGML_CUDA_KV_HOST_COPY_WARP": "1: warp-cooperative host KV gather copy kernel (1=on default, 0=legacy)",
    "GGML_CUDA_LI_SMALL_TILE": "1: small-tile QSA lightning-indexer kernel (1=on default, 0=off)",
    "LLAMA_MOE_LEND_ASYNC_MB": "512: async expert pre-upload MiB/step during small batches (patch 0002, default 512)",
    "LLAMA_PP_BURST_ACTIVE_CAP": "2048: prompt-processing burst token cap while decode slots are active (default 2048)",
    "LLAMA_PROMPT_DEFER_SHARE": "0.45: fraction (0.0-0.85) of prompt deferral share window (default 0.45)",
    "LLAMA_PROMPT_SMALL_PP_MAX": "512: max tokens treated as a small prompt bypassing deferral (>=256, default 512)",
    "LLAMA_SERVER_TURBOSPEC": "1: enable server-side TurboSpec speculative batch scheduling (1=on default, 0=off)",
    "CUDA_MODULE_LOADING": "EAGER: load all kernels at start (no mid-prompt VRAM allocation failures)",
}
_ENV_HELP = "One variable per row. Type a name for suggestions; hover the list for what the common ones do."


def _num_gt0(v) -> bool:
    """True when a settings value is a number above zero (False for unset / junk)."""
    try:
        return float(v or 0) > 0
    except (TypeError, ValueError):
        return False


def _with_patch_binding(fn):
    """Wrap a row builder: a row whose setting belongs to a patch (llamacpp.patcher.setting_patch_map: the patch that adds its
    flag or environment variable) shows only while that patch is switched on in the Patched Build card."""
    def wrapped(path: str, *args, **kwargs):
        row = fn(path, *args, **kwargs)
        try:
            if path.startswith("llamacpp."):
                from llamacpp import patcher
                name = patcher.setting_patch_map().get(path.rsplit(".", 1)[-1])
                if name:
                    _bind_patch_toggle_visibility(row, name)
        except Exception:
            pass
        return row
    wrapped.__name__ = fn.__name__
    wrapped.__doc__ = fn.__doc__
    return wrapped


_toggle_row = _with_patch_binding(_toggle_row)
_number_row = _with_patch_binding(_number_row)
_enum_row = _with_patch_binding(_enum_row)
_line_row = _with_patch_binding(_line_row)


def _enum_row_strs(path: str, label: str, options: list[tuple[str, str]],
                   help_text: str = "") -> QWidget:
    return _enum_row(path, label, [(d, v) for d, v in options], help_text)


def _models(window) -> QWidget:
    from PySide6.QtWidgets import QStackedWidget, QInputDialog, QMessageBox

    scroll, content, layout = _page()
    card, body = _card("Models", "llamacpp.models.* — registered model registry")

    # ── Picker row ───────────────────────────────────────────────────
    top = QHBoxLayout(); top.setSpacing(8)
    picker = QComboBox(); picker.setMinimumWidth(240)
    add_btn = QPushButton("+ Add")
    add_btn.setProperty("class", "primary")
    rename_btn = QPushButton("Rename")
    remove_btn = QPushButton("Remove")
    remove_btn.setProperty("class", "danger")
    set_default_btn = QPushButton("Set As Default")
    set_default_btn.setProperty("class", "ghost")
    default_lbl = QLabel(""); default_lbl.setStyleSheet(f"color: {FG_MUTE}; font-size: 11px;")
    top.addWidget(picker); top.addWidget(default_lbl); top.addStretch(1)
    top.addWidget(set_default_btn); top.addWidget(rename_btn); top.addWidget(add_btn); top.addWidget(remove_btn)
    body.addLayout(top)
    body.addWidget(_tag_legend(with_filter=True))

    # ── Form container ──────────────────────────────────────────────
    # Sits at PAGE level, not inside the Models card, so the per-section cards
    # built by _build_form are top-level siblings exactly like the llama.cpp
    # page's Server / Spawn / Caching cards — rather than cards nested inside
    # another card. Margins zero and spacing 18 to match _page()'s own layout.
    layout.addWidget(card)
    form_host = QWidget()
    form_layout = QVBoxLayout(form_host)
    form_layout.setContentsMargins(0, 0, 0, 0)
    form_layout.setSpacing(18)
    layout.addWidget(form_host)
    layout.addStretch(1)

    def _clear_form():
        # Flush pending debounced edits so typing isn't lost on picker change
        _flush_pending(form_host)
        old = []
        while form_layout.count():
            item = form_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                old.append(w)
        # Destroying ~150 rows at once (deleteLater runs them all in one pass)
        # held the Qt thread for 150+ ms: one card per event-loop slice instead.
        if old:
            def _destroy():
                import shiboken6
                for w in old:
                    try:
                        if shiboken6.isValid(w):
                            shiboken6.delete(w)
                    except RuntimeError:
                        pass
                    yield
            drive(_destroy(), budget_ms=20, first_now=False)

    def _build_form(key: str):
        _clear_form()
        # Escape dots in the model name so get_path/patch_settings doesn't split it
        ek = key.replace(".", r"\.")
        p = f"llamacpp.models.{ek}"

        # Each _section_header used to be a bare label in one long flat form.
        # They are cards now, matching the llama.cpp page: _sec() opens one and
        # returns its body layout, which _sl then points at, so every row after
        # it lands inside that card without touching the ~90 addWidget calls.
        _adv_box, _adv_l = _expander(
            "Advanced", "RoPE / YaRN · LoRA · Control Vectors · Grammar · Placement · Environment · Extra CLI Args")
        yield

        def _sec(title: str, sub: str = "", patched: bool = False, patch: str = "", adv: bool = False):
            _c, _b = _card(title, sub, patched, patch)
            (_adv_l if adv else form_layout).addWidget(_c)
            return _b

        # MoE or dense follows the GGUF path live: a new path re-reads the
        # header (this model's cache entries are dropped first).
        _moe_memo: dict = {}

        def _moe_for(pth) -> bool:
            pth = str(pth or "")
            if _moe_memo.get("path") != pth:
                for _ck in [k for k in _MOE_CACHE if k.startswith(f"{key}:")]:
                    _MOE_CACHE.pop(_ck, None)
                _moe_memo["path"] = pth
            # cached once the header was read; until then the settings' guess
            return _is_moe_model(pth, key)

        # One Reasoning card, filled from several places below; added to the
        # page where the old Reasoning Parser card was.
        _rc, _rb = _card("Reasoning",
                         "server flags (--reasoning*) · the template's thinking switch · effort strings · "
                         "chat-template kwargs · the proxy's <think> parser")
        yield
        _rs_srv_w, _rs_srv = _group("Server — llama-server flags")
        yield
        _rs_think_w, _rs_think = _group("Thinking switch — chat template (proxy, per request)")
        yield
        _rs_eff_w, _rs_eff = _group("Reasoning effort → template string (proxy, per request)")
        yield
        _rs_kw_w, _rs_kw = _group("Chat template kwargs")
        yield
        for _w in (_rs_srv_w, _rs_think_w, _rs_eff_w, _rs_kw_w):
            _rb.addWidget(_w)
        yield
        _budget_note = QLabel("Per-request token budgets (thinking_budget_tokens) are global: "
                              "llama.cpp page → Reasoning Effort Map.")
        _budget_note.setStyleSheet(f"color: {FG_MUTE}; font-size: 10.5px;")
        _budget_note.setWordWrap(True)
        _rs_eff.addWidget(_budget_note)
        yield
        _parse_box, _rs_parse = _expander("Advanced: <think> parser",
                                          "how the proxy finds and surfaces thinking")
        yield
        _rs_parse.setSpacing(12)
        _rb.addWidget(_parse_box)
        yield

        def _sec_card(title: str, sub: str = "", patched: bool = False, patch: str = "") -> tuple[QFrame, QVBoxLayout]:
            _c, _b = _card(title, sub, patched, patch)
            form_layout.addWidget(_c)
            return _c, _b

        _sl = form_layout   # anything before the first card (there is none today)
        _sl = _sec("Paths",
                    "llamacpp.models.<m>.path — GGUF file on disk")
        yield
        _sl.addWidget(_line_row(f"{p}.path",   "GGUF Path",
                                         "D:/models/foo.gguf",
                                         "Absolute path to the model .gguf file."))
        yield
        form_layout.addWidget(_gguf_inspector_card(p))
        yield
        form_layout.addWidget(_model_load_card(window, p, key))
        yield
        _sl = _sec("Vision",
                    "llamacpp.models.<m>.mmproj — multimodal projector; leave empty for text-only models")
        yield
        _sl.addWidget(_line_row(f"{p}.mmproj", "mmproj Path",
                                         "D:/models/mmproj.gguf",
                                         "Optional — only needed for vision-capable GGUFs (Qwen-VL etc)."))
        yield
        _has_mmproj = lambda v: bool(str(v or "").strip())
        _sl.addWidget(_dependent(
            _toggle_row(f"{p}.mmproj_offload",  "mmproj on GPU",
                         "--mmproj-offload / --no-mmproj-offload: keep the vision projector in VRAM (default enabled). "
                         "Disable to save ~1 GiB VRAM at the cost of slower per-image prefill.", default=True),
            [f"{p}.mmproj"], _has_mmproj))
        yield
        _sl.addWidget(_dependent(
            _number_row(f"{p}.image_min_tokens", "Image Min Tokens",  0, 16384, 64, 0, "tok",
                         "--image-min-tokens: minimum tokens each image consumes (dynamic-resolution vision models). 0 = read from model."),
            [f"{p}.mmproj"], _has_mmproj))
        yield
        _sl.addWidget(_dependent(
            _number_row(f"{p}.image_max_tokens", "Image Max Tokens",  0, 16384, 64, 0, "tok",
                         "--image-max-tokens: maximum tokens per image. 0 = read from model. Lower = less prefill compute."),
            [f"{p}.mmproj"], _has_mmproj))
        yield
        _sl.addWidget(_toggle_row(f"{p}.mmproj_auto", "Auto-detect mmproj",
                                           "--mmproj-auto / --no-mmproj-auto: use a projector file found next to the model "
                                           "(mostly for -hf downloads). Turn off to run a vision GGUF as text-only. "
                                           "Server default: enabled.", default=True))
        yield
        _sl.addWidget(_dependent(
            _number_row(f"{p}.mtmd_batch_max_tokens", "Image Batch Max Tokens", 0, 65536, 128, 0, "tok",
                         "--mtmd-batch-max-tokens: most image tokens encoded in one batch. Raise for fewer, larger "
                         "encode passes (more VRAM); 0 = server default (1024).", default=0),
            [f"{p}.mmproj"], _has_mmproj))
        yield
        _sl.addWidget(_dependent(
            _line_row(f"{p}.mmproj_device", "mmproj Device",
                      "none",
                      "--mmproj-device: which device runs the multimodal projector. 'none' keeps it off the GPU entirely."),
            [f"{p}.mmproj"], _has_mmproj))
        yield

        _sl = _sec("Capacity",
                    "llamacpp.models.<m>.* — context window, batching, and layer placement")
        yield
        _sl.addWidget(_number_row(f"{p}.ctx_size",     "Context Size",       512, 1048576, 256, 0, "tok"))
        yield
        _sl.addWidget(_number_row(f"{p}.batch_size",   "Batch Size",         0,   8192,    32,  0, "tok",
                                  "--batch-size: logical batch size for this model. 0 = use server default."))
        yield
        _sl.addWidget(_number_row(f"{p}.ubatch_size",  "Micro-Batch Size",   0,   8192,    32,  0, "tok",
                                  "--ubatch-size: physical sub-batch for this model. 0 = use server default."))
        yield
        _sl.addWidget(_number_row(f"{p}.parallel",     "Parallel Slots",     1,   32,      1,   0, "",
                                  "--parallel: concurrent request slots for this model. Each slot adds its own recurrent state "
                                  "(and, without Unified KV, its own KV cache), so check the VRAM plan before raising it.", default=1))
        yield
        _sl.addWidget(_number_row(f"{p}.conversation_ctx", "Conversation Window", 0, 4194304, 1024, 0, "tok",
                                  "Tokens one conversation may hold on this server. Local-mode Claude Code, Codex and Antigravity "
                                  "started by Telecode are told this so they compact before the server runs out (Claude Code would "
                                  "otherwise assume its own window for the model name, up to 1M). 0 = context size / parallel slots. "
                                  "Not a llama-server flag.", default=0))
        yield
        # Unified KV only matters with multiple slots.
        _sl.addWidget(_dependent(
            _toggle_row(f"{p}.kv_unified",   "Unified KV",
                        "--kv-unified / --no-kv-unified: single KV buffer shared across all slots.", default=True),
            [f"{p}.parallel"], lambda n: int(n or 1) != 1))
        yield
        # Only meaningful once the KV buffer is actually shared.
        _sl.addWidget(_dependent(
            _number_row(f"{p}.kv_unified_per_slot", "Unified KV per Slot", 0, 1048576, 1024, 0, "tok",
                        "--kv-unified-per-slot: cap the context each parallel slot may take out of the "
                        "shared KV buffer. 0 = unset, behaviour unchanged. Stops one long conversation "
                        "starving the others.", default=0),
            [f"{p}.kv_unified", f"{p}.parallel"], lambda u, n: (u is None or bool(u)) and int(n or 1) != 1))
        yield
        # rows for models that pick their attended cells with an indexer (Qwen4 QSA, DeepSeek V4 / GLM5 DSA): shown only for them,
        # read from the GGUF header like MoE / dense
        _idx_for = lambda pth: _has_attn_index(str(pth or ""), key)
        _sl.addWidget(_shown_when(_toggle_row(f"{p}.kv_host", "KV Cache in RAM",
                                  "--kv-host (patched build): the attention K/V cache lives in pinned RAM that the GPU reads directly, so "
                                  "it takes no VRAM at any context size (about 5.8 KB of RAM per token on Qwen4-35B). For models that "
                                  "attend to selected cells only (Qwen4).", default=False), [f"{p}.path"], _idx_for))
        yield
        _sl.addWidget(_shown_when(_toggle_row(f"{p}.kv_index_unshared", "Index Memory by Cache Size",
                                  "--kv-index-unshared (patched build, Qwen4): the attention index reserves graph memory for the "
                                  "shared cache once, where the default reserves it once per slot (about 1.9 GB of VRAM per slot "
                                  "at 600k). Requests that ask for several completions of one prompt (n > 1) may then need "
                                  "more memory when they run.", default=False), [f"{p}.path"], _idx_for))
        yield
        _sl.addWidget(_shown_when(_number_row(f"{p}.kv_rows_per_token", "Cell Lists per Token up to", 0, 4096, 1, 0, "tok",
                                  "--kv-rows-per-token (patched build, Qwen4): batches up to this many tokens give every token its "
                                  "own list of attended cells. The default shares one list per 8 tokens above 8 tokens per slot, "
                                  "a graph about 1 GB larger that the generated-batch reserve then holds in VRAM. 0 = default.",
                                  default=0), [f"{p}.path"], _idx_for))
        yield
        _sl.addWidget(_shown_when(_patch_dep(
            _enum_row_strs(f"{p}.kv_index_vram", "Attention Index in VRAM",
                           [("Off (RAM with the cache)", ""), ("Pooled keys only (~0.9 GB at 1M)", "pooled"),
                            ("Whole index (~1.7 GB at 1M)", "full")],
                           "LLAMA_KV_INDEX_VRAM (patch 0003, Qwen4, with KV Cache in RAM): every generated token reads all "
                           "pooled index keys; from RAM that took about 2.75 ms per layer at 5 x 150k, from VRAM 0.66 ms. "
                           "Pooled keys only keeps the part read each step on the GPU. The VRAM comes out of what the expert "
                           "slots can use: check the VRAM plan."),
            "0003-", [f"{p}.kv_host"], lambda on: bool(on)), [f"{p}.path"], _idx_for))
        yield
        _sl.addWidget(_patch_dep(
            _toggle_row(f"{p}.tok_embd_lazy", "Token Table Read on Demand",
                        "LLAMA_TOK_EMBD_LAZY (patch 0007): the token embedding table stays in the model file and only the rows "
                        "of tokens that occur are read (as the per-layer table already is), instead of all of it in RAM. "
                        "Qwen4-35B: 970 MiB less RAM, same output; one 4 KB read per token not seen before. Only for "
                        "models with their own output head.", default=False),
            "0007-"))
        yield
        _sl.addWidget(_shown_when(_patch_dep(
            _toggle_row(f"{p}.kv_index_trim", "Index Rows without Pooled Keys",
                        "LLAMA_KV_INDEX_TRIM (patch 0003, Qwen4, with KV Cache in RAM and Attention Index in VRAM = pooled): the "
                        "index cache in RAM stores each token's raw key only. Its pooled key half is never read there once the "
                        "pooled keys live in VRAM, so this frees that half: about 690 MiB of RAM at 1M cells. Same output.",
                        default=False),
            "0003-", [f"{p}.kv_host", f"{p}.kv_index_vram"], lambda on, v: bool(on) and str(v or "") == "pooled"),
            [f"{p}.path"], _idx_for))
        yield
        _sl.addWidget(_shown_when(_patch_dep(
            _toggle_row(f"{p}.indexer_inplace", "Index Scored in Place",
                        "LLAMA_INDEXER_INPLACE (patch 0003, Qwen4): the attention index scores each pooled key where it lies "
                        "instead of first copying all of them into one f32 tensor per layer and step. Same result, less "
                        "memory traffic; off = the copy, as before.", default=False),
            "0003-"), [f"{p}.path"], _idx_for))
        yield
        _sl.addWidget(_shown_when(_patch_dep(
            _number_row(f"{p}.indexer_chunk", "Index Prompt Chunk", 0, 4096, 32, 0, "tok",
                        "LLAMA_INDEXER_CHUNK (patch 0003, Qwen4): prompt batches score and pick their attended cells in chunks "
                        "of this many tokens, so the score of a whole 2048-token batch (about 2 GB at 250k pools) is never held "
                        "at once. Exact. 0 = off (one score for the batch), default 256.", default=256),
            "0003-"), [f"{p}.path"], _idx_for))
        yield
        _sl.addWidget(_dependent(
            _number_row(f"{p}.prompt_defer_steps", "Generation Steps between Prompt Chunks", 0, 64, 1, 0, "",
                        "--prompt-defer-steps (patched build): while some slots generate, another slot's prompt joins the batch "
                        "only every N+1 steps. A step with a prompt chunk takes seconds at long context, and every generating "
                        "slot waits for it (1-2 tok/s while a 190k prompt was read). Higher = smoother replies, slower prompt "
                        "reading. 0 = every step (upstream).", default=0),
            [f"{p}.parallel"], lambda n: int(n or 1) != 1))
        yield
        _sl.addWidget(_dependent(
            _number_row(f"{p}.prompt_defer_batch", "Max Prompt Tokens per Mixed Step", 0, 8192, 128, 0, "tok",
                        "--prompt-defer-batch (patch 0005): while some slots generate, cap prompt tokens added to a mixed step "
                        "at N (full batch size still applies when no slot generates). Keeps mixed steps fast and within "
                        "moe_hybrid_prompt_max. 0 = no cap.", default=0),
            [f"{p}.parallel"], lambda n: int(n or 1) != 1))
        yield
        _sl.addWidget(_number_row(f"{p}.cuda_pool_trim_mib", "Trim CUDA Pool above", 0, 4096, 16, 0, "MiB",
                                  "GGML_CUDA_POOL_TRIM_MIB (patched build): when a temporary buffer of this size or more no longer "
                                  "fits, free the cached ones first instead of keeping every outgrown size. Attention buffers grow "
                                  "with long answers at deep context (1.2 GB kept at 3 x 190k). 0 = keep all, as upstream.",
                                  default=0))
        yield
        _sl.addWidget(_patch_dep(
            _number_row(f"{p}.ws_limit_mib", "Windows: Server RAM Working-Set Ceiling", 0, 65536, 512, 0, "MiB",
                        "LLAMA_WS_LIMIT_MIB (patch 0005, default 24576): soft Windows Working Set ceiling in MiB (24 GiB "
                        "default; 0 = unlimited). Tightens LMCache RAM headroom and trims excess cold file-mapped pages "
                        "(per_layer_token_embd) to Windows Standby when the server passes this limit.", default=24576),
            "0005-"))
        yield
        _sl.addWidget(_patch_dep(
            _toggle_row(f"{p}.ws_trim", "Windows: Working-Set Standby Trim",
                        "LLAMA_WS_TRIM (patch 0005): periodically trims cold server working-set pages above threshold "
                        "(on by default; uncheck only to compare).", default=True),
            "0005-"))
        yield
        _sl.addWidget(_patch_dep(
            _toggle_row(f"{p}.fattn_vec_pack", "Pack Heads in Decode Attention",
                        "GGML_CUDA_FATTN_VEC_PACK (patch 0004): single-token flash attention runs the query heads that share a "
                        "K/V head in one block, so a quantized cache row is dequantized once instead of once per head. On by "
                        "default; off only to compare.", default=True),
            "0004-"))
        yield
        _sl.addWidget(_patch_dep(
            _number_row(f"{p}.fa_chunk_rows", "Attention Conversion Chunk Cap", 0, 1048576, 1024, 0, "rows",
                        "GGML_CUDA_FA_CHUNK_ROWS (patch 0003): caps the cells converted per chunk when flash attention converts "
                        "a quantized cache (smaller scratch buffer, more chunks). 0 = the build's own size.", default=0),
            "0003-"))
        yield
        _sl.addWidget(_patch_dep(
            _number_row(f"{p}.fa_qload", "Attention Reads Quantized Cache in Place", 0, 2, 1, 0, "",
                        "GGML_CUDA_FA_QLOAD (patch 0003): prompt flash attention reads a q4_0 / q8_0 cache (head size 256) "
                        "where it lies instead of converting it to f16 first, so the f16 scratch (about 1.95 GB of the "
                        "prompt compute buffer) is not reserved. Same output. 0 = convert (as before), 1 = in place, "
                        "2 = both, checked bit for bit (slow, for testing).", default=0),
            "0003-"))
        yield
        _sl.addWidget(_shown_when(_patch_dep(
            _number_row(f"{p}.kv_host_distinct", "RAM Cache: Copy Only Used Rows", 0, 1, 1, 0, "",
                        "GGML_CUDA_KV_HOST_DISTINCT (patch 0003, with KV Cache in RAM): a prompt batch copies only the cache rows "
                        "its own sequence reads into GPU memory, instead of the whole shared cache or none of it. 1 = where the "
                        "whole cache is too large to copy (past 320 MiB; before, those prompts read host memory a few bytes at "
                        "a time and the later slots of 5 x 150k prefilled ~2x slower), 0 = off.", default=1),
            "0003-", [f"{p}.kv_host"], lambda on: bool(on)), [f"{p}.path"], _idx_for))
        yield
        _sl.addWidget(_shown_when(_patch_dep(
            _toggle_row(f"{p}.cpu_vec_dot_x4", "Four-Row CPU Expert Kernels",
                        "GGML_CPU_VEC_DOT_X4 (patch 0007): CPU expert matmuls of Q4_0 / Q4_1 / Q5_0 weights compute four rows "
                        "per pass (bit-identical results). On by default; off only to compare.", default=True),
            "0007-"), [f"{p}.path"], lambda pth: _is_moe_model(str(pth or ""), key)))
        yield
        _sl.addWidget(_shown_when(_patch_dep(
            _toggle_row(f"{p}.kv_host_dedup", "RAM Cache: Copy Each Row Once",
                        "GGML_CUDA_KV_HOST_DEDUP (patch 0003, with KV Cache in RAM): a generated or verified batch copies each "
                        "distinct cache row from RAM once (the tokens of a step pick about half the same rows). Exact. On by "
                        "default; off only to compare.", default=True),
            "0003-", [f"{p}.kv_host"], lambda on: bool(on)), [f"{p}.path"], _idx_for))
        yield
        _sl.addWidget(_patch_dep(
            _enum_row_strs(f"{p}.kv_prune", "KV Cache Prune Policy (Tier 3)",
                           [("Off (lossless exact)", ""), ("R-KV / ThinKV (CoT redundancy)", "r-kv"),
                            ("KVzip (query-agnostic reconstruct)", "kvzip"), ("DuoAttention / Razor (retrieval heads)", "duo"),
                            ("CAKE / PyramidKV (layer-adaptive)", "cake"), ("H2O / SnapKV (heavy hitters)", "h2o"),
                            ("KVMerger (Gaussian merge)", "kvmerger"), ("ShadowKV / Quest (cold disk spill)", "shadowkv")],
                           "LLAMA_KV_PRUNE (patch 0003): Tier 3 KV cache pruning, merging, or cold disk spill with physical "
                           "vAttention slab compaction + unmap (off by default)."),
            "0003-"))
        yield
        _sl.addWidget(_patch_dep(
            _dependent(
                _number_row(f"{p}.kv_prune_budget", "KV Prune Token Budget", 0, 1000000, 4096, 0, "tok",
                            "LLAMA_KV_PRUNE_BUDGET (patch 0003): retained KV token budget per sequence when KV Prune is enabled.",
                            default=32768),
                [f"{p}.kv_prune"], lambda pol: bool(str(pol or "").strip())),
            "0003-"))
        yield
        _sl.addWidget(_patch_dep(
            _dependent(
                _number_row(f"{p}.kv_prune_sink", "KV Prune Sink Tokens", 0, 8192, 64, 0, "tok",
                            "LLAMA_KV_PRUNE_SINK (patch 0003): initial attention-sink tokens pinned during Tier 3 KV pruning.",
                            default=128),
                [f"{p}.kv_prune"], lambda pol: bool(str(pol or "").strip())),
            "0003-"))
        yield
        _sl.addWidget(_patch_dep(
            _dependent(
                _number_row(f"{p}.kv_prune_window", "KV Prune Recent Window", 0, 32768, 256, 0, "tok",
                            "LLAMA_KV_PRUNE_WINDOW (patch 0003): trailing recent tokens preserved intact during Tier 3 KV pruning.",
                            default=512),
                [f"{p}.kv_prune"], lambda pol: bool(str(pol or "").strip())),
            "0003-"))
        yield
        _sl.addWidget(_patch_dep(
            _dependent(
                _line_row(f"{p}.shadowkv_dir", "ShadowKV Cold Spill Folder", "./data/shadowkv",
                          "LLAMA_SHADOWKV_DIR (patch 0003): folder for cold SVD/landmark KV spill when KV Prune Policy is ShadowKV."),
                [f"{p}.kv_prune"], lambda pol: str(pol or "").strip().lower() == "shadowkv"),
            "0003-"))
        yield
        _sl.addWidget(_patch_dep(
            _enum_row_strs(f"{p}.kv_host_lowbit", "Host KV Low-Bit Subspace (Tier 2)",
                           [("Off (preserve type_k/v)", ""), ("KIVI / KVLinC (FWHT + 2-bit)", "kivi_q2"),
                            ("GEAR / KVQuant (3-bit + outliers)", "gear_q3"), ("ThinK (Key channel mask)", "think")],
                           "LLAMA_KV_HOST_LOWBIT (patch 0003): Tier 2 in-place cold host KV subspace compression or ThinK "
                           "channel pruning on unshared non-window cells (off by default)."),
            "0003-"))
        yield
        _sl.addWidget(_patch_dep(
            _dependent(
                _line_row(f"{p}.kv_think_keep", "ThinK Key Channel Keep Ratio", "0.85",
                          "LLAMA_KV_THINK_KEEP (patch 0003): retained Key-channel fraction (e.g. 0.85) when Host KV Subspace is ThinK."),
                [f"{p}.kv_host_lowbit"], lambda lb: str(lb or "").strip().lower() == "think"),
            "0003-"))
        yield
        _sl.addWidget(_patch_dep(
            _enum_row_strs(f"{p}.rs_ckpt_quant", "Recurrent Checkpoint Quant (HybridQuant)",
                           [("BF16 (exact exponent, default)", "bf16"), ("Q8_0 (raw 8-bit)", "q8_0"),
                            ("HybridQuant Q8 (FWHT + Q8_0)", "hybrid_q8"), ("HybridQuant Q4 (FWHT + Q4_0)", "hybrid_q4")],
                           "LLAMA_RS_CKPT_QUANT (patch 0005): recurrent DeltaNet checkpoint precision with orthonormal 32-pt "
                           "Walsh-Hadamard pre-rotation (hybrid_q8 saves ~47% checkpoint RAM with lower MSE than raw q8_0)."),
            "0005-"))
        yield
        _sl.addWidget(_patch_dep(
            _toggle_row(f"{p}.lmcache_dedup", "LMCache Cross-Slot Chunk Dedup",
                        "LLAMA_LMCACHE_DEDUP (patch 0005): deduplicates shared KV prefix chunks across parallel slots (on by default).",
                        default=True),
            "0005-"))
        yield
        _sl.addWidget(_patch_dep(
            _toggle_row(f"{p}.ckpt_compress", "RAM Checkpoint LZ Compression",
                        "LLAMA_CKPT_COMPRESS (patch 0005): lossless fast LZ compression on history checkpoints in host RAM (on by default).",
                        default=True),
            "0005-"))
        yield
        _sl.addWidget(_patch_dep(
            _toggle_row(f"{p}.moe_cold_trim", "HOBBIT: Unlock Cold MoE Host Pages",
                        "LLAMA_MOE_COLD_TRIM (patch 0002): releases Windows working-set lock on cold off-slot MoE expert "
                        "tensors so OS standby management trims unused weights cleanly under RAM pressure.", default=False),
            "0002-"))
        yield
        _sl.addWidget(_shown_when(_patch_dep(
            _toggle_row(f"{p}.mmid_chunk", "IQ1_M Experts in GPU Chunks",
                        "GGML_CUDA_MMID_CHUNK (patch 0004): IQ1_M expert matmuls above the small-batch size run as chunks of the "
                        "small-batch kernel, with no stream sync, so the step stays in a CUDA graph. Exact. On by default; "
                        "off only to compare.", default=True),
            "0004-"), [f"{p}.path"], lambda pth: _is_moe_model(str(pth or ""), key)))
        yield
        _sl.addWidget(_shown_when(_patch_dep(
            _toggle_row(f"{p}.cpu_vec_dot_xn", "Multi-Token CPU Expert Kernels",
                        "GGML_CPU_VEC_DOT_XN (patch 0007): a CPU expert that gets 2-8 tokens in a step computes them in one "
                        "pass over its weights (25 weight types, bit-identical). Measured 2026-12-15 at 5 x 150k: 79.5 / 86.4 "
                        "t/s on vs 76.3 off. On by default; off only to compare.", default=True),
            "0007-"), [f"{p}.path"], lambda pth: _is_moe_model(str(pth or ""), key)))
        yield
        _sl.addWidget(_shown_when(_patch_dep(
            _number_row(f"{p}.cpu_xn_tiled_from", "CPU Experts: Tiled Kernel from", 0, 512, 1, 0, "tok",
                        "GGML_CPU_XN_TILED_FROM (patch 0007): tokens per expert from which the CPU uses upstream's tiled "
                        "kernel instead of the multi-token ones. 0 = the measured crossover per weight type; 8 = upstream.",
                        default=0),
            "0007-"), [f"{p}.path"], lambda pth: _is_moe_model(str(pth or ""), key)))
        yield
        _sl.addWidget(_shown_when(_patch_dep(
            _toggle_row(f"{p}.cpu_mmid_skip_unused", "CPU Experts: Skip Unused Rows",
                        "GGML_CPU_MMID_SKIP_UNUSED (patch 0007): CPU expert matmuls skip the activation rows no CPU expert "
                        "reads (tokens whose experts are all on the GPU). On by default; off only to compare.", default=True),
            "0007-"), [f"{p}.path"], lambda pth: _is_moe_model(str(pth or ""), key)))
        yield
        _sl.addWidget(_patch_dep(
            _toggle_row(f"{p}.cpu_q8k_avx2", "AVX2 Activation Quantizer",
                        "GGML_CPU_Q8K_AVX2 (patch 0007): the CPU quantizes activations for K / IQ weights with AVX2 (same bytes "
                        "as the reference, about 3x faster). On by default; off only to compare.", default=True),
            "0007-"))
        yield
        _sl.addWidget(_patch_dep(
            _enum_row_strs(f"{p}.hidraft_type", "HiDraft Page Type",
                           [("q8_0 (default)", ""), ("f16", "f16")],
                           "LLAMA_HIDRAFT_TYPE (patch 0006, with DFlash far pages): the type of the far pages kept in RAM for "
                           "the drafter. f16 doubles their RAM."),
            "0006-"))
        yield
        _sl.addWidget(_patch_dep(
            _number_row(f"{p}.hidraft_sel_layer", "HiDraft Selection Layer", 0, 200, 1, 0, "",
                        "LLAMA_HIDRAFT_SEL_LAYER (patch 0006, with DFlash far pages): the drafter layer whose attention picks "
                        "the far pages. 0 = the build's choice.", default=0),
            "0006-"))
        yield
        _sl.addWidget(_patch_dep(
            _number_row(f"{p}.hidraft_max_tokens", "HiDraft Pages up to", 0, 4194304, 1024, 0, "tok",
                        "LLAMA_HIDRAFT_MAX_TOKENS (patch 0006, with DFlash far pages): the far-page store holds up to this many "
                        "tokens. 0 = the draft context size.", default=0),
            "0006-"))
        yield
        _sl.addWidget(_patch_dep(
            _toggle_row(f"{p}.host_register_alloc", "Fast Pinned Allocation",
                        "GGML_CUDA_HOST_REGISTER_ALLOC (patch 0007, Windows): large pinned buffers are allocated, touched from "
                        "several threads and registered, several times faster than cudaMallocHost at model load. On by "
                        "default; off = cudaMallocHost.", default=True),
            "0007-"))
        yield
        _sl.addWidget(_patch_dep(
            _toggle_row(f"{p}.trace_steps", "Log: Step Trace",
                        "LLAMA_SERVER_STEP_TRACE (patch 0005): one line per decoded batch in llama.log (tokens, slots, draft / "
                        "target time). Diagnostics only.", default=False),
            "0005-"))
        yield
        _sl.addWidget(_patch_dep(
            _toggle_row(f"{p}.trace_op_profile", "Log: Time per GPU Op",
                        "GGML_CUDA_OP_PROFILE (patch 0004): time of every GPU op in llama.log. Turns CUDA graphs off and "
                        "synchronizes after every op, so everything runs slower while it is on. Diagnostics only.", default=False),
            "0004-"))
        yield
        _sl.addWidget(_patch_dep(
            _number_row(f"{p}.trace_sched_prof", "Log: Scheduler Timing every", 0, 10000, 1, 0, "steps",
                        "GGML_SCHED_PROF (patch 0002): every N graph computes, llama.log gets where the time went (CPU compute, "
                        "waits, device launch, input copies). 0 = off. Diagnostics only.", default=0),
            "0002-"))
        yield
        _sl.addWidget(_shown_when(_patch_dep(
            _number_row(f"{p}.trace_kv_overlap", "Log: RAM Cache Row Reuse every", 0, 10000, 1, 0, "steps",
                        "GGML_CUDA_KV_HOST_OVERLAP (patch 0003, with KV Cache in RAM): every N decode gathers, llama.log gets "
                        "how many rows repeat between steps and slots. 0 = off. Diagnostics only.", default=0),
            "0003-", [f"{p}.kv_host"], lambda on: bool(on)), [f"{p}.path"], _idx_for))
        yield
        _sl.addWidget(_shown_when(_patch_dep(
            _number_row(f"{p}.trace_mmid_stats", "Log: CPU Expert Batch Sizes every", 0, 100000, 1, 0, "calls",
                        "GGML_CPU_MMID_STATS (patch 0007): every N CPU expert matmuls, llama.log gets how many tokens each "
                        "expert got and which kernel ran. 0 = off. Diagnostics only.", default=0),
            "0007-"), [f"{p}.path"], lambda pth: _is_moe_model(str(pth or ""), key)))
        yield
        _sl.addWidget(_patch_dep(
            _toggle_row(f"{p}.trace_cuda_pool", "Log: CUDA Pool",
                        "GGML_CUDA_POOL_TRACE (patch 0004): every temporary buffer the CUDA pool allocates or frees, in "
                        "llama.log. Diagnostics only.", default=False),
            "0004-"))
        yield
        # n_gpu_layers is greyed when fit is on — the auto-fitter aborts if it
        # sees a user-pinned ngl, so argv.build_argv() suppresses --n-gpu-layers
        # in that case. This dependency mirrors that suppression in the UI.
        _fit_off = lambda f: not bool(f)
        _sl.addWidget(_dependent(
            _number_row(f"{p}.n_gpu_layers", "GPU Layers",         0,   200,     1,   0, "",
                                               "Layers offloaded to GPU. Higher = faster, more VRAM."),
            [f"{p}.fit"], _fit_off))
        yield
        _moe_rows = QWidget()
        _mrl = QVBoxLayout(_moe_rows)
        _mrl.setContentsMargins(0, 0, 0, 0)
        _mrl.setSpacing(12)
        _mrl.addWidget(_moe_mode_row(p))
        yield
        _mrl.addWidget(_number_row(f"{p}.moe_threshold", "Dynamic Expert Prune Threshold", 0.0, 0.20, 0.005, 3, "",
                                   "GPU Dynamic Expert Pruning (Patch 0001): skip loading weights from VRAM for experts with router "
                                   "softmax weight below this threshold (e.g. 0.02 drops tail experts with <2% contribution, saving 25-40% "
                                   "GPU memory bandwidth on 8x7B, 8x22B, Qwen MoE, DeepSeek). 0 = off (default: 0.0).", default=0.0))
        yield
        _sl.addWidget(_shown_when(_moe_rows, [f"{p}.path"], _moe_for))
        yield
        _sl.addWidget(_shown_when(
            _number_row(f"{p}.n_cpu_ffn",    "CPU Dense FFN Layers", 0,   200,     1,   0, "",
                        "--n-cpu-ffn: keep the dense FFN weights of the first N layers on the CPU. 0 = off."),
            [f"{p}.path"], lambda pth: not _moe_for(pth)))
        yield
        _sl.addWidget(_line_row(f"{p}.device",         "Devices",
                                         "e.g. CUDA0,CUDA1 / Vulkan0 / none",
                                         "--device: explicit comma-separated device list. Empty = let llama-server pick (split-mode applies)."))
        yield

        _sl = _sec("Context Fitting",
                    "--fit — auto-shrink ctx_size to what the GPU can hold")
        yield
        _sl.addWidget(_tristate_row(f"{p}.fit", "Fit Context",
                                    "--fit on|off: auto-shrink ctx_size to what the model + KV actually fits in "
                                    "available memory. Server default = no flag, llama-server's own default (on).",
                                    "Server default (on)"))
        yield
        # absent = llama-server's own default, which is on
        _fit_on = lambda f: f is None or (bool(f) and str(f).lower() != "off")
        _sl.addWidget(_dependent(
            _number_row(f"{p}.fit_ctx",      "Fit Ctx Ceiling",    0,   2097152, 1024, 0, "tok",
                         "--fit-ctx: max ctx the fitter is allowed to grow to. 0 = use ctx_size."),
            [f"{p}.fit"], _fit_on))
        yield
        _sl.addWidget(_dependent(_headroom_row(p), [f"{p}.fit"], _fit_on))
        yield

        _sl = _sec("Cache",
                    "--cache-type-* — KV cache quantisation and reuse")
        yield
        _sl.addWidget(_enum_row_strs(f"{p}.cache_type_k", "Cache Type (K)", _CACHE_TYPES))
        yield
        _sl.addWidget(_enum_row_strs(f"{p}.cache_type_v", "Cache Type (V)", _CACHE_TYPES))
        yield
        _sl.addWidget(_number_row(f"{p}.cache_reuse",     "Cache Reuse",          0,   8192, 32, 0, "tok",
                                           "--cache-reuse: tokens to retain when reusing an existing slot."))
        yield

        _sl = _sec("Flags",
                    "llamacpp.models.<m>.* — per-model llama-server switches")
        yield
        _sl.addWidget(_enum_row_strs(f"{p}.flash_attn", "Flash Attention",
                                              [("On (recommended)", "on"),
                                               ("Auto", "auto"),
                                               ("Off", "off")],
                                              "--flash-attn: Flash Attention mode. 'on' enables fused banded relative-bias attention (PR #33063) and quantized KV cache acceleration; required for long contexts without memory spikes."))
        yield
        _c_hy, _sl_hy = _sec_card("MoE Hybrid Mode",
                                  "--moe-hybrid-* — each layer keeps its most used experts on the GPU; the CPU computes the others at the same time (MoE only)",
                                  patch="0001-moe-hybrid-strata-and-pruning")
        yield
        _hy_on = lambda on: bool(on)
        _sl_hy.addWidget(_dependent(
            _toggle_row(f"{p}.moe_hybrid_auto", "Auto Slot Memory",
                        "Size the slots at every start from the free VRAM (minus the Auto Cache Headroom below) and retry smaller after an "
                        "out-of-memory start. Slot Memory, when set, becomes a ceiling. Needs nvidia-smi.", default=False),
            [f"{p}.moe_hybrid"], _hy_on))
        yield
        _sl_hy.addWidget(_dependent(
            _number_row(f"{p}.moe_hybrid_mib", "Slot Memory", 0, 262144, 256, 0, "MiB",
                        "--moe-hybrid-mib: VRAM for expert slots (~78 MiB per slot per layer on Qwen3.6-35B-A3B Q4). With Auto Slot "
                        "Memory on: the ceiling, 0 = none.", default=0),
            [f"{p}.moe_hybrid"], _hy_on))
        yield
        _sl_hy.addWidget(_dependent(
            _number_row(f"{p}.moe_hybrid_max_tokens", "Max Batch", 1, 64, 1, 0, "tok",
                        "--moe-hybrid-max-tokens: the largest batch that uses the hybrid form (decoding is 1 token, speculative "
                        "verification a few). Larger batches (prompts) copy the experts to the GPU (default 16).", default=16),
            [f"{p}.moe_hybrid"], _hy_on))
        yield
        _sl_hy.addWidget(_dependent(
            _number_row(f"{p}.moe_hybrid_swap_every", "Rebalance Every", 1, 4096, 8, 0, "tok",
                        "--moe-hybrid-swap-every: generated tokens between two rebalances of the slots (default 32).", default=32),
            [f"{p}.moe_hybrid"], _hy_on))
        yield
        _sl_hy.addWidget(_dependent(
            _number_row(f"{p}.moe_hybrid_swap_max", "Moves per Rebalance", 0, 4096, 1, 0, "experts",
                        "--moe-hybrid-swap-max: experts moved per rebalance while generating, over all layers (default 32). After a prompt "
                        "up to 2048 move at once.", default=32),
            [f"{p}.moe_hybrid"], _hy_on))
        yield
        _sl_hy.addWidget(_dependent(
            _number_row(f"{p}.moe_hybrid_cache_bias", "Prefer GPU Experts", 0.0, 4.0, 0.05, 2, "",
                        help_text="--moe-hybrid-cache-bias: while generating, the routing picks experts already in the GPU slots more easily "
                                  "(+F on their router logit, for the choice only; the mixing weights stay the router's). More experts run on "
                                  "the GPU, so decoding gets faster, but the answer can change (lossy). PolyStrata used 0.5. "
                                  "Check quality (e.g. the OCR bench) before keeping it. 0 = off.", default=0.0),
            [f"{p}.moe_hybrid"], _hy_on))
        yield
        _sl_hy.addWidget(_dependent(
            _toggle_row(f"{p}.moe_hybrid_gpu_only", "GPU-Only Resident MoE",
                        "--moe-hybrid-gpu-only: compute only the experts resident in the GPU slots and skip the others (no CPU "
                        "branch). The skipped experts change the answer (lossy): a timing tool to see the GPU side alone, "
                        "not for real use.", default=False),
            [f"{p}.moe_hybrid"], _hy_on))
        yield
        _sl_hy.addWidget(_patch_dep(
            _toggle_row(f"{p}.trace_lend", "Log: Slot Lending",
                        "LLAMA_MOE_HYBRID_LEND_TRACE (patch 0002): one line per loan and refill of the expert slots, in "
                        "llama.log. Diagnostics only.", default=False),
            "0002-", [f"{p}.moe_hybrid"], _hy_on))
        yield
        _sl_hy.addWidget(_dependent(
            _line_row(f"{p}.moe_hybrid_dump", "Log: Routing Dump File", "",
                      "LLAMA_MOE_HYBRID_DUMP: append every routing decision to this file, to replay slot policies offline. "
                      "Grows quickly. Empty = off."),
            [f"{p}.moe_hybrid"], _hy_on))
        yield
        # additions of 2026-11-24 (inferzero / FreeToken ideas): all off by default, none adds VRAM
        _hy_cpu = lambda on, gpu_only: bool(on) and not bool(gpu_only)
        _sl_hy.addWidget(_dependent(
            _number_row(f"{p}.moe_hybrid_prompt_max", "Short Prompts in Hybrid", 0, 8192, 64, 0, "tok",
                        help_text="--moe-hybrid-prompt-max: prompt batches above Max Batch and up to this many tokens (tool results, "
                                  "short follow-ups) also run in the hybrid form - resident experts on the GPU, the others on the CPU, exact "
                                  "- instead of copying every expert of every layer to the GPU. Try 512-2048; "
                                  "0 = off (default).", default=0),
            [f"{p}.moe_hybrid"], _hy_on))
        yield
        _sl_hy.addWidget(_dependent(
            _number_row(f"{p}.moe_hybrid_prefetch", "Prefetch Prompt Experts", 0, 65536, 256, 0, "tok",
                        help_text="--moe-hybrid-prefetch: prompt batches of at least this many tokens copy the next layer's experts on a "
                                  "second GPU stream while the current layer computes, and read the routing back without stopping the GPU. "
                                  "Its staging buffer (~220 MiB on Qwen3.6-35B-A3B) is taken from Slot Memory, so VRAM use does not grow. "
                                  "Try 1024; 0 = off (default).", default=0),
            [f"{p}.moe_hybrid"], _hy_on))
        yield
        _sl_hy.addWidget(_dependent(
            _toggle_row(f"{p}.moe_hybrid_fused_cpu", "Fused CPU Experts",
                        "--moe-hybrid-fused-cpu: the CPU experts of a generated token run as two fused CPU steps (gate+up+activation, "
                        "then down+weights+sum) instead of a chain of ops: fewer thread barriers per layer, the same output. Needs a "
                        "build with the CPU backend linked in (telecode's patched build is).", default=False),
            [f"{p}.moe_hybrid", f"{p}.moe_hybrid_gpu_only"], _hy_cpu))
        yield
        _sl_hy.addWidget(_dependent(
            _toggle_row(f"{p}.moe_hybrid_lend", "Lend Slots to Prompts",
                        "--moe-hybrid-lend: prompt batches compute inside the slot memory of the last layers instead of a "
                        "buffer of their own (about 2 GB at ubatch 2048), so Slot Memory can be that much larger. Those "
                        "layers' experts are copied back before the next generated token.", default=False),
            [f"{p}.moe_hybrid"], _hy_on))
        yield
        _sl_hy.addWidget(_patch_dep(
            _toggle_row(f"{p}.moe_lend_small_pools", "Lend: Size Generation Room for Real Steps",
                        "LLAMA_MOE_LEND_SMALL_POOLS (patch 0002, Qwen4 attention index): the memory kept free for generated "
                        "batches is measured with the index pools a small batch really rebuilds, not all of them (5 x 150k: "
                        "about 714 -> ~150 MiB), so Slot Memory can be that much larger. A full rebuild after a conversation "
                        "edit still works: that one step borrows slots like a prompt batch. Same output.", default=False),
            "0002-", [f"{p}.moe_hybrid", f"{p}.moe_hybrid_lend"], lambda on, lend: bool(on) and bool(lend)))
        yield
        _sl_hy.addWidget(_dependent(
            _toggle_row(f"{p}.moe_hybrid_dedup", "Experts Once in Memory",
                        "--moe-hybrid-dedup: RAM keeps only the experts that are not in a GPU slot (for the layers whose slots "
                        "are not lent to prompts): a swap moves the evicted expert into the RAM row the new one leaves. Saves "
                        "about the slot memory of those layers in RAM (3.6 GB at 5,952 MiB of slots), same speed. Needs the "
                        "experts in pinned memory (mmap off).", default=False),
            [f"{p}.moe_hybrid"], _hy_on))
        yield
        _sl_hy.addWidget(_patch_dep(
            _toggle_row(f"{p}.moe_hybrid_adaptive", "Layer-Adaptive Rebalance Decay",
                        "LLAMA_MOE_HYBRID_ADAPTIVE (patch 0002, default off): opt-in; weights MoE swaps and decay by per-layer routing "
                        "skew so heavily focused layers keep hot experts longer while flatter layers adapt faster. Off preserves lossless baseline.", default=False),
            "0002-", [f"{p}.moe_hybrid"], _hy_on))
        yield
        _sl_hy.addWidget(_patch_dep(
            _toggle_row(f"{p}.cuda_mapped_demand", "Mapped Host VMM Demand Commit & Uncommit",
                        "GGML_CUDA_MAPPED_DEMAND (patch 0002/0003, default on): reserve mapped host KV VMM virtually, commit 2 MiB "
                        "pinned slabs on demand, and decommit unused tail slabs on slot clear/shrink.", default=True),
            "0002-"))
        yield
        _sl_hy.addWidget(_dependent(
            _number_row(f"{p}.moe_hybrid_prompt_seed", "Prompt Weight", 0, 4096, 16, 0, "tok",
                        help_text="--moe-hybrid-prompt-seed N: after a prompt, its routing counts weigh as N tokens at most. "
                                  "A long prompt otherwise decides the slots for the next few hundred generated tokens. "
                                  "Output is unchanged. Try 64; 0 = off (default).", default=0),
            [f"{p}.moe_hybrid"], _hy_on))
        yield
        _sl_hy.addWidget(_dependent(
            _toggle_row(f"{p}.moe_hybrid_prompt_all", "Refill All Slots After a Prompt",
                        "--moe-hybrid-prompt-all: after a prompt every slot may take another expert, so the reply starts with "
                        "the experts the prompt used most. Off = only the colder half of each layer's slots changes and the "
                        "rest follows over the next hundred or so tokens. Output is unchanged.", default=False),
            [f"{p}.moe_hybrid"], _hy_on))
        yield
        _sl_hy.addWidget(_dependent(
            _toggle_row(f"{p}.moe_hybrid_remember", "Remember Slots",
                        "--moe-hybrid-state: keep which experts sit in the GPU slots (and their routing counts) in "
                        "data/moe-hybrid/<model>.state, written at most every 30 s, so the next start begins with the experts this "
                        "model used last instead of the first ones of each layer.", default=False),
            [f"{p}.moe_hybrid"], _hy_on))
        yield
        _sl_hy.addWidget(_dependent(
            _line_row(f"{p}.moe_hybrid_state", "Slot State File", "data/moe-hybrid/<model>.state",
                      "--moe-hybrid-state: a file of your own for the slot state instead of Remember Slots' default path; "
                      "set = used even with Remember Slots off. Empty = Remember Slots decides."),
            [f"{p}.moe_hybrid"], _hy_on))
        yield

        _c_ec, _sl_ec = _sec_card("MoE Expert Cache",
                                  "llama.cpp --moe-cache-mib + telecode's automatic sizing — keep the hottest experts of CPU-resident layers in VRAM (MoE only)")
        yield
        _sl_ec.addWidget(_number_row(f"{p}.moe_cache_mib", "Cache Size", 0, 262144, 256, 0, "MiB",
                                           "--moe-cache-mib: VRAM for the experts of layers kept on the CPU (--n-cpu-moe / --cpu-moe), "
                                           "split among GPUs like the layers. 0 = off. Without CPU-miss mode a missing expert is uploaded "
                                           "before the layer runs (upstream behaviour)."))
        yield
        _sl_ec.addWidget(_toggle_row(f"{p}.moe_cache_auto", "Auto Cache Size",
                                           "Size the cache at every start from the VRAM that is free then, minus the dense weights, the KV cache for the "
                                           "context in use and the headroom below, and start again with a smaller cache if the server still runs out of GPU "
                                           "memory (up to 3 times, 20% smaller each). Cache Size above, when set, becomes a ceiling. Needs nvidia-smi."))
        yield
        _sl_ec.addWidget(_dependent(
            _number_row(f"{p}.moe_cache_auto_headroom_mib", "Auto Cache Headroom", 0, 16384, 128, 0, "MiB",
                         "VRAM kept free for compute buffers, the CUDA context and other programs when the cache size is chosen automatically.", default=1500),
            [f"{p}.moe_cache_auto"], lambda a: bool(a)))
        yield

        # Shown only for the MoE mode they belong to; hidden (not greyed) on a dense model.
        _mode_paths = [f"{p}.moe_hybrid", f"{p}.cpu_moe", f"{p}.n_cpu_moe"]
        _mode_of = lambda h, c, n: _moe_mode({"moe_hybrid": h, "cpu_moe": c, "n_cpu_moe": n})
        _shown_when(_c_hy, _mode_paths + [f"{p}.path"],
                    lambda h, c, n, pth: _moe_for(pth) and _mode_of(h, c, n) == "hybrid")
        _shown_when(_c_ec, _mode_paths + [f"{p}.path"],
                    lambda h, c, n, pth: _moe_for(pth) and _mode_of(h, c, n) in ("layers", "all"))

        _c_ds, _sl_ds = _sec_card("Dense Optimizations (Head & Layer Pruning)",
                                  "--head-subset and ShortGPT layer pruning — optimize dense models (27B/32B/70B) for 12GB VRAM",
                                  patch="0001-moe-hybrid-strata-and-pruning")
        yield
        _sl_ds.addWidget(_number_row(f"{p}.head_subset", "Head Subset", 0, 152064, 256, 0, "rows",
                                     "--head-subset: GPU-resident vocabulary rows (Patch 0001). Keeps top N rows + 1024 special tokens in VRAM. "
                                     "Accelerates dense models when lm_head is offloaded to host RAM, eliminating PCIe/DRAM bandwidth bottleneck. "
                                     "Works standalone without MTP or as default for MTP. 0 = off."))
        yield
        _sl_ds.addWidget(_line_row(f"{p}.head_subset_ids", "Head Subset Token IDs",
                                   "path/to/tokens.txt",
                                   "--head-subset-ids: optional text file with specific token IDs (one per line, ranked by frequency) to keep in VRAM."))
        yield
        _sl_ds.addWidget(_number_row(f"{p}.layer_prune_ratio", "Layer Keep Ratio (ShortGPT)", 0.50, 1.00, 0.05, 2, "",
                                     "ShortGPT layer pruning: fraction of layers to retain (e.g. 0.75 keeps 75% of layers, "
                                     "dropping the redundant 25% middle layers to fit a 27B-32B model 100% in 12GB VRAM at 40+ tok/s). "
                                     "1.00 = keep all layers (off).", default=1.00))
        yield
        _sl_ds.addWidget(_line_row(f"{p}.layer_drop_range", "Custom Drop Layer Range",
                                   "e.g. 16-23",
                                   "Optional explicit inclusive layer range to skip (format START-END, e.g. '16-23'). Empty = use Keep Ratio."))
        yield

        _sl = _sec("Chat Template", "--jinja / --chat-template-file / --chat-template — how the conversation is turned into a prompt")
        yield
        _sl.addWidget(_code_row(f"{p}.chat_template",   "Chat Template Override",
                                         "(empty = use model's built-in)",
                                         "--chat-template: override the GGUF's chat template by name "
                                         "or paste an inline jinja template.",
                                         height=200, highlighter=_JinjaHighlighter))
        yield
        _sl.addWidget(_line_row(f"{p}.chat_template_file", "Chat Template File",
                                         "/path/to/template.jinja",
                                         "--chat-template-file: load the jinja template from a file (alternative to the inline override above)."))
        yield
        _rs_kw.addWidget(_code_row(f"{p}.chat_template_kwargs", "Server kwargs (--chat-template-kwargs)",
                                         '{"enable_thinking": false}',
                                         "--chat-template-kwargs: a JSON object of extra variables for the chat template, as the "
                                         "server default. Clients that talk to llama-server directly get it; requests through the "
                                         "proxy are covered by the Proxy kwargs below. "
                                         "Invalid JSON is skipped with a log warning.",
                                         height=80))
        yield

        _sl = _sec("RoPE",
                    "--rope-* — position-embedding scaling to stretch context past training length", adv=True)
        yield
        _sl.addWidget(_enum_row(
            f"{p}.rope_scaling", "RoPE Scaling",
            [("Model default", ""), ("none", "none"), ("linear", "linear"), ("yarn", "yarn")],
            "--rope-scaling. Empty = model default.",
            max_width=360))
        yield
        _has_rope_scaling = lambda rs: bool(str(rs or "").strip()) and str(rs).strip().lower() != "none"
        _yarn_active = lambda rs: str(rs or "").strip().lower() == "yarn"
        _sl.addWidget(_dependent(
            _number_row(f"{p}.rope_freq_base", "RoPE Freq Base",       0, 10000000, 1000, 0, "",
                         "--rope-freq-base. 0 = model default."),
            [f"{p}.rope_scaling"], _has_rope_scaling))
        yield
        _sl.addWidget(_dependent(
            _number_row(f"{p}.rope_freq_scale","RoPE Freq Scale",      0, 4.0, 0.05, 2, "",
                         "--rope-freq-scale. 0 = model default."),
            [f"{p}.rope_scaling"], _has_rope_scaling))
        yield

        _sl = _sec("YaRN",
                    "--yarn-* — only applied when RoPE Scaling is set to yarn", adv=True)
        yield
        _sl.addWidget(_dependent(
            _number_row(f"{p}.yarn_orig_ctx",  "YaRN Orig Ctx",        0, 1048576, 1024, 0, "tok",
                         "--yarn-orig-ctx: original training context for YaRN scaling."),
            [f"{p}.rope_scaling"], _yarn_active))
        yield
        # YaRN fine-tuning — defaults are -1.0 (auto) upstream; 0 here means
        # "skip flag emission, use server default".
        _sl.addWidget(_dependent(
            _number_row(f"{p}.yarn_ext_factor",  "YaRN Ext Factor",  -1.0, 4.0, 0.05, 2, "",
                         "--yarn-ext-factor: extrapolation mix factor. 0 = use server default (auto)."),
            [f"{p}.rope_scaling"], _yarn_active))
        yield
        _sl.addWidget(_dependent(
            _number_row(f"{p}.yarn_attn_factor", "YaRN Attn Factor", -1.0, 4.0, 0.05, 2, "",
                         "--yarn-attn-factor: scale sqrt(t) or attention magnitude. 0 = default."),
            [f"{p}.rope_scaling"], _yarn_active))
        yield
        _sl.addWidget(_dependent(
            _number_row(f"{p}.yarn_beta_slow",   "YaRN Beta Slow",   -1.0, 4.0, 0.05, 2, "",
                         "--yarn-beta-slow: high correction dim (alpha). 0 = default."),
            [f"{p}.rope_scaling"], _yarn_active))
        yield
        _sl.addWidget(_dependent(
            _number_row(f"{p}.yarn_beta_fast",   "YaRN Beta Fast",   -1.0, 64.0, 0.5, 2, "",
                         "--yarn-beta-fast: low correction dim (beta). 0 = default."),
            [f"{p}.rope_scaling"], _yarn_active))
        yield

        _sl = _sec("Draft Model (Speculative)",
                    "--spec-* / --draft-* — speculative decoding algorithm & draft tuning for this model")
        yield
        _mutex_spec_default_vs_type(f"{p}.spec_default", f"{p}.spec_type")
        _sl.addWidget(_dependent(
            _spec_type_multi_row(f"{p}.spec_type", "Spec Type"),
            [f"{p}.spec_default"],
            lambda sd: not bool(sd),
        ))
        yield
        _sl.addWidget(_dependent(
            _toggle_row(f"{p}.spec_default", "Spec Default (auto-pick)",
                        "--spec-default: let llama-server auto-pick a working spec config for this model (e.g. enables draft-mtp automatically if model has MTP heads)."),
            [f"{p}.spec_type"],
            lambda st: not _spec_value_is_active(st),
        ))
        yield
        _sl.addWidget(_line_row(f"{p}.draft_model", "Draft Model (GGUF)",
                                         "D:/models/draft-0.6b.gguf",
                                         "--model-draft: separate small LM for draft tokens. "
                                         "Leave empty + Spec Type=ngram-simple for prompt-lookup self-speculation, "
                                         "or Spec Type=draft-mtp to use the main model's MTP heads."))
        yield
        _gd_w, _gd = _group("Draft model / MTP")
        yield
        _gns_w, _gns = _group("N-gram (simple / map-k)")
        yield
        _gnm_w, _gnm = _group("N-gram mod")
        yield
        _gsx_w, _gsx = _group("Suffix drafter (patched build)")
        yield
        _gnc_w, _gnc = _group("N-gram cache")
        yield
        # Draft knobs are active when either: a draft GGUF is set, OR a draft-*
        # spec strategy is active (draft-mtp uses model's own heads, no draft GGUF).
        _draft_knobs_active = lambda dm, st: bool(str(dm or "").strip()) or _has_spec(st, "draft-simple", "draft-eagle3", "draft-mtp")
        _draft_paths = [f"{p}.draft_model", f"{p}.spec_type"]
        _gd.addWidget(
            _number_row(f"{p}.n_gpu_layers_draft", "Draft GPU Layers", 0, 200, 1, 0, "",
                         "--n-gpu-layers-draft / -ngld: layers of the draft model on GPU.")
        )
        yield
        _gd.addWidget(
            _enum_row_strs(f"{p}.cache_type_k_draft", "Draft Cache (K)", [("(default)", "")] + _CACHE_TYPES,
                            "--cache-type-k-draft: K-cache dtype for the draft model.")
        )
        yield
        _gd.addWidget(
            _enum_row_strs(f"{p}.cache_type_v_draft", "Draft Cache (V)", [("(default)", "")] + _CACHE_TYPES,
                            "--cache-type-v-draft: V-cache dtype for the draft model.")
        )
        yield
        _gd.addWidget(
            _line_row(f"{p}.device_draft",         "Draft Devices",
                       "e.g. CUDA0,CUDA1",
                       "--device-draft / -devd: comma-separated device list for draft offload.")
        )
        yield
        _draft_moe_active = lambda dm, st: _draft_knobs_active(dm, st) and _is_moe_model(str(dm or ""), "")
        _gd.addWidget(_dependent(
            _toggle_row(f"{p}.cpu_moe_draft",      "Draft CPU MoE (all)",
                         "--cpu-moe-draft: keep ALL MoE expert layers of the draft model on CPU. (Disabled for dense draft models)"),
            _draft_paths, _draft_moe_active))
        yield
        _gd.addWidget(_dependent(
            _number_row(f"{p}.n_cpu_moe_draft",    "Draft CPU MoE Layers", 0, 200, 1, 0, "",
                         "--n-cpu-moe-draft: first N MoE layers of the draft model on CPU. (Disabled for dense draft models)"),
            _draft_paths, _draft_moe_active))
        yield
        _gd.addWidget(
            _number_row(f"{p}.draft_n",     "Draft Max Tokens",  0, 32,   1,    0, "",
                         "--spec-draft-n-max: max draft tokens per step. v9243 default 3 (was 16).")
        )
        yield
        _gd.addWidget(
            _number_row(f"{p}.draft_n_min", "Draft Min Tokens",  0, 32,   1,    0, "",
                         "--spec-draft-n-min: minimum draft length before accepting. Typical: 0–2.")
        )
        yield
        _gd.addWidget(
            _number_row(f"{p}.draft_p_min", "Draft Min Probability", 0.0, 1.0, 0.05, 2, "",
                         "--spec-draft-p-min: reject draft tokens below this probability. "
                         "v9243 default 0.00 (was 0.75). Draft-model: 0.5–0.75. N-gram: 0.1.")
        )
        yield
        _gd.addWidget(
            _number_row(f"{p}.draft_p_split", "Draft P-Split", 0.0, 1.0, 0.05, 2, "",
                         "--spec-draft-p-split: speculative decoding split probability (default 0.10).")
        )
        yield
        _gd.addWidget(
            _number_row(f"{p}.spec_draft_head_subset", "Draft Head Subset (MTP Override)", 0, 152064, 256, 0, "rows",
                         "--spec-draft-head-subset: GPU-resident draft vocabulary rows (Patch 0001) specifically for MTP draft steps. "
                         "When set, leaves base target model verification full-head and exact. If 0, inherits --head-subset.")
        )
        yield
        _gd.addWidget(
            _line_row(f"{p}.spec_draft_head_subset_ids", "Draft Head Subset IDs (MTP)", "path/to/draft-tokens.txt",
                      "--spec-draft-head-subset-ids: optional token IDs file specifically for draft steps.")
        )
        yield
        _gd.addWidget(
            _number_row(f"{p}.spec_draft_n_ubatch", "Draft Micro-Batch", 0, 8192, 64, 0, "tok",
                         "--spec-draft-n-ubatch: draft micro-batch size. 0 = same as main ubatch.")
        )
        yield
        _gd.addWidget(
            _line_row(f"{p}.spec_draft_override_tensor", "Draft Tensor Override",
                       "blk\\.[0-9]+\\.ffn_.*=CPU",
                       "--spec-draft-override-tensor: per-tensor buffer override for the draft model. Pattern=buffer (regex).")
        )
        yield
        _gd.addWidget(
            _enum_row_strs(f"{p}.spec_draft_sampling", "Draft Sampling",
                           [("Default", ""), ("greedy", "greedy"), ("probabilistic", "probabilistic")],
                           "--spec-draft-sampling: how the draft is sampled. Empty = server default.")
        )
        yield
        _gd.addWidget(
            _patch_dep(_enum_row_strs(f"{p}.spec_verify", "Draft Verification",
                           [("Default", ""), ("token", "token"), ("block", "block")],
                           "--spec-verify (patch 0006): block decides on the whole sampled draft at once and keeps more "
                           "tokens per step with the same output distribution. Needs Draft Sampling = probabilistic and "
                           "a temperature above 0; empty = token."), "0006-",
                       [f"{p}.spec_draft_sampling"], lambda v: v == "probabilistic")
        )
        yield
        _gd.addWidget(
            _patch_dep(_number_row(f"{p}.spec_dflash_far_pages", "DFlash Far Pages (HiDraft)", 0, 64, 1, 0, "pages",
                         "--spec-dflash-far-pages (patch 0006): a sliding-window DFlash draft also sees up to N pages of 64 older "
                         "positions per step, picked by key similarity and n-gram matches. Keeps the draft's K/V of every position "
                         "in host RAM (about 2.7 KB per position, ~2 GB at 5 x 150k). 0 = off."), "0006-")
        )
        yield
        _gd.addWidget(
            _line_row(f"{p}.spec_draft_cpu_mask", "Draft CPU Mask", "hex -- empty = default",
                       "--spec-draft-cpu-mask: affinity mask for the draft model threads.")
        )
        yield
        _gd.addWidget(
            _number_row(f"{p}.spec_draft_prio", "Draft Priority", 0, 3, 1, 0, "",
                         "--spec-draft-prio: draft thread priority. 0=normal, 1=med, 2=high, 3=realtime.")
        )
        yield
        _gd.addWidget(
            _toggle_row(f"{p}.spec_draft_poll", "Draft Polling",
                         "--spec-draft-poll <0|1>: busy-poll for draft work.")
        )
        yield
        _gd.addWidget(
            _number_row(f"{p}.threads_draft", "Draft Threads", 0, 128, 1, 0, "",
                         "--threads-draft: CPU threads for draft-model generation. 0 = match --threads.")
        )
        yield
        _gd.addWidget(
            _number_row(f"{p}.threads_batch_draft", "Draft Batch Threads", 0, 128, 1, 0, "",
                         "--threads-batch-draft: CPU threads for draft-model prompt processing.")
        )
        yield
        _gd.addWidget(
            _line_row(f"{p}.spec_synth_rates", "Spec Synth Rates (SpecExec)", "e.g. 0.9,0.8,0.7",
                      "--spec-synth-rates: synthetic candidate acceptance rates for evaluating tree speculation forward passes.")
        )
        yield
        _gd.addWidget(
            _number_row(f"{p}.spec_synth_len", "Spec Synth Length", 0, 128, 1, 0, "tok",
                         "--spec-synth-len: mean synthetic speculation acceptance length (benchmarking SpecExec). 0 = off.")
        )
        yield

        # N-gram knobs for spec_type=ngram-simple / ngram-map-k / ngram-mod
        _ngram_simple_active = lambda st: _has_spec(st, "ngram-simple", "ngram-map-k", "ngram-map-k4v")
        _gns.addWidget(
            _number_row(f"{p}.spec_ngram_size_n", "N-gram N (size-n)", 0, 64, 1, 0, "",
                         "Lookup key length for ngram-simple / ngram-map-k. 0 = default.")
        )
        yield
        _gns.addWidget(
            _number_row(f"{p}.spec_ngram_size_m", "N-gram M (size-m)", 0, 64, 1, 0, "",
                         "Draft length per match for ngram-simple / ngram-map-k. 0 = default.")
        )
        yield
        _ngram_mod_active = lambda st: _has_spec(st, "ngram-mod")
        _gnm.addWidget(
            _number_row(f"{p}.spec_ngram_mod_n_match", "N-gram Mod Match", 0, 256, 1, 0, "tok",
                         "--spec-ngram-mod-n-match: lookup length for ngram-mod (default 24).")
        )
        yield
        _gnm.addWidget(
            _number_row(f"{p}.spec_ngram_mod_n_min", "N-gram Mod Min Draft", 0, 1024, 1, 0, "tok",
                         "--spec-ngram-mod-n-min: a match must give at least this many tokens or nothing is drafted (default 48). "
                         "High = drafts only on long repeats (edits, rewrites), where nearly all tokens are accepted.")
        )
        yield
        _gnm.addWidget(
            _number_row(f"{p}.spec_ngram_mod_n_max", "N-gram Mod Max Draft", 0, 1024, 1, 0, "tok",
                         "--spec-ngram-mod-n-max: longest ngram-mod draft (default 64).")
        )
        yield

        # ngram-suffix (patch 0005)
        _suffix_active = lambda st: _has_spec(st, "ngram-suffix")
        _gsx.addWidget(
            _number_row(f"{p}.spec_suffix_n_max", "Suffix Max Draft", 0, 1024, 1, 0, "tok",
                         "PATCHED BUILD. --spec-suffix-n-max: longest ngram-suffix draft (default 32).")
        )
        yield
        _gsx.addWidget(
            _number_row(f"{p}.spec_suffix_n_min", "Suffix Min Draft", 0, 1024, 1, 0, "tok",
                         "PATCHED BUILD. --spec-suffix-n-min: shorter drafts are dropped (default 2). Raise it on a MoE with experts on "
                         "the CPU, where a short wrong draft costs extra expert loads.")
        )
        yield
        _gsx.addWidget(
            _number_row(f"{p}.spec_suffix_key_min", "Suffix Min Match", 0, 64, 1, 0, "tok",
                         "PATCHED BUILD. --spec-suffix-key-min: shortest suffix that counts as a match (default 4).")
        )
        yield
        _gsx.addWidget(
            _number_row(f"{p}.spec_suffix_factor", "Suffix Length Factor", 0.0, 64.0, 0.5, 2, "x",
                         "PATCHED BUILD. --spec-suffix-factor: a draft is at most this many times the match length (default 1.0).")
        )
        yield
        _gsx.addWidget(
            _number_row(f"{p}.spec_suffix_p_min", "Suffix Min Vote Share", 0.0, 1.0, 0.05, 2, "",
                         "PATCHED BUILD. --spec-suffix-p-min: the draft stops where the most frequent next token among the earlier "
                         "matches has less than this share (default 0.10).")
        )
        yield
        _gsx.addWidget(
            _number_row(f"{p}.spec_suffix_history", "Suffix History", 0, 16777216, 65536, 0, "tok",
                         "PATCHED BUILD. --spec-suffix-history: tokens of earlier outputs kept for every request (host RAM, about "
                         "60 bytes per token with the index; default 262144). 0 = the request only.")
        )
        yield
        _gsx.addWidget(
            _number_row(f"{p}.spec_suffix_global", "Suffix Shared Store", 0, 16777216, 65536, 0, "tok",
                         "PATCHED BUILD (patch 0006). --spec-suffix-global: one store shared by all slots with every request's prompt "
                         "and output, at most N tokens (about 20 bytes each, oldest requests evicted first; 1048576 holds five 150k "
                         "conversations). Replaces Suffix History. 0 = off.")
        )
        yield
        _gsx.addWidget(
            _number_row(f"{p}.spec_suffix_tau", "Suffix Hand-Over Score", -16.0, 16.0, 0.5, 2, "tok",
                         "PATCHED BUILD (patch 0006). --spec-suffix-tau: with a model drafter after ngram-suffix, a suffix draft whose "
                         "expected accepted tokens are below this is dropped and the model drafts instead. Below 0 = auto (the model "
                         "drafter's running mean, -F until measured); 0 = off.")
        )
        yield

        # Lookup caches only matter for spec_type=ngram-cache.
        _ngram_cache_active = lambda st: _has_spec(st, "ngram-cache")
        _gnc.addWidget(
            _line_row(f"{p}.lookup_cache_static", "Lookup Cache (static)",
                       "./data/lookup-static.bin",
                       "--lookup-cache-static. Only used when Spec Type = ngram-cache. "
                       "Precomputed via llama-lookup-create; read-only at runtime.")
        )
        yield
        _gnc.addWidget(
            _line_row(f"{p}.lookup_cache_dynamic", "Lookup Cache (dynamic)",
                       "./data/lookup-dyn.bin",
                       "--lookup-cache-dynamic. Only loaded when Spec Type = ngram-cache. "
                       "NOTE: llama-server does not persist writes — file will not be created or updated.")
        )
        yield

        # each group shows only while its spec type (or a draft GGUF) is selected
        _sl.addWidget(_shown_when(_gd_w, _draft_paths, _draft_knobs_active))
        yield
        _sl.addWidget(_shown_when(_gns_w, [f"{p}.spec_type"], _ngram_simple_active))
        yield
        _sl.addWidget(_shown_when(_gnm_w, [f"{p}.spec_type"], _ngram_mod_active))
        yield
        _sl.addWidget(_shown_when(_gsx_w, [f"{p}.spec_type"], _suffix_active))
        yield
        _sl.addWidget(_shown_when(_gnc_w, [f"{p}.spec_type"], _ngram_cache_active))
        yield

        # Per-model Inference Defaults — proxy-applied per-request body fields.
        # Override hierarchy: request body > this > top-level llamacpp.inference.
        ip = f"{p}.inference_defaults"
        # sampling + context_overflow + drop_prior_thinking: Sampling Defaults matrix (top of the page)

        form_layout.addWidget(_rc)
        yield
        _sl = _rs_parse     # inference_defaults.reasoning.*: detection only, does not change what the model generates
        rp = f"{ip}.reasoning"
        # Absent per model = the global llamacpp.inference.reasoning.* (code default on).
        _g_reason = get_path(read_settings(), "llamacpp.inference.reasoning", {}) or {}
        _sl.addWidget(_toggle_row(f"{rp}.enabled",              "Parse <think> Blocks",
                                  default=bool(_g_reason.get("enabled", True))))
        yield
        _think_enabled = lambda en: bool(en)
        _sl.addWidget(_dependent(
            _line_row(f"{rp}.start",                  "Start Tag", "<think>"),
            [f"{rp}.enabled"], _think_enabled))
        yield
        _sl.addWidget(_dependent(
            _line_row(f"{rp}.end",                    "End Tag",   "</think>"),
            [f"{rp}.enabled"], _think_enabled))
        yield
        _sl.addWidget(_dependent(
            _toggle_row(f"{rp}.emit_thinking_blocks", "Emit Thinking Blocks",
                        default=bool(_g_reason.get("emit_thinking_blocks", True))),
            [f"{rp}.enabled"], _think_enabled))
        yield

        _sl = _rs_think     # inference_defaults.thinking.*: empty key leaves it to the template
        tkp = f"{ip}.thinking"
        _sl.addWidget(_line_row(f"{tkp}.template_key", "Template Key", "",
            "Which chat-template variable carries the on/off switch. Qwen 3.x / 3.8: "
            "enable_thinking. LEAVE EMPTY to send nothing and let the template decide "
            "- the toggle below only takes effect once a key is set. Models whose lever "
            "is an effort string rather than a boolean are handled by the Reasoning "
            "Effort map below."))
        yield
        _sl.addWidget(_dependent(
            _toggle_row(f"{tkp}.enabled", "Thinking",
                "On sends <key>=true, off sends <key>=false. Sets the model own "
                "chat-template switch, so off actually stops reasoning being generated "
                "- unlike Parse <think> Blocks (Advanced: <think> parser below), which only controls whether the "
                "proxy surfaces thinking while the model still generates it and still "
                "pays the context."),
            [f"{tkp}.template_key"], lambda k: bool(str(k or "").strip())))
        yield

        _sl = _rs_eff       # inference_defaults.reasoning_effort.*: Claude Code level -> this model's vocabulary
        rep = f"{ip}.reasoning_effort"
        _sl.addWidget(_line_row(f"{rep}.template_key", "Template Key", "reasoning_effort",
            "Which chat-template variable carries the effort string. Qwen 3.x / "
            "GPT-OSS both call it `reasoning_effort`."))
        yield
        # Dynamic list, same affordances as the token budget card on the
        # llama.cpp page: framed row per entry, inline value, Remove, and an
        # Add bar for custom effort keys. Standard Claude Code keys are seeded
        # by config._ensure_model_effort_maps and cannot be deleted or renamed;
        # anything else is a custom key the user added.
        from config import STANDARD_EFFORT_KEYS as _STD_EFFORT_KEYS_M

        _eff_rows_host = QWidget()
        _eff_rows_layout = QVBoxLayout(_eff_rows_host)
        _eff_rows_layout.setContentsMargins(0, 0, 0, 0)
        _eff_rows_layout.setSpacing(8)
        # An empty Template Key disables the whole mapping in the translator
        # (proxy/translate.py::_apply_reasoning_effort_template), so grey the
        # rows out with it rather than let them look live. Qwen 3.6, for one,
        # has no reasoning_effort variable at all — clearing the key is how you
        # switch this off for such a model.
        _eff_key_set = lambda k: bool(str(k or "").strip())
        _sl.addWidget(_dependent(_eff_rows_host, [f"{rep}.template_key"], _eff_key_set))
        yield

        _eff_add_bar = QWidget()
        _eab = QHBoxLayout(_eff_add_bar)
        _eab.setContentsMargins(0, 4, 0, 0)
        _eab.setSpacing(8)
        _eff_add_key = QLineEdit()
        _eff_add_key.setPlaceholderText("custom effort key (e.g. ultra)")
        _eff_add_key.setMinimumWidth(300)
        _eff_add_btn = QPushButton("+ Add")
        _eff_add_btn.setProperty("class", "primary")
        _eff_add_btn.setMaximumWidth(80)
        _eab.addWidget(_eff_add_key, 1)
        yield
        _eab.addWidget(_eff_add_btn)
        yield
        _eab.addStretch(1)
        _sl.addWidget(_dependent(_eff_add_bar, [f"{rep}.template_key"], _eff_key_set))
        yield

        def _build_model_effort_row(ekey: str, value) -> QWidget:
            path = f"{rep}.map.{ekey}"
            is_std = ekey.lower() in _STD_EFFORT_KEYS_M
            row = QFrame()
            row.setObjectName("effRow")   # a bare QFrame rule would box every QLabel inside too
            row.setStyleSheet(
                f"QFrame#effRow {{ background: {BG_ELEV}; border: 1px solid {BORDER};"
                f" border-radius: 6px; }}"
            )
            rl = QHBoxLayout(row)
            rl.setContentsMargins(10, 6, 10, 6)
            rl.setSpacing(10)

            if is_std:
                head = QLabel(
                    f"<b style='color:{FG}'>{ekey}</b>"
                    f" <span style='color:{FG_MUTE}; font-weight:normal;"
                    f" font-size:10.5px;'>&#183; claude code</span>"
                )
                head.setTextFormat(Qt.TextFormat.RichText)
                head.setMinimumWidth(140)
            else:
                head = QLineEdit(ekey)
                head.setMinimumWidth(140)
                head.setMaximumWidth(180)
                head.setStyleSheet(
                    f"QLineEdit {{ background: transparent;"
                    f" border: 1px solid transparent; color: {FG};"
                    f" font-weight: bold; padding: 2px 4px; }}"
                    f" QLineEdit:focus {{ border: 1px solid {BORDER};"
                    f" background: {BG_ELEV}; }}"
                )
                head.setToolTip("Custom effort key - edit to rename.")

                def _rename(old=ekey, e=head):
                    new_k = e.text().strip()
                    if not new_k or new_k == old:
                        e.setText(old)
                        return
                    if new_k.lower() in _STD_EFFORT_KEYS_M:
                        QMessageBox.warning(content, "Reserved", f"{new_k} is a standard key.")
                        e.setText(old)
                        return
                    cur = get_path(read_settings(), f"{rep}.map", {}) or {}
                    if new_k in cur:
                        QMessageBox.warning(content, "Exists", f"{new_k} already exists.")
                        e.setText(old)
                        return
                    val = cur.get(old, "")
                    remove_path(f"{rep}.map.{old}")
                    patch_settings(f"{rep}.map.{new_k}", val)
                    _refresh_model_effort_map()
                head.editingFinished.connect(_rename)
            rl.addWidget(head)

            arrow = QLabel("→")
            arrow.setStyleSheet(f"color: {FG_DIM};")
            rl.addWidget(arrow)

            ed = QLineEdit()
            ed.setPlaceholderText("(empty - emits nothing for this level)")
            ed.setText("" if value is None else str(value))
            ed.setToolTip(f"Template value this model expects when the client asks for effort {ekey}.")

            def _commit(e=ed, pth=path):
                patch_settings(pth, e.text().strip())
            ed.editingFinished.connect(_commit)
            rl.addWidget(ed, 1)

            rm = QPushButton("Remove")
            rm.setProperty("class", "danger")
            rm.setMaximumWidth(90)
            if is_std:
                rm.setEnabled(False)
                rm.setToolTip("Standard Claude Code effort key - cannot be deleted. Clear the value to emit nothing.")
            else:
                def _remove(_c=False, k=ekey):
                    ans = QMessageBox.question(content, "Remove", f"Delete effort key {k}?")
                    if ans != QMessageBox.StandardButton.Yes:
                        return
                    remove_path(f"{rep}.map.{k}")
                    _refresh_model_effort_map()
                rm.clicked.connect(_remove)
            rl.addWidget(rm)
            return row

        _EFF_ORDER = {k: i for i, k in enumerate(_STD_EFFORT_KEYS_M)}

        def _refresh_model_effort_map() -> None:
            while _eff_rows_layout.count():
                it = _eff_rows_layout.takeAt(0)
                w = it.widget()
                if w is not None:
                    w.deleteLater()
            emap = get_path(read_settings(), f"{rep}.map", {}) or {}
            if not isinstance(emap, dict) or not emap:
                lbl = QLabel("No effort keys - add one below.")
                lbl.setStyleSheet(f"color: {FG_MUTE}; font-size: 11.5px; padding: 6px;")
                _eff_rows_layout.addWidget(lbl)
                return

            def _sk(k: str):
                kl = k.lower()
                return (0, _EFF_ORDER[kl]) if kl in _EFF_ORDER else (1, kl)
            for k in sorted(emap.keys(), key=_sk):
                _eff_rows_layout.addWidget(_build_model_effort_row(k, emap.get(k)))

        def _on_add_effort_key() -> None:
            k = (_eff_add_key.text() or "").strip()
            if not k:
                return
            if not re.match(r"^[A-Za-z0-9_-]+$", k):
                QMessageBox.warning(content, "Invalid Key", "Use letters, digits, underscore, or dash only.")
                return
            cur = get_path(read_settings(), f"{rep}.map", {}) or {}
            if k in cur:
                QMessageBox.warning(content, "Exists", f"{k} already exists.")
                return
            patch_settings(f"{rep}.map.{k}", "")
            _eff_add_key.clear()
            _refresh_model_effort_map()

        _eff_add_btn.clicked.connect(_on_add_effort_key)
        _refresh_model_effort_map()

        _sl = _rs_kw
        _sl.addWidget(_kv_row(f"{ip}.chat_template_kwargs",
            "Proxy kwargs (per request)",
            "Merged into every request's chat_template_kwargs. Values are "
            "JSON-parsed -- anything the model's jinja template reads." "\n\n"
            "Prefer the dedicated controls where they exist: Thinking for "
            "enable_thinking, Reasoning effort for reasoning_effort, and Preserve "
            "Reasoning (Server flags above) for preserve_thinking -- that last one is "
            "layer 2 of the prior-reasoning chain, overridden by both the "
            "--reasoning-preserve flag and Drop Prior-Turn Thinking (llama.cpp → Sampling Defaults).",
            typed=True))
        yield

        _sl = _sec("TeleLab Weights & Artifacts",
                    "Single selector for LoRA stacks, Control Vectors (.cvec.gguf), and patched/tuned GGUFs "
                    "authored in TeleLab (/lab) — zero duplicate editors.", adv=True)
        yield

        def _telelab_stack_selector(stack_path: str) -> QWidget:
            import webbrowser
            from llamacpp import telelab_catalog
            wrap = QWidget()
            wl = QVBoxLayout(wrap)
            wl.setContentsMargins(0, 0, 0, 0)
            wl.setSpacing(6)
            top = QHBoxLayout()
            top.setContentsMargins(0, 0, 0, 0)
            top.setSpacing(6)
            cb = QComboBox()
            cb.setMinimumWidth(320)
            cb.setMaximumWidth(520)
            ref_btn = QPushButton("↻ Refresh")
            lab_btn = QPushButton("Open TeleLab")
            lab_btn.setProperty("accent", True)
            desc_lbl = QLabel()
            desc_lbl.setWordWrap(True)
            desc_lbl.setStyleSheet(f"color: {FG_MUTE}; font-size: 11px;")

            def _populate(cur_val: str) -> None:
                cb.blockSignals(True)
                try:
                    cb.clear()
                    choices = telelab_catalog.list_tray_choices()
                    found = False
                    for disp, val in choices:
                        cb.addItem(disp, val)
                        if val == cur_val:
                            found = True
                    if cur_val and not found:
                        cb.addItem(f"(Missing in catalog: {cur_val})", cur_val)
                    idx = cb.findData(cur_val)
                    cb.setCurrentIndex(idx if idx >= 0 else 0)
                    desc_lbl.setText(telelab_catalog.describe_selection(cur_val))
                finally:
                    cb.blockSignals(False)

            cur0 = str(get_path(read_settings(), stack_path, "") or "")
            _populate(cur0)

            def _on_pick(i: int) -> None:
                val = str(cb.itemData(i) or "")
                patch_settings(stack_path, val)
                # Keep one source of truth: clear legacy manual LoRA/ControlVector keys on this model.
                for legacy_k in ("lora", "lora_scale", "control_vector",
                                 "control_vector_scaled", "control_vector_layer_range"):
                    remove_path(f"{p}.{legacy_k}")
                desc_lbl.setText(telelab_catalog.describe_selection(val))

            cb.currentIndexChanged.connect(_on_pick)
            ref_btn.clicked.connect(lambda: _populate(str(get_path(read_settings(), stack_path, "") or "")))

            def _open_lab() -> None:
                s = read_settings()
                host = get_path(s, "proxy.host", "127.0.0.1")
                if host == "0.0.0.0":
                    host = "127.0.0.1"
                port = int(get_path(s, "proxy.port", 1235) or 1235)
                webbrowser.open(f"http://{host}:{port}/lab")

            lab_btn.clicked.connect(_open_lab)
            _follow_setting(stack_path, wrap, lambda v: _populate(str(v or "")))
            top.addWidget(cb, 0, Qt.AlignmentFlag.AlignVCenter)
            top.addWidget(ref_btn, 0, Qt.AlignmentFlag.AlignVCenter)
            top.addWidget(lab_btn, 0, Qt.AlignmentFlag.AlignVCenter)
            top.addStretch(1)
            wl.addLayout(top)
            wl.addWidget(desc_lbl)
            return _row(row_label("TeleLab Stack / Weights",
                                  "Select a saved multi-LoRA stack, Control Vector (.cvec.gguf), standalone LoRA, "
                                  "or exported GGUF built in TeleLab (/lab).",
                                  stack_path), wrap)

        _sl.addWidget(_telelab_stack_selector(f"{p}.telelab_stack"))
        yield
        _sl.addWidget(_dependent(
            _toggle_row(f"{p}.lora_init_without_apply", "Load LoRA Unapplied",
                        "--lora-init-without-apply: load stack/LoRA adapters but do not apply them; scale them later through POST /lora-adapters."),
            [f"{p}.telelab_stack", f"{p}.lora"],
            lambda st, l: bool(str(st or "").strip()) or bool(str(l or "").strip())))
        yield

        _sl = _sec("Grammar",
                    "--grammar / --grammar-file — this model's default GBNF (server flag). A grammar "
                    "or schema sent with a request overrides it — including the global "
                    "llama.cpp → Advanced → Structured Output while that is enabled.", adv=True)
        yield
        _sl.addWidget(_code_row(f"{p}.grammar",       "GBNF Grammar (inline)",
                                         "(empty)",
                                         "--grammar: inline GBNF for constrained decoding.",
                                         height=180, highlighter=_GbnfHighlighter))
        yield
        _sl.addWidget(_line_row(f"{p}.grammar_file",  "Grammar File",
                                         "/path/to/grammar.gbnf",
                                         "--grammar-file: load GBNF from disk."))
        yield

        _sl = _sec("Advanced Placement",
                    "--override-* / --device — tensor and KV placement overrides", adv=True)
        yield
        _sl.addWidget(_enum_row(f"{p}.split_mode", "Split Mode",
                                [("Layer (default)", "layer"),
                                 ("Row",             "row"),
                                 ("Tensor (EXPERIMENTAL)", "tensor"),
                                 ("None",            "none")],
                                "--split-mode: how layers are sharded across GPUs."))
        yield
        _sl.addWidget(_number_row(f"{p}.main_gpu", "Main GPU", 0, 16, 1, 0, "",
                                  "--main-gpu: index of the primary CUDA/ROCm device."))
        yield
        _sl.addWidget(_line_row(f"{p}.tensor_split", "Tensor Split",
                                "e.g. 0.5,0.5",
                                "--tensor-split: comma-separated weights for multi-GPU split."))
        yield
        _sl.addWidget(_line_row(f"{p}.override_tensor", "Override Tensor",
                                         "blk\\.[0-9]+\\.ffn_.*=CPU",
                                         "--override-tensor: per-tensor buffer placement. Pattern=buffer (regex), comma-separated. "
                                         "Common use: pin specific layer weights to CPU/GPU."))
        yield
        _sl.addWidget(_line_row(f"{p}.shard", "Extra Model Files",
                                "D:/.models/35B/engram-Q8_0.gguf",
                                "--shard (alias --ple): extra GGUF files of this model, comma separated, any drive. "
                                "Qwen4: the per-layer n-gram table at another precision; the model's own table file "
                                "(-00002-of-00002) may then be missing."))
        yield
        _sl.addWidget(_dependent(_enum_row(f"{p}.lazy_mode", "Large Table Reading",
                                [("Auto (default)", "auto"),
                                 ("On demand from disk", "on"),
                                 ("Keep in RAM", "off")],
                                "--lazy-mode: tensors such as Qwen4's per-layer n-gram table (10+ GiB). Auto / On read "
                                "their rows from disk when needed (needs an mmap load mode); Keep in RAM loads them whole: "
                                "more RAM, no disk reads while generating. Set by Model Load -> N-gram Table when that has a choice."),
                                [f"{p}.table_memory"], lambda v: not v))
        yield
        _sl.addWidget(_toggle_row(f"{p}.core_layer_protect", "Protect Core MoE Layers",
                                  "--override-tensor: Pin core/recurrent MoE layers on GPU and offload boundary layer experts to CPU "
                                  "to prevent Windows WDDM VRAM spillover without throughput collapse."))
        yield
        _sl.addWidget(_toggle_row(f"{p}.backend_sampling", "GPU Backend Sampling (-bs)",
                                  "-bs, --backend-sampling: evaluate token argmax sampling on the GPU, avoiding copying ~0.8 MB of logits over PCIe every decode step."))
        yield
        _sl.addWidget(_line_row(f"{p}.override_kv", "Override KV",
                                         "tokenizer.ggml.add_bos_token=bool:false",
                                         "--override-kv: override GGUF metadata at load. Format KEY=TYPE:VALUE, comma-separated."))
        yield

        _sl = _sec("Environment",
                    "llamacpp.models.<m>.env — variables for this model's llama-server; merges with and overrides global Environment", adv=True)
        yield
        _sl.addWidget(_kv_row(f"{p}.env", "Environment Variables",
                              "This model only; merged over the global ones (llama.cpp → Server) and wins. " + _ENV_HELP,
                              key_placeholder="NAME", value_placeholder="value", suggestions=_ENV_SUGGEST))
        yield

        _sl = _sec("Extra CLI Args",
                    "llamacpp.models.<m>.extra_args — raw flags appended to the spawn argv", adv=True)
        yield
        _sl.addWidget(_pair_list_row(f"{p}.extra_args", "Extra Args",
            'Per-model escape hatch — one [flag, value] pair per row. '
            'The global llamacpp.extra_args (llama.cpp → Server) is appended after these, '
            'so for a flag set in both the global one usually wins.'))
        yield

        _sl = _rs_srv       # --reasoning*: server-side reasoning flags for this model
        _sl.addWidget(_enum_row_strs(f"{p}.reasoning", "Reasoning",
                                              [("(server default — auto)", ""),
                                               ("on",   "on"),
                                               ("off",  "off"),
                                               ("auto", "auto")],
                                              "--reasoning: master toggle for thinking. 'auto' detects from template."))
        yield
        # Budgets are meaningless once thinking is forced off.
        _reason_not_off = lambda r: str(r or "").strip().lower() != "off"
        _sl.addWidget(_dependent(
            _number_row(f"{p}.reasoning_budget",        "Reasoning Budget",   -1, 1048576, 256, 0, "tok",
                         "--reasoning-budget. -1 = unlimited, 0 = disable thinking. Per-model server "
                         "flag: while it is emitted, the per-request token budget from the global "
                         "llama.cpp → Reasoning Effort Map is not honoured."),
            [f"{p}.reasoning"], _reason_not_off))
        yield
        _sl.addWidget(_dependent(
            _number_row(f"{p}.reasoning_budget_message","Reasoning Budget (per message)", -1, 1048576, 256, 0, "tok",
                         "--reasoning-budget-message. Per-turn cap."),
            [f"{p}.reasoning"], _reason_not_off))
        yield
        # Same --reasoning gate as the budget rows above.
        _sl.addWidget(_dependent(
            _enum_row_strs(f"{p}.reasoning_format", "Reasoning Format",
                                              [("(model default)", ""),
                                               ("none — keep <think> inline", "none"),
                                               ("deepseek — split into reasoning_content", "deepseek"),
                                               ("deepseek-legacy — both", "deepseek-legacy"),
                                               ("auto", "auto")],
                                              "--reasoning-format: how the server tags think blocks. "
                                              "The proxy reads both shapes — inline <think> and a separate "
                                              "reasoning_content field — so this is free to set."),
            [f"{p}.reasoning"], _reason_not_off))
        yield
        _sl.addWidget(_dependent(
            _enum_row_strs(f"{p}.reasoning_effort", "Reasoning Effort (server)",
                                              [("(server default)", ""), ("default", "default"),
                                               ("minimal", "minimal"), ("low", "low"), ("medium", "medium"),
                                               ("high", "high"), ("xhigh", "xhigh"), ("max", "max")],
                                              "--reasoning-effort: effort level given to the chat template when a request "
                                              "carries none; 'default' keeps the template's own. Requests through the proxy get "
                                              "their level from the Reasoning Effort Map / per-model Reasoning Effort instead."),
            [f"{p}.reasoning"], _reason_not_off))
        yield
        # Layer 1 of the prior-reasoning chain (drop_prior_thinking, Sampling
        # Defaults matrix) strips the content before llama.cpp ever sees it, so
        # while it is in force this switch has nothing to preserve -- grey it.
        def _drop_prior_effective(*_a) -> bool:
            from tray.qt_sampling_matrix import effective as _sm_eff
            return bool(_sm_eff(read_settings(), key, "drop_prior_thinking")[0])
        _sl.addWidget(_dependent(
            _toggle_row(f"{p}.reasoning_preserve", "Preserve Reasoning",
                "--reasoning-preserve: keep the reasoning trace across the whole "
                "history, not just the last assistant message. It drives the "
                "template's preserve_thinking variable, so prefer it over setting "
                "that kwarg by hand." "\n\n" "Needs Drop Prior-Turn Thinking OFF "
                "— otherwise nothing is left to keep."),
            [f"{p}.reasoning", f"{ip}.drop_prior_thinking", f"{p}.drop_prior_thinking",
             "llamacpp.inference.drop_prior_thinking"],
            lambda r, *_d: _reason_not_off(r) and not _drop_prior_effective()))
        yield
        form_layout.addWidget(_adv_box)

    def _refresh_picker(preserve_key: str | None = None):
        picker.blockSignals(True)
        picker.clear()
        models = list(get_path(read_settings(), "llamacpp.models", {}) or {})
        for m in models:
            picker.addItem(m, m)
        if preserve_key and preserve_key in models:
            picker.setCurrentIndex(models.index(preserve_key))
        picker.blockSignals(False)
        default_lbl.setText(f"default: {get_path(read_settings(), 'llamacpp.default_model', '—') or '—'}")
        if picker.count():
            _start_form(picker.currentData() or picker.itemData(0))
        else:
            _cancel_form()
            _clear_form()

    # The per-model form is ~150 rows: built in slices (qt_bg.drive), and a
    # model picked while one is still building cancels the old one.
    _form_drive: list = [None]

    def _cancel_form() -> None:
        if _form_drive[0] is not None:
            _form_drive[0].cancel()
            _form_drive[0] = None

    def _start_form(key: str) -> None:
        _cancel_form()
        _form_drive[0] = drive(_build_form(key), owner=form_host)

    def _on_pick(_i: int):
        key = picker.currentData()
        if key:
            _start_form(key)

    def _on_add():
        import copy
        name, ok = QInputDialog.getText(content, "Add Model", "Model key (e.g. qwen3.8-27b):")
        if not ok:
            return
        name = name.strip()
        valid, err = _valid_model_name(name)
        if not valid:
            QMessageBox.warning(content, "Invalid Name", err)
            return
        existing = get_path(read_settings(), "llamacpp.models", {}) or {}
        if name in existing:
            QMessageBox.warning(content, "Exists", f"Model '{name}' already exists.")
            return
        # deepcopy so nested dicts are never shared with _MODEL_DEFAULTS
        ename = name.replace(".", r"\.")
        patch_settings(f"llamacpp.models.{ename}", copy.deepcopy(_MODEL_DEFAULTS))
        _refresh_picker(preserve_key=name)

    def _on_rename():
        import copy
        key = picker.currentData()
        if not key:
            return
        new_name, ok = QInputDialog.getText(content, "Rename Model", "New model name / key (e.g. qwen3.8-27b):", text=key)
        if not ok:
            return
        new_name = new_name.strip()
        if not new_name or new_name == key:
            return
        valid, err = _valid_model_name(new_name)
        if not valid:
            QMessageBox.warning(content, "Invalid Name", err)
            return
        raw_settings = read_settings()
        existing = get_path(raw_settings, "llamacpp.models", {}) or {}
        if new_name in existing:
            QMessageBox.warning(content, "Exists", f"Model '{new_name}' already exists.")
            return

        ek_old = key.replace(".", r"\.")
        ek_new = new_name.replace(".", r"\.")
        model_data = get_path(raw_settings, f"llamacpp.models.{ek_old}", {}) or {}

        patch_settings(f"llamacpp.models.{ek_new}", copy.deepcopy(model_data))
        remove_path(f"llamacpp.models.{ek_old}")

        if get_path(read_settings(), "llamacpp.default_model") == key:
            patch_settings("llamacpp.default_model", new_name)

        _refresh_picker(preserve_key=new_name)

    def _on_remove():
        key = picker.currentData()
        if not key:
            return
        if QMessageBox.question(content, "Remove", f"Delete model '{key}'?") != QMessageBox.StandardButton.Yes:
            return
        ek = key.replace(".", r"\.")
        remove_path(f"llamacpp.models.{ek}")
        # If default pointed at it, clear default
        if get_path(read_settings(), "llamacpp.default_model") == key:
            patch_settings("llamacpp.default_model", "")
        _refresh_picker()

    def _on_set_default():
        key = picker.currentData()
        if key:
            patch_settings("llamacpp.default_model", key)
            default_lbl.setText(f"default: {key}")

    picker.currentIndexChanged.connect(_on_pick)
    add_btn.clicked.connect(_on_add)
    rename_btn.clicked.connect(_on_rename)
    remove_btn.clicked.connect(_on_remove)
    set_default_btn.clicked.connect(_on_set_default)

    _refresh_picker()
    return scroll


# ══════════════════════════════════════════════════════════════════════
# Tools (tools.*) — CLI & computer tool entries with add/remove
# ══════════════════════════════════════════════════════════════════════

_TOOL_DEFAULTS_CLI: dict[str, Any] = {
    "name": "",
    "icon": "🔧",
    "startup_cmd": [],
    "flags": [],
    "env": {},
    "session": {"resume_id": ""},
}


def _debounced_commit(te, commit_fn, delay_ms: int = 500):
    """Attach a QTimer so we patch settings only when typing pauses.

    Also exposes `te._commit_now()` so `_flush_pending(container)` can force
    any in-flight debounced edits to persist before the form is rebuilt /
    the widget destroyed (e.g. on picker change)."""
    timer = QTimer(te)
    timer.setSingleShot(True)
    timer.setInterval(delay_ms)
    timer.timeout.connect(commit_fn)
    te.textChanged.connect(lambda: timer.start())
    def _commit_now():
        if timer.isActive():
            timer.stop()
            try:
                commit_fn()
            except Exception:
                pass
    te._commit_now = _commit_now  # type: ignore[attr-defined]


def _flush_pending(container) -> None:
    """Fire any pending debounced commits attached to QPlainTextEdit descendants."""
    from PySide6.QtWidgets import QPlainTextEdit
    for te in container.findChildren(QPlainTextEdit):
        fn = getattr(te, "_commit_now", None)
        if callable(fn):
            fn()


_MODEL_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _valid_model_name(name: str) -> tuple[bool, str]:
    """Validate model registry keys (e.g. 'qwen3.8-27b', 'qwen3.6-35b')."""
    if not name:
        return False, "Model name cannot be empty."
    if not _MODEL_KEY_RE.match(name):
        return False, ("Use letters, digits, '.', '_' or '-' only (must start with a letter or digit, "
                       "max 64 chars). Colons, slashes, and spaces are not allowed.")
    return True, ""


_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")


def _valid_key(name: str) -> tuple[bool, str]:
    """Reject keys containing ':', '.', whitespace, or JSON-hostile chars.
    Session keys follow `backend:name`; colons / dots would corrupt routing."""
    if not name:
        return False, "Name cannot be empty."
    if not _KEY_RE.match(name):
        return False, ("Use letters, digits, '_' or '-' only (must start with a letter, "
                       "max 64 chars). Colons, dots, and spaces are not allowed.")
    return True, ""


def _list_row(path: str, label: str, help_text: str = "",
              placeholder: str = "value") -> QWidget:
    """Structured list-of-strings editor (one row per entry, add/remove)."""
    return _build_array_row(path, label, help_text, placeholder, int_only=False)


def _build_array_row(path: str, label: str, help_text: str,
                      placeholder: str, *, int_only: bool) -> QWidget:
    from tray.qt_theme import BG_ELEV as _BG_ELEV
    from PySide6.QtGui import QIntValidator

    host = QWidget()
    hl = QVBoxLayout(host)
    hl.setContentsMargins(0, 0, 0, 0)
    hl.setSpacing(6)

    rows_host = QWidget()
    rows_layout = QVBoxLayout(rows_host)
    rows_layout.setContentsMargins(0, 0, 0, 0)
    rows_layout.setSpacing(6)
    hl.addWidget(rows_host)

    add_w = QWidget()
    add_l = QHBoxLayout(add_w)
    add_l.setContentsMargins(0, 0, 0, 0)
    add_l.setSpacing(6)
    add_btn = QPushButton("+ Add")
    add_btn.setProperty("class", "primary")
    add_btn.setMaximumWidth(110)
    add_l.addWidget(add_btn)
    add_l.addStretch(1)
    hl.addWidget(add_w)
    hl.addStretch(1)

    entries: list[tuple[QLineEdit, QWidget]] = []

    def _commit() -> None:
        if int_only:
            out_i: list[int] = []
            for edit, _w in entries:
                s = edit.text().strip()
                if not s:
                    continue
                try:
                    out_i.append(int(s))
                except ValueError:
                    continue
            patch_settings(path, out_i)
        else:
            out_s = [edit.text() for edit, _w in entries if edit.text().strip() != ""]
            patch_settings(path, out_s)

    def _build_row(value: str = "") -> QWidget:
        row = QFrame()
        # an id selector: a plain QFrame rule would also box any QLabel in the row (QLabel is a QFrame)
        row.setObjectName("editRow")
        row.setStyleSheet(
            f"QFrame#editRow {{ background: {_BG_ELEV}; border: 1px solid {BORDER};"
            f" border-radius: 6px; }}"
        )
        row.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        rl = QHBoxLayout(row)
        rl.setContentsMargins(8, 6, 8, 6)
        rl.setSpacing(6)

        edit = QLineEdit(); edit.setText(value)
        edit.setPlaceholderText(placeholder)
        if int_only:
            edit.setValidator(QIntValidator())
        rm_btn = QPushButton("✕")
        rm_btn.setFlat(True)
        rm_btn.setFixedWidth(28)
        rm_btn.setStyleSheet(
            f"QPushButton {{ color: {FG_DIM}; border: none; background: transparent; }}"
            f" QPushButton:hover {{ color: #dc9089; }}"
        )
        rl.addWidget(edit, 1)
        rl.addWidget(rm_btn)

        entry = (edit, row)
        entries.append(entry)
        edit.editingFinished.connect(_commit)

        def _remove():
            try:
                entries.remove(entry)
            except ValueError:
                pass
            row.setParent(None)
            row.deleteLater()
            _commit()
        rm_btn.clicked.connect(_remove)

        rows_layout.addWidget(row)
        return row

    cur = get_path(read_settings(), path, []) or []
    if isinstance(cur, list):
        for item in cur:
            s = str(item)
            if int_only:
                try:
                    int(s)
                except ValueError:
                    continue
            _build_row(s)

    def _on_add():
        row = _build_row("")
        try:
            row.findChild(QLineEdit).setFocus()
        except Exception:
            pass
    add_btn.clicked.connect(_on_add)

    return _row(row_label(label, help_text, path), host)


def _kv_row(path: str, label: str, help_text: str = "",
            typed: bool = False,
            key_placeholder: str = "KEY",
            value_placeholder: str = "value",
            show_equals: bool = True,
            suggestions: dict[str, str] | None = None) -> QWidget:
    """Structured key→value dict editor (one row per pair). suggestions: name -> what it does
    (key-field completion; the list is the editor's tooltip).

    typed=True: values go through JSON parsing — so `enable_thinking=false`
    becomes {"enable_thinking": false} (bool), `budget=4096` becomes int,
    `voice=alloy` stays string. Needed for places like chat_template_kwargs
    where downstream jinja templates distinguish `false` from `"false"`."""
    import json as _json
    from tray.qt_theme import BG_ELEV as _BG_ELEV

    host = QWidget()
    if suggestions:
        host.setToolTip(chr(10).join(f"{k}={v}" for k, v in suggestions.items()))
    hl = QVBoxLayout(host)
    hl.setContentsMargins(0, 0, 0, 0)
    hl.setSpacing(6)

    rows_host = QWidget()
    rows_layout = QVBoxLayout(rows_host)
    rows_layout.setContentsMargins(0, 0, 0, 0)
    rows_layout.setSpacing(6)
    hl.addWidget(rows_host)

    add_w = QWidget()
    add_l = QHBoxLayout(add_w)
    add_l.setContentsMargins(0, 0, 0, 0)
    add_l.setSpacing(6)
    add_btn = QPushButton("+ Add")
    add_btn.setProperty("class", "primary")
    add_btn.setMaximumWidth(110)
    add_l.addWidget(add_btn)
    add_l.addStretch(1)
    hl.addWidget(add_w)
    hl.addStretch(1)

    pairs: list[tuple[QLineEdit, QLineEdit, QWidget]] = []

    def _stringify(v: Any) -> str:
        if typed and not isinstance(v, str):
            try:
                return _json.dumps(v)
            except Exception:
                return str(v)
        return str(v)

    def _parse(v: str) -> Any:
        if not typed:
            return v
        s = v.strip()
        try:
            return _json.loads(s)
        except Exception:
            return v

    def _commit() -> None:
        out: dict[str, Any] = {}
        for k_edit, v_edit, _w in pairs:
            k = k_edit.text().strip()
            if not k:
                continue
            out[k] = _parse(v_edit.text())
        patch_settings(path, out)

    def _build_row(k: str = "", v: str = "") -> QWidget:
        row = QFrame()
        # an id selector: a plain QFrame rule would also box any QLabel in the row (QLabel is a QFrame)
        row.setObjectName("editRow")
        row.setStyleSheet(
            f"QFrame#editRow {{ background: {_BG_ELEV}; border: 1px solid {BORDER};"
            f" border-radius: 6px; }}"
        )
        row.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        rl = QHBoxLayout(row)
        rl.setContentsMargins(8, 6, 8, 6)
        rl.setSpacing(6)

        k_edit = QLineEdit(); k_edit.setText(k)
        k_edit.setPlaceholderText(key_placeholder)
        k_edit.setMinimumWidth(230)   # long names such as GGML_OP_OFFLOAD_MIN_BATCH
        if suggestions:
            from PySide6.QtWidgets import QCompleter
            comp = QCompleter(sorted(suggestions), k_edit)
            comp.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
            comp.setFilterMode(Qt.MatchFlag.MatchContains)
            k_edit.setCompleter(comp)
        k_edit.setToolTip(k)
        k_edit.textChanged.connect(k_edit.setToolTip)
        v_edit = QLineEdit(); v_edit.setText(v)
        v_edit.setPlaceholderText(value_placeholder)
        rm_btn = QPushButton("✕")
        rm_btn.setFlat(True)
        rm_btn.setFixedWidth(28)
        rm_btn.setStyleSheet(
            f"QPushButton {{ color: {FG_DIM}; border: none; background: transparent; }}"
            f" QPushButton:hover {{ color: #dc9089; }}"
        )

        rl.addWidget(k_edit)
        if show_equals:
            eq = QLabel("="); eq.setStyleSheet(f"color: {FG_DIM}; padding: 0 2px;")
            rl.addWidget(eq)
        rl.addWidget(v_edit, 1)
        rl.addWidget(rm_btn)

        entry: tuple[QLineEdit, QLineEdit, QWidget] = (k_edit, v_edit, row)
        pairs.append(entry)

        def _on_key_finished():
            # If user pasted NAME=VALUE into key box, auto-split
            text = k_edit.text()
            if "=" in text:
                k_part, _, v_part = text.partition("=")
                if k_part.strip() and not v_edit.text():
                    k_edit.setText(k_part.strip())
                    v_edit.setText(v_part.strip())
            _commit()

        k_edit.editingFinished.connect(_on_key_finished)
        v_edit.editingFinished.connect(_commit)

        def _remove():
            try:
                pairs.remove(entry)
            except ValueError:
                pass
            row.setParent(None)
            row.deleteLater()
            _commit()
        rm_btn.clicked.connect(_remove)

        rows_layout.addWidget(row)
        return row

    cur = get_path(read_settings(), path, {}) or {}
    if isinstance(cur, str):
        from llamacpp.config import parse_env_text
        cur = parse_env_text(cur, path)
    elif isinstance(cur, list):
        parsed: dict[str, str] = {}
        for item in cur:
            if isinstance(item, (list, tuple)) and item:
                parsed[str(item[0])] = str(item[1]) if len(item) > 1 else ""
            elif isinstance(item, str) and "=" in item:
                kp, _, vp = item.partition("=")
                parsed[kp.strip()] = vp.strip()
        cur = parsed
    if isinstance(cur, dict):
        for k, v in cur.items():
            _build_row(str(k), _stringify(v))

    def _on_add():
        row = _build_row("", "")
        # focus the new key field for immediate typing
        try:
            row.findChild(QLineEdit).setFocus()
        except Exception:
            pass
    add_btn.clicked.connect(_on_add)

    return _row(row_label(label, help_text, path), host)


def _json_row(path: str, label: str, default: Any = None,
              height: int = 100, help_text: str = "") -> QWidget:
    """Generic JSON value editor with syntax highlighting + format/error feedback.

    Saves silently on parse error so user can keep typing without losing state."""
    import json as _json
    from PySide6.QtWidgets import QPlainTextEdit
    from PySide6.QtGui import QFont, QFontDatabase

    host = QWidget()
    hl = QVBoxLayout(host)
    hl.setContentsMargins(0, 0, 0, 0)
    hl.setSpacing(4)

    te = QPlainTextEdit()
    te.setFixedHeight(height)
    mono = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
    mono.setPointSize(10)
    te.setFont(mono)
    te.setTabChangesFocus(False)
    cur = get_path(read_settings(), path, default)
    try:
        te.setPlainText(_json.dumps(cur, indent=2, ensure_ascii=False))
    except Exception:
        te.setPlainText("")
    _JsonHighlighter(te.document())
    hl.addWidget(te)

    bar = QWidget()
    bar_l = QHBoxLayout(bar)
    bar_l.setContentsMargins(0, 0, 0, 0)
    bar_l.setSpacing(8)
    fmt_btn = QPushButton("Format")
    fmt_btn.setMaximumWidth(80)
    fmt_btn.setStyleSheet(
        f"QPushButton {{ color: {FG_DIM}; background: transparent;"
        f" border: 1px solid {BORDER}; border-radius: 4px; padding: 2px 8px; font-size: 11px; }}"
        f" QPushButton:hover {{ color: {FG}; }}"
    )
    status = QLabel("")
    status.setStyleSheet(f"color: {FG_MUTE}; font-size: 11px;")
    bar_l.addWidget(fmt_btn)
    bar_l.addWidget(status, 1)
    hl.addWidget(bar)

    def _validate() -> tuple[bool, Any]:
        txt = te.toPlainText().strip()
        if not txt:
            return True, default
        try:
            return True, _json.loads(txt)
        except _json.JSONDecodeError as e:
            status.setText(f"✕ {e.msg} (line {e.lineno}, col {e.colno})")
            status.setStyleSheet("color: #dc9089; font-size: 11px;")
            return False, None

    def _commit():
        ok, val = _validate()
        if not ok:
            return
        # The highlighter's first pass fires textChanged on a freshly opened
        # page; writing the unchanged value back would rewrite settings.json
        # just by viewing it.
        if val == get_path(read_settings(), path, default):
            return
        patch_settings(path, val)
        status.setText("✓ saved")
        status.setStyleSheet(f"color: {OK}; font-size: 11px;")

    def _on_format():
        ok, val = _validate()
        if not ok:
            return
        try:
            te.setPlainText(_json.dumps(val, indent=2, ensure_ascii=False))
            status.setText("✓ formatted")
            status.setStyleSheet(f"color: {OK}; font-size: 11px;")
        except Exception:
            pass
    fmt_btn.clicked.connect(_on_format)

    _debounced_commit(te, _commit, delay_ms=800)
    return _row(row_label(label, help_text, path), host)


class _JsonHighlighter:
    """Lightweight JSON syntax highlighter — strings, numbers, literals, keys."""
    def __init__(self, doc):
        from PySide6.QtGui import QSyntaxHighlighter, QTextCharFormat, QColor, QFont
        from PySide6.QtCore import QRegularExpression as QRE

        def make_fmt(color: str, bold: bool = False):
            f = QTextCharFormat()
            f.setForeground(QColor(color))
            if bold:
                f.setFontWeight(QFont.Weight.Bold)
            return f

        # Order matters — later rules overwrite earlier formatting on overlap.
        rules = [
            # Numbers (won't overlap with strings since they're outside quotes)
            (QRE(r'(?<![A-Za-z_"])-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?\b'),
             make_fmt("#c495d4")),
            # Literals
            (QRE(r'\b(?:true|false|null)\b'), make_fmt("#efb080", bold=True)),
            # String values (any quoted token); applied before keys so keys win.
            (QRE(r'"(?:[^"\\]|\\.)*"'), make_fmt("#a8cc7c")),
            # Keys: a quoted token followed by a colon — overrides the string color
            (QRE(r'"(?:[^"\\]|\\.)*"(?=\s*:)'), make_fmt("#83d6c5", bold=True)),
        ]

        class _Inner(QSyntaxHighlighter):
            def highlightBlock(self, text):
                for pattern, fmt in rules:
                    it = pattern.globalMatch(text)
                    while it.hasNext():
                        m = it.next()
                        self.setFormat(m.capturedStart(), m.capturedLength(), fmt)

        self._inner = _Inner(doc)


def _int_list_row(path: str, label: str, help_text: str = "",
                  placeholder: str = "value") -> QWidget:
    """Structured list-of-ints editor (one row per entry, add/remove)."""
    return _build_array_row(path, label, help_text, placeholder, int_only=True)


def _pair_list_row(path: str, label: str, help_text: str = "",
                    flag_placeholder: str = "--flag",
                    value_placeholder: str = "value (optional)") -> QWidget:
    """Structured editor for `[[flag, value], ...]` style CLI arg lists.

    Rows preserve order; both fields are free-text. A row with empty flag is
    skipped on commit. A row with empty value commits as `[flag]` (single-element
    list — flag-only switch)."""
    from tray.qt_theme import BG_ELEV as _BG_ELEV

    host = QWidget()
    hl = QVBoxLayout(host)
    hl.setContentsMargins(0, 0, 0, 0)
    hl.setSpacing(6)

    rows_host = QWidget()
    rows_layout = QVBoxLayout(rows_host)
    rows_layout.setContentsMargins(0, 0, 0, 0)
    rows_layout.setSpacing(6)
    hl.addWidget(rows_host)

    add_w = QWidget()
    add_l = QHBoxLayout(add_w)
    add_l.setContentsMargins(0, 0, 0, 0)
    add_l.setSpacing(6)
    add_btn = QPushButton("+ Add")
    add_btn.setProperty("class", "primary")
    add_btn.setMaximumWidth(110)
    add_l.addWidget(add_btn)
    add_l.addStretch(1)
    hl.addWidget(add_w)
    hl.addStretch(1)

    pairs: list[tuple[QLineEdit, QLineEdit, QWidget]] = []

    def _commit() -> None:
        out: list[list[str]] = []
        for f_edit, v_edit, _w in pairs:
            f = f_edit.text().strip()
            if not f:
                continue
            v = v_edit.text()
            out.append([f, v] if v != "" else [f])
        patch_settings(path, out)

    def _build_row(flag: str = "", value: str = "") -> QWidget:
        row = QFrame()
        # an id selector: a plain QFrame rule would also box any QLabel in the row (QLabel is a QFrame)
        row.setObjectName("editRow")
        row.setStyleSheet(
            f"QFrame#editRow {{ background: {_BG_ELEV}; border: 1px solid {BORDER};"
            f" border-radius: 6px; }}"
        )
        row.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        rl = QHBoxLayout(row)
        rl.setContentsMargins(8, 6, 8, 6)
        rl.setSpacing(6)

        f_edit = QLineEdit(); f_edit.setText(flag)
        f_edit.setPlaceholderText(flag_placeholder)
        f_edit.setMinimumWidth(160)
        v_edit = QLineEdit(); v_edit.setText(value)
        v_edit.setPlaceholderText(value_placeholder)
        rm_btn = QPushButton("✕")
        rm_btn.setFlat(True)
        rm_btn.setFixedWidth(28)
        rm_btn.setStyleSheet(
            f"QPushButton {{ color: {FG_DIM}; border: none; background: transparent; }}"
            f" QPushButton:hover {{ color: #dc9089; }}"
        )
        rl.addWidget(f_edit)
        rl.addWidget(v_edit, 1)
        rl.addWidget(rm_btn)

        entry = (f_edit, v_edit, row)
        pairs.append(entry)
        f_edit.editingFinished.connect(_commit)
        v_edit.editingFinished.connect(_commit)

        def _remove():
            try:
                pairs.remove(entry)
            except ValueError:
                pass
            row.setParent(None)
            row.deleteLater()
            _commit()
        rm_btn.clicked.connect(_remove)

        rows_layout.addWidget(row)
        return row

    cur = get_path(read_settings(), path, []) or []
    if isinstance(cur, list):
        for item in cur:
            if isinstance(item, list) and item:
                f = str(item[0])
                v = str(item[1]) if len(item) > 1 else ""
                _build_row(f, v)
            elif isinstance(item, str) and item:
                _build_row(item, "")

    def _on_add():
        row = _build_row("", "")
        try:
            row.findChild(QLineEdit).setFocus()
        except Exception:
            pass
    add_btn.clicked.connect(_on_add)

    return _row(row_label(label, help_text, path), host)


def _password_row(path: str, label: str, placeholder: str = "",
                  help_text: str = "") -> QWidget:
    """String row with masked input — used for tokens / API keys."""
    le = QLineEdit()
    le.setPlaceholderText(placeholder)
    le.setEchoMode(QLineEdit.EchoMode.Password)
    le.setText(str(get_path(read_settings(), path, "") or ""))
    le.editingFinished.connect(lambda: patch_settings(path, le.text()))
    return _row(row_label(label, help_text, path), le)


def _tools(window) -> QWidget:
    from PySide6.QtWidgets import QInputDialog, QMessageBox

    scroll, content, layout = _page()
    card, body = _card("Tools", "tools.* — CLI tools + computer control entries")

    # ── Picker row ───────────────────────────────────────────────────
    top = QHBoxLayout(); top.setSpacing(8)
    picker = QComboBox(); picker.setMinimumWidth(240)
    add_btn = QPushButton("+ Add CLI Tool"); add_btn.setProperty("class", "primary")
    remove_btn = QPushButton("Remove"); remove_btn.setProperty("class", "danger")
    top.addWidget(picker); top.addStretch(1); top.addWidget(add_btn); top.addWidget(remove_btn)
    body.addLayout(top)

    form_host = QWidget()
    form_layout = QVBoxLayout(form_host)
    form_layout.setContentsMargins(0, 4, 0, 0)
    form_layout.setSpacing(10)
    body.addWidget(form_host)
    layout.addWidget(card)
    layout.addStretch(1)

    def _clear_form():
        # Flush pending debounced edits so typing isn't lost on picker change
        _flush_pending(form_host)
        while form_layout.count():
            item = form_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

    def _build_form(key: str):
        _clear_form()
        p = f"tools.{key}"
        data = get_path(read_settings(), p, {}) or {}
        # Robust shape check: computer-control tool has a dict-typed `api` key
        # with the specific `format` sub-key and NO `startup_cmd` (a future
        # CLI tool with its own `api` block would still have startup_cmd).
        api = data.get("api") if isinstance(data, dict) else None
        is_computer = (
            isinstance(api, dict)
            and "format" in api
            and not data.get("startup_cmd")
        )

        form_layout.addWidget(_section_header("Identity"))
        form_layout.addWidget(_line_row(f"{p}.name", "Display Name", "My Tool"))
        form_layout.addWidget(_line_row(f"{p}.icon", "Icon (emoji)", "🔧"))

        if is_computer and key == "computer":
            # /new computer — the vision-LLM loop (was its own Computer page).
            form_layout.addWidget(_section_header("LLM Endpoint"))
            form_layout.addWidget(_enum_row(f"{p}.api.format", "API Format",
                                            [("OpenAI", "openai"),
                                             ("Anthropic", "anthropic"),
                                             ("Claude Code CLI", "claude-code")]))
            form_layout.addWidget(_line_row(f"{p}.api.base_url", "Base URL",
                                            "http://localhost:1235/v1",
                                            "Vision-capable LLM endpoint. Local proxy: http://localhost:1235/v1"))
            form_layout.addWidget(_password_row(f"{p}.api.api_key", "API Key",
                                                "leave empty for local",
                                                "OPENAI_API_KEY / ANTHROPIC_API_KEY / Bearer token."))
            form_layout.addWidget(_line_row(f"{p}.api.model", "Model",
                                            "qwen3.6-35b",
                                            "Model name passed in the request. Vision-capable required."))
            form_layout.addWidget(_section_header("Loop"))
            form_layout.addWidget(_number_row(f"{p}.max_history", "Max History", 5, 100, 5, 0,
                                              "", "Rolling conversation window (turns)."))
            form_layout.addWidget(_json_row(f"{p}.system_prompt", "System Prompt",
                                            default="", height=140,
                                            help_text="String — overrides the built-in computer-control prompt. "
                                                      "Empty/null = use default. (JSON-quoted because of escaping.)"))
        elif is_computer:
            # Computer-control shape under another key — no other page edits it.
            form_layout.addWidget(_section_header("API"))
            form_layout.addWidget(_line_row(f"{p}.api.base_url", "Base URL",
                                             "http://localhost:1235/v1"))
            form_layout.addWidget(_line_row(f"{p}.api.api_key",  "API Key", "local"))
            form_layout.addWidget(_line_row(f"{p}.api.model",    "Model", "qwen3.5-35b"))
            form_layout.addWidget(_enum_row_strs(f"{p}.api.format", "Format",
                                                   [("OpenAI", "openai"),
                                                    ("Anthropic", "anthropic"),
                                                    ("Claude Code CLI", "claude-code")]))
            form_layout.addWidget(_section_header("Loop"))
            form_layout.addWidget(_number_row(f"{p}.max_history",      "Max History",       5, 100, 5, 0))
            form_layout.addWidget(_line_row(f"{p}.system_prompt",      "System Prompt",    ""))
        else:
            # CLI shape
            form_layout.addWidget(_section_header("Command"))
            form_layout.addWidget(_list_row(f"{p}.startup_cmd", "Startup Cmd",
                                             "One binary / arg per line. First line = binary.",
                                             "claude"))
            form_layout.addWidget(_list_row(f"{p}.flags",        "Flags",
                                             "Extra CLI flags, one per line.",
                                             "--dangerously-skip-permissions"))
            form_layout.addWidget(_section_header("Environment"))
            form_layout.addWidget(_kv_row(f"{p}.env", "env",
                                           "One KEY=value per line. Applied when spawning this tool."))
            form_layout.addWidget(_section_header("Session"))
            form_layout.addWidget(_line_row(f"{p}.session.resume_id",
                                             "Resume ID",
                                             "Set by the bot — used to reattach to prior runs."))

            form_layout.addWidget(_section_header("Streaming Overrides"))
            form_layout.addWidget(_number_row(f"{p}.streaming.idle_sec",     "PTY Idle Threshold",
                                               0.0, 10.0, 0.1, 1, "s",
                                               "Per-tool override of streaming.idle_sec. 0 = inherit global."))
            form_layout.addWidget(_number_row(f"{p}.streaming.max_wait_sec", "PTY Max Wait",
                                               0.0, 30.0, 0.5, 1, "s",
                                               "Per-tool override of streaming.max_wait_sec. 0 = inherit global."))

    def _refresh_picker(preserve_key: str | None = None):
        picker.blockSignals(True)
        picker.clear()
        for k in list(get_path(read_settings(), "tools", {}) or {}):
            display = k
            ek = k.replace(".", r"\.")
            nm = get_path(read_settings(), f"tools.{ek}.name", "") or humanize(k)
            display = f"{k}  —  {nm}"
            picker.addItem(display, k)
        if preserve_key:
            for i in range(picker.count()):
                if picker.itemData(i) == preserve_key:
                    picker.setCurrentIndex(i); break
        picker.blockSignals(False)
        if picker.count():
            _build_form(picker.currentData() or picker.itemData(0))
        else:
            _clear_form()

    def _on_pick(_i: int):
        key = picker.currentData()
        if key:
            _build_form(key)

    def _on_add():
        import copy
        name, ok = QInputDialog.getText(content, "Add CLI Tool",
                                         "Tool key (letters/digits/hyphens, e.g. powershell):")
        if not ok:
            return
        name = name.strip()
        valid, err = _valid_key(name)
        if not valid:
            QMessageBox.warning(content, "Invalid Name", err)
            return
        existing = get_path(read_settings(), "tools", {}) or {}
        if name in existing:
            QMessageBox.warning(content, "Exists", f"Tool '{name}' already exists.")
            return
        default = copy.deepcopy(_TOOL_DEFAULTS_CLI)
        default["name"] = humanize(name)
        ename = name.replace(".", r"\.")
        patch_settings(f"tools.{ename}", default)
        _refresh_picker(preserve_key=name)

    def _on_remove():
        key = picker.currentData()
        if not key:
            return
        if QMessageBox.question(content, "Remove", f"Delete tool '{key}'?") != QMessageBox.StandardButton.Yes:
            return
        ek = key.replace(".", r"\.")
        remove_path(f"tools.{ek}")
        _refresh_picker()

    picker.currentIndexChanged.connect(_on_pick)
    add_btn.clicked.connect(_on_add)
    remove_btn.clicked.connect(_on_remove)

    _refresh_picker()
    return scroll


def _requests(window) -> QWidget:
    """Live request log viewer with a foldable structured JSON tree."""
    import time as _time
    from PySide6.QtWidgets import (
        QSplitter, QListWidget, QListWidgetItem, QTreeWidget, QTreeWidgetItem,
    )
    from PySide6.QtGui import QColor, QBrush, QFont
    from tray.qt_theme import ACCENT, WARN, ERR, OK, FG_DIM, FG_MUTE, BG_ELEV, BG_CARD

    try:
        from proxy import request_log
    except Exception:
        request_log = None  # type: ignore[assignment]

    scroll, content, layout = _page()
    layout.setContentsMargins(16, 14, 16, 14)
    card, body = _card("Requests", "Live proxy request log · click to inspect")

    # ── Top controls ─────────────────────────────────────────────────
    top = QHBoxLayout(); top.setSpacing(8)
    count_lbl = QLabel("0 requests"); count_lbl.setStyleSheet(f"color: {FG_MUTE}; font-size: 11px;")
    pause_lbl = QLabel("Pause"); pause_lbl.setProperty("class", "toggle_label")
    pause_cb = Toggle()
    clear_btn = QPushButton("Clear"); clear_btn.setProperty("class", "ghost")
    expand_btn = QPushButton("Expand All"); expand_btn.setProperty("class", "ghost")
    collapse_btn = QPushButton("Collapse"); collapse_btn.setProperty("class", "ghost")
    top.addWidget(count_lbl)
    top.addStretch(1)
    top.addWidget(pause_lbl); top.addWidget(pause_cb)
    top.addSpacing(8)
    top.addWidget(expand_btn); top.addWidget(collapse_btn); top.addWidget(clear_btn)
    body.addLayout(top)

    # ── Split: list | tree ───────────────────────────────────────────
    split = QSplitter(Qt.Orientation.Horizontal)
    split.setChildrenCollapsible(False)

    req_list = QListWidget()
    req_list.setStyleSheet(
        f"QListWidget {{ background: {BG_ELEV}; border: 1px solid {BORDER};"
        f" border-radius: 6px; outline: 0; font-family: 'JetBrains Mono', Consolas, monospace;"
        f" font-size: 11px; padding: 4px; }}"
        f"QListWidget::item {{ padding: 5px 8px; border-radius: 3px; margin-bottom: 1px; }}"
        f"QListWidget::item:hover {{ background: {BG_CARD}; }}"
        f"QListWidget::item:selected {{ background: {BG_CARD}; color: {FG}; border-left: 2px solid {ACCENT}; }}"
    )
    req_list.setMinimumWidth(320)

    tree = QTreeWidget()
    tree.setHeaderLabels(["Key", "Value"])
    tree.setAlternatingRowColors(False)
    tree.setStyleSheet(
        f"QTreeWidget {{ background: {BG_ELEV}; border: 1px solid {BORDER};"
        f" border-radius: 6px; font-family: 'JetBrains Mono', Consolas, monospace;"
        f" font-size: 11px; padding: 4px; outline: 0; }}"
        f"QTreeWidget::item {{ padding: 2px 4px; }}"
        f"QTreeWidget::item:hover {{ background: {BG_CARD}; }}"
        f"QTreeWidget::item:selected {{ background: {BG_CARD}; color: {FG}; }}"
        f"QHeaderView {{ background: {BG_CARD}; border: none; }}"
        f"QHeaderView::section {{ background: {BG_CARD}; color: {FG_MUTE};"
        f" padding: 4px 6px; border: none; border-bottom: 1px solid {BORDER};"
        f" font-size: 10px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.06em; }}"
        f"QTreeWidget::branch {{ background: transparent; }}"
    )
    tree.header().resizeSection(0, 260)
    # Long values (full content blocks, web-search result bodies) need
    # horizontal scrolling — header().setStretchLastSection(False) stops
    # Qt from capping the last column at the widget width, and
    # setSectionResizeMode(Interactive) lets values extend beyond the
    # viewport so the tree's own h-scrollbar kicks in.
    from PySide6.QtWidgets import QHeaderView as _QHV
    tree.header().setStretchLastSection(False)
    tree.header().setSectionResizeMode(0, _QHV.ResizeMode.Interactive)
    tree.header().setSectionResizeMode(1, _QHV.ResizeMode.ResizeToContents)
    tree.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
    tree.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
    tree.setTextElideMode(Qt.TextElideMode.ElideNone)

    split.addWidget(req_list)
    split.addWidget(tree)
    split.setStretchFactor(0, 0)
    split.setStretchFactor(1, 1)
    split.setSizes([340, 700])
    body.addWidget(split, 1)

    card.setMinimumHeight(560)
    layout.addWidget(card, 1)

    # ── JSON → QTreeWidgetItem ───────────────────────────────────────
    TYPE_COLORS = {
        "str":   "#a8cc7c",
        "int":   "#b8c4b8",
        "float": "#b8c4b8",
        "bool":  ACCENT,
        "null":  FG_MUTE,
    }

    def _leaf_item(key: str, value: Any) -> QTreeWidgetItem:
        if value is None:
            tname, shown = "null", "null"
        elif isinstance(value, bool):
            tname, shown = "bool", "true" if value else "false"
        elif isinstance(value, int):
            tname, shown = "int", str(value)
        elif isinstance(value, float):
            tname, shown = "float", f"{value:g}"
        elif isinstance(value, str):
            tname = "str"
            shown = value if len(value) < 300 else value[:300] + f"… (+{len(value)-300} chars)"
            shown = f"\"{shown}\""
        else:
            tname, shown = type(value).__name__, repr(value)
        it = QTreeWidgetItem([key, shown])
        it.setForeground(1, QBrush(QColor(TYPE_COLORS.get(tname, FG))))
        it.setForeground(0, QBrush(QColor(ACCENT)))
        return it

    def _populate(parent: QTreeWidgetItem, value: Any) -> None:
        if isinstance(value, dict):
            for k, v in value.items():
                if isinstance(v, (dict, list)):
                    summary = f"{{{len(v)}}}" if isinstance(v, dict) else f"[{len(v)}]"
                    child = QTreeWidgetItem([str(k), summary])
                    child.setForeground(0, QBrush(QColor(ACCENT)))
                    child.setForeground(1, QBrush(QColor(FG_MUTE)))
                    parent.addChild(child)
                    _populate(child, v)
                else:
                    parent.addChild(_leaf_item(str(k), v))
        elif isinstance(value, list):
            for i, v in enumerate(value):
                if isinstance(v, (dict, list)):
                    summary = f"{{{len(v)}}}" if isinstance(v, dict) else f"[{len(v)}]"
                    child = QTreeWidgetItem([f"[{i}]", summary])
                    child.setForeground(0, QBrush(QColor(WARN)))
                    child.setForeground(1, QBrush(QColor(FG_MUTE)))
                    parent.addChild(child)
                    _populate(child, v)
                else:
                    parent.addChild(_leaf_item(f"[{i}]", v))

    def _render(entry: dict[str, Any]) -> None:
        tree.clear()
        root = tree.invisibleRootItem()
        _populate(root, entry)
        # Pre-expand top-level only
        for i in range(root.childCount()):
            root.child(i).setExpanded(i < 3)

    # ── Status color helper ──────────────────────────────────────────
    def _status_color(status: int | None, error: str) -> str:
        if error:
            return ERR
        if status is None:
            return WARN  # in-flight
        if status >= 500:
            return ERR
        if status >= 400:
            return WARN
        if status >= 200:
            return OK
        return FG_MUTE

    # ── Refresh driver ───────────────────────────────────────────────
    state: dict[str, Any] = {"selected_rid": None, "snapshot": []}

    def _fmt_row(e: dict[str, Any]) -> str:
        ts = _time.strftime("%H:%M:%S", _time.localtime(e["started_at"]))
        status = e.get("status")
        status_txt = f"{status}" if status is not None else "…"
        dur = e.get("duration_ms")
        dur_txt = f"{dur}ms" if dur is not None else "—"
        proto = (e.get("inbound_protocol") or "")[:4]
        model = (e.get("client_model") or "")[:28]
        return f"{ts}  {status_txt:>3}  {dur_txt:>6}  {proto:<4}  {model}"

    def refresh():
        if pause_cb.isChecked() or request_log is None:
            return
        snap = request_log.snapshot()
        state["snapshot"] = snap
        count_lbl.setText(f"{len(snap)} requests")

        # Rebuild list only if rids changed (cheap header compare)
        prev_rids = [req_list.item(i).data(Qt.ItemDataRole.UserRole) for i in range(req_list.count())]
        new_rids = [e["rid"] for e in snap]
        if prev_rids != new_rids:
            sel_rid = state.get("selected_rid")
            req_list.blockSignals(True)
            req_list.clear()
            for e in snap:
                item = QListWidgetItem(_fmt_row(e))
                item.setData(Qt.ItemDataRole.UserRole, e["rid"])
                item.setForeground(QBrush(QColor(_status_color(e.get("status"), e.get("error", "")))))
                req_list.addItem(item)
            # restore selection
            if sel_rid and sel_rid in new_rids:
                req_list.setCurrentRow(new_rids.index(sel_rid))
            req_list.blockSignals(False)
        else:
            # Update status colors / durations in place (in-flight → finished)
            for i, e in enumerate(snap):
                item = req_list.item(i)
                if item is None:
                    continue
                item.setText(_fmt_row(e))
                item.setForeground(QBrush(QColor(_status_color(e.get("status"), e.get("error", "")))))

        # Refresh tree if selected entry changed
        rid = state.get("selected_rid")
        if rid:
            entry = next((e for e in snap if e["rid"] == rid), None)
            if entry is not None and entry.get("finished_at") != state.get("_last_finished"):
                state["_last_finished"] = entry.get("finished_at")
                _render(entry)

    def _on_select(row: int):
        if row < 0 or row >= req_list.count():
            return
        rid = req_list.item(row).data(Qt.ItemDataRole.UserRole)
        state["selected_rid"] = rid
        entry = next((e for e in state["snapshot"] if e["rid"] == rid), None)
        if entry is not None:
            state["_last_finished"] = entry.get("finished_at")
            _render(entry)

    req_list.currentRowChanged.connect(_on_select)
    clear_btn.clicked.connect(lambda: (request_log.clear() if request_log else None, req_list.clear(), tree.clear(), state.update({"selected_rid": None})))
    expand_btn.clicked.connect(tree.expandAll)
    collapse_btn.clicked.connect(tree.collapseAll)

    scroll.refresh = refresh  # type: ignore[attr-defined]
    refresh()
    return scroll


def _raw(window) -> QWidget:
    """JSON editor for settings.json — the catch-all for anything not
    exposed by the curated sections. Syntax-highlighted, validates on
    save, best-effort atomic write + config.reload()."""
    import json as _json
    from PySide6.QtCore import QRegularExpression, Qt
    from PySide6.QtGui import QTextCharFormat, QColor, QSyntaxHighlighter, QFont
    from PySide6.QtWidgets import QPlainTextEdit, QLabel, QPushButton, QWidget, QVBoxLayout
    from tray.qt_theme import ACCENT, WARN, ERR, OK, FG_DIM, FG_MUTE
    from tray.qt_helpers import settings_path as _sp

    # Build a non-scrolling page: the outer `_page()`'s QScrollArea
    # fights with the editor's own vertical scrollbar (editor has
    # Expanding size policy → grows to content → QScrollArea never
    # scrolls → editor's scrollbar never appears either). Using a plain
    # QWidget host lets QPlainTextEdit own its scrollbars cleanly.
    host = QWidget()
    layout = QVBoxLayout(host)
    layout.setContentsMargins(26, 22, 26, 22)
    layout.setSpacing(18)
    card, body = _card("Raw settings.json",
                        "Everything the curated sections don't cover. "
                        "Editable JSON — Save validates + atomic-writes + config.reload().")

    class JsonHighlighter(QSyntaxHighlighter):
        def __init__(self, doc):
            super().__init__(doc)
            def fmt(color: str, bold: bool = False) -> QTextCharFormat:
                f = QTextCharFormat()
                f.setForeground(QColor(color))
                if bold:
                    f.setFontWeight(QFont.Weight.DemiBold)
                return f
            self._rules = [
                (QRegularExpression(r'"[^"\\]*(?:\\.[^"\\]*)*"\s*:'), fmt(ACCENT, True)),   # keys
                (QRegularExpression(r':\s*"[^"\\]*(?:\\.[^"\\]*)*"'), fmt(OK)),              # string vals
                (QRegularExpression(r'\b(true|false|null)\b'),        fmt(WARN, True)),      # keywords
                (QRegularExpression(r'\b-?\d+\.?\d*(?:[eE][+-]?\d+)?\b'), fmt("#c495d4")),   # numbers
            ]
        def highlightBlock(self, text):  # type: ignore[override]
            for regex, f in self._rules:
                it = regex.globalMatch(text)
                while it.hasNext():
                    m = it.next()
                    self.setFormat(m.capturedStart(), m.capturedLength(), f)

    editor = QPlainTextEdit()
    # Inlining scrollbar QSS because setStyleSheet on the editor can
    # block the global QScrollBar rules from reaching its own child
    # scrollbars (Qt cascade quirk), which left the scrollbars
    # invisibly-styled (0 width / transparent handle) even though the
    # policy was AlwaysOn.
    editor.setStyleSheet(
        "QPlainTextEdit {"
        "  background-color: transparent; color: #d3d9d2;"
        "  font-family: 'Cascadia Code', Consolas, monospace;"
        "  font-size: 12px; border: none; padding: 6px;"
        "}"
        "QScrollBar:vertical {"
        "  background: #151815; width: 14px; margin: 2px 0; border: none;"
        "}"
        "QScrollBar::handle:vertical {"
        "  background: #4a5e4a; border-radius: 5px; min-height: 28px;"
        "}"
        "QScrollBar::handle:vertical:hover { background: #647c64; }"
        "QScrollBar:horizontal {"
        "  background: #151815; height: 14px; margin: 0 2px; border: none;"
        "}"
        "QScrollBar::handle:horizontal {"
        "  background: #4a5e4a; border-radius: 5px; min-width: 28px;"
        "}"
        "QScrollBar::handle:horizontal:hover { background: #647c64; }"
        "QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }"
        "QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }"
    )
    from PySide6.QtWidgets import QSizePolicy
    editor.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
    editor.setMinimumHeight(320)
    editor.setTabChangesFocus(False)
    # Force both scrollbars visible so long JSON doesn't vanish off the
    # bottom/right edge. Word-wrap off so indentation-based scanning of
    # big objects reads naturally.
    editor.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
    editor.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
    editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
    JsonHighlighter(editor.document())

    status = QLabel("")
    status.setStyleSheet(f"color: {FG_MUTE}; font-size: 11px;")

    row = QHBoxLayout()
    row.setContentsMargins(0, 4, 0, 0)
    row.setSpacing(8)
    reload_btn = QPushButton("Reload From Disk")
    reload_btn.setProperty("class", "ghost")
    save_btn = QPushButton("Save")
    save_btn.setProperty("class", "primary")
    row.addWidget(status, 1)
    row.addWidget(reload_btn)
    row.addWidget(save_btn)

    def _load_into_editor() -> None:
        try:
            p = _sp()
            from tray.qt_helpers import _settings_text
            text = _settings_text()       # includes an edit still being written behind
            editor.setPlainText(text)
            status.setText(f"loaded from {p} ({len(text)} bytes)")
            status.setStyleSheet(f"color: {FG_DIM}; font-size: 11px;")
        except Exception as exc:
            status.setText(f"read failed: {exc}")
            status.setStyleSheet(f"color: {ERR}; font-size: 11px;")

    def _on_save() -> None:
        text = editor.toPlainText()
        try:
            data = _json.loads(text)
        except Exception as exc:
            status.setText(f"invalid JSON — not saved: {exc}")
            status.setStyleSheet(f"color: {ERR}; font-size: 11px;")
            return
        if not isinstance(data, dict):
            status.setText("top-level must be a JSON object")
            status.setStyleSheet(f"color: {ERR}; font-size: 11px;")
            return
        # The same path as patch_settings (serialised, written behind), so a
        # pending tray edit can never land on top of this save afterwards.
        try:
            from tray.qt_helpers import replace_settings
            replace_settings(data)
            status.setText(f"saved + reloaded ({len(text)} bytes)")
            status.setStyleSheet(f"color: {OK}; font-size: 11px;")
        except Exception as exc:
            status.setText(f"write failed: {exc}")
            status.setStyleSheet(f"color: {ERR}; font-size: 11px;")

    reload_btn.clicked.connect(_load_into_editor)
    save_btn.clicked.connect(_on_save)

    body.addWidget(editor, 1)       # stretch factor 1 so editor fills card
    body.addLayout(row)
    layout.addWidget(card, 1)       # card itself fills the page vertically
    # No trailing stretch — the card already owns the vertical space.

    _load_into_editor()
    return host


def _docgraph(window) -> QWidget:
    from tray.qt_docgraph import build_docgraph_tabs
    return build_docgraph_tabs(window)


# ══════════════════════════════════════════════════════════════════════
# TeleDesign
# ══════════════════════════════════════════════════════════════════════

_TD_ENGINES = [("Claude Code", "claude_code"), ("Codex", "codex"), ("Antigravity", "antigravity")]


def _teledesign(window) -> QWidget:
    """Defaults for TeleDesign chats (per-chat pickers in the web UI override
    them), post-turn helpers, the preview origin, and MCP registration for the
    CLIs so they can drive designs with the design_* tools."""
    import shutil
    import threading
    from PySide6.QtCore import QObject, Signal as _Signal

    scroll, _, layout = _page()
    yield scroll

    class _Bridge(QObject):
        models = _Signal(str, list)        # engine id | "local", [(id, label)]
        reg = _Signal(str, dict)           # client, status/result

    bridge = _Bridge(scroll)
    scroll._td_bridge = bridge  # keep the QObject alive with the page

    # ── Defaults ─────────────────────────────────────────────────────
    card, body = _card("New chat defaults",
                       "What a new TeleDesign chat starts with. Every chat can change engine, model, "
                       "local mode and effort from its composer; switching engine starts a fresh session.")
    yield
    body.addWidget(_enum_row("design.default_engine", "Engine", _TD_ENGINES,
                             "The CLI that does the designing.", max_width=260))
    yield
    body.addWidget(_enum_row("design.default_is_local", "Run on",
                             [("Cloud (the engine's own provider)", False),
                              ("Local model (llama.cpp through the proxy)", True)],
                             "Local routes Claude Code → /v1/messages, Codex → /v1/responses, "
                             "Antigravity → the Gemini endpoint, all on your llama.cpp model.",
                             max_width=360))
    yield

    body.addWidget(_section_header("Default model"))
    yield
    combos: dict[str, QComboBox] = {}

    def _model_row(key: str, label: str, help_text: str) -> QWidget:
        path = f"design.models.{key}"
        cb = QComboBox()
        cb.setEditable(True)
        cb.setMinimumWidth(300)
        cb.setMaximumWidth(420)
        cb.lineEdit().setPlaceholderText("CLI default")
        cur = str(get_path(read_settings(), path, "") or "")
        cb.addItem("", "")
        if cur:
            cb.addItem(cur, cur)
        cb.setCurrentText(cur)

        def _commit() -> None:
            val = cb.currentText().strip()
            if val and not re.match(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,99}$", val):
                cb.setStyleSheet(f"border: 1px solid {ERR};")
                return
            cb.setStyleSheet("")
            if val != str(get_path(read_settings(), path, "") or ""):
                patch_settings(path, val or None)
        cb.lineEdit().editingFinished.connect(_commit)
        cb.activated.connect(lambda _i: _commit())
        combos[key] = cb
        return _row(row_label(label, help_text, path), _wrap_align(cb, Qt.AlignmentFlag.AlignLeft))

    body.addWidget(_model_row("claude_code", "Claude Code", "Alias (fable / opus / sonnet / haiku) or a full model name."))
    yield
    body.addWidget(_model_row("codex", "Codex", "From `codex debug models`."))
    yield
    body.addWidget(_model_row("antigravity", "Antigravity", "From `agy models`."))
    yield
    body.addWidget(_model_row("local", "Local", "A model from llama.cpp → Models. Empty = the loaded / last active one."))
    yield
    layout.addWidget(card)
    yield

    def _fill(key: str, items: list) -> None:
        cb = combos.get(key)
        if not cb:
            return
        cur = cb.currentText()
        cb.blockSignals(True)
        cb.clear()
        cb.addItem("", "")
        for mid, lab in items:
            cb.addItem(mid if lab == mid else f"{mid}", mid)
            cb.setItemData(cb.count() - 1, lab, Qt.ItemDataRole.ToolTipRole)
        if cur and cb.findText(cur) < 0:
            cb.addItem(cur, cur)
        cb.setCurrentText(cur)
        cb.blockSignals(False)
    bridge.models.connect(_fill)

    def _emit(signal, *args) -> None:
        # The page (and its bridge) can be destroyed while a probe thread is
        # still running; a late emit must not crash the thread.
        try:
            signal.emit(*args)
        except RuntimeError:
            pass

    def _load_models() -> None:
        try:
            from services.design import generate as _gen
            for key, binname in (("claude_code", "claude"), ("codex", "codex"), ("antigravity", "agy")):
                path = shutil.which(binname)
                items = [(m["id"], m["label"]) for m in _gen._models_for(key, path)] if path else []
                _emit(bridge.models, key, items)
            llama = get_path(read_settings(), "llamacpp.models", {}) or {}
            _emit(bridge.models, "local", [(m, m) for m in llama])
        except Exception as exc:  # the tray must never die on a CLI probe
            logging.getLogger("telecode.tray").warning("teledesign: model probe failed: %s", exc)
    submit(_load_models)

    # ── Behaviour ────────────────────────────────────────────────────
    card, body = _card("After each turn")
    yield
    body.addWidget(_toggle_row("design.verifier.enabled", "Verifier",
                               "Render every changed page in headless Edge and report console errors, overflow, "
                               "tiny text and small hit targets.", default=True))
    yield
    body.addWidget(_toggle_row("design.local_helpers", "Use the local model for helpers",
                               "Lets the verifier's review pass, auto-title and jury critics call the local model. "
                               "Off by default: with it off, a cloud turn never loads llama.cpp.", default=False))
    yield
    body.addWidget(_toggle_row("design.telegram_notify", "Telegram notification",
                               "Post a message with the thumbnail when a turn started from the web UI finishes."))
    yield
    layout.addWidget(card)
    yield

    # ── Turn cost (Claude Code) — services/design/engine_opts.py ─────
    card, body = _card("Turn cost (Claude Code)",
                       "What each design turn's CLI loads besides TeleDesign's own brief. Every API call of "
                       "a turn re-sends it, so the defaults keep only what design needs (measured: ~99k → "
                       "~37k tokens per call on a trivial turn).")
    yield
    body.addWidget(_toggle_row("design.claude.strict_mcp", "Only telecode's MCP server",
                               "--strict-mcp-config: your other MCP servers and claude.ai connectors are not "
                               "loaded into design turns.", default=True))
    yield
    body.addWidget(_enum_row("design.claude.setting_sources", "Settings files",
                             [("User only (skip the project's CLAUDE.md chain)", "user"),
                              ("All (CLI default)", "all"), ("None", "")],
                             "--setting-sources. Design projects live inside telecode's folder, so 'All' "
                             "loads telecode's developer CLAUDE.md into every turn.", max_width=360))
    yield
    body.addWidget(_toggle_row("design.claude.claude_md", "Load your CLAUDE.md",
                               "Your global CLAUDE.md in design turns.", default=False))
    yield
    body.addWidget(_toggle_row("design.claude.auto_memory", "Auto-memory", "Claude Code's auto-memory.",
                               default=False))
    yield
    body.addWidget(_toggle_row("design.claude.skills", "Skills", "Your skills listing in design turns.",
                               default=False))
    yield
    body.addWidget(_enum_row("design.brief_mode", "Brief delivery",
                             [("System prompt", "system"), ("First message", "message")],
                             "Where a new chat's brief goes (Claude Code only; the others always use the "
                             "message).", max_width=260))
    yield
    body.addWidget(_toggle_row("design.brief_select", "Lean brief for edits",
                               "Comment, mention, auto-fix and short change turns skip the kind skill, tweaks "
                               "and craft rules (still in .td/brief.md).", default=True))
    yield
    layout.addWidget(card)
    yield

    card, body = _card("Preview & sharing")
    yield
    body.addWidget(_number_row("design.preview_port", "Preview port", 1024, 65535, 1, 0,
                               "Separate origin for generated pages, so they can never call the API. Restart required."))
    yield
    body.addWidget(_toggle_row("design.share.enabled", "Share links",
                               "Allow view / comment / edit links. They only reach other machines if the proxy is bound beyond 127.0.0.1."))
    yield
    layout.addWidget(card)
    yield

    # ── Design tools for local models ───────────────────────────────
    # Off unregisters the design_* managed tools (managed_tools.set_design_local),
    # so they leave local-model requests and the Managed Tools page the way
    # DocGraph's do when its host is down. TeleDesign's own turns get the tools
    # over MCP and are unaffected.
    card, body = _card("Local models")
    yield
    body.addWidget(_toggle_row("design.local_tools", "Offer design tools to local models",
                               "Off = the design_* tools are removed from the proxy (gone from Managed "
                               "Tools and from every local-model request). TeleDesign's own turns get "
                               "them over MCP instead — keep the MCP server below on.", default=True))
    yield
    layout.addWidget(card)
    yield
    _design_local_hook()

    # ── MCP registration ─────────────────────────────────────────────
    card, body = _card("Use TeleDesign from other CLIs",
                       "Registers telecode's MCP server so the design_* tools and the /design prompt work "
                       "inside these CLIs.")
    yield
    rows: dict[str, tuple[QLabel, QPushButton]] = {}
    from services.design import mcp_registration as _reg
    # Status only — the switch lives on the MCP page (one place per setting).
    # The badge is what a probe of the CLIs' URL found (detail in the tooltip);
    # "Re-check" re-probes the server and every client.
    srv_state = QLabel("checking…")
    recheck = QPushButton("Re-check")
    srv_right = QWidget()
    srl = QHBoxLayout(srv_right)
    srl.setContentsMargins(0, 0, 0, 0)
    srl.setSpacing(12)
    srv_state.setFixedHeight(22)         # a pill, not a box the row's height
    srl.addWidget(srv_state, 0, Qt.AlignmentFlag.AlignVCenter)
    yield
    srl.addStretch(1)
    srl.addWidget(recheck)
    yield
    body.addWidget(_row(row_label("MCP server", "Serves the design tools to TeleDesign's own turns and to "
                                                "the CLIs below. Turn it on under Tool servers → MCP Server → Enabled.", ""),
                        srv_right))
    yield

    def _badge(text: str, color: str, tip: str = "") -> None:
        srv_state.setText(text)
        srv_state.setToolTip(tip)
        srv_state.setStyleSheet(f"color: {color}; border: 1px solid {color}; border-radius: 9px; "
                                f"padding: 1px 9px; font-size: 11px;")
    _badge("checking…", FG_MUTE)
    for client, info in _reg.CLIENTS.items():
        state = QLabel("checking…")
        state.setStyleSheet(f"color: {FG_MUTE};")
        btn = QPushButton("Register")
        btn.setEnabled(False)

        def _do(_=False, c=client, b=btn, s=state) -> None:
            b.setEnabled(False)
            s.setText("registering…")
            submit(lambda: _emit(bridge.reg, c, _reg.register_sync(c, force=True)))
        btn.clicked.connect(_do)
        right = QWidget()
        rl = QHBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.addWidget(state)
        rl.addStretch(1)
        rl.addWidget(btn)
        body.addWidget(_row(row_label(info["label"], "", ""), right))
        rows[client] = (state, btn)
    yield
    layout.addWidget(card)
    yield
    layout.addStretch(1)

    def _show(client: str, res: dict) -> None:
        if client == "__server__":
            url = res.get("url", "")
            if res.get("reachable"):
                _badge("Running", OK, f"Answering at {url}")
            elif get_path(read_settings(), "mcp_server.enabled", False):
                _badge("Not reachable", ERR, f"{url} — {res.get('error') or ''}")
            else:
                _badge("Off", FG_MUTE, f"Nothing at {url} — turn it on under Tool servers → MCP Server → Enabled.")
            recheck.setEnabled(True)
            return
        state, btn = rows[client]
        if res.get("error") and not res.get("registered"):
            state.setText(f"failed: {str(res['error'])[:80]}")
            state.setStyleSheet(f"color: {ERR};")
            btn.setEnabled(True)
            return
        if not res.get("available", True) and not res.get("binary"):
            state.setText("not installed")
            state.setStyleSheet(f"color: {FG_MUTE};")
            btn.setEnabled(False)
            return
        ok = res.get("matches") or res.get("registered") or res.get("ok")
        state.setText("registered" if ok else "not registered")
        state.setStyleSheet(f"color: {OK if ok else FG_DIM};")
        btn.setText("Re-register" if ok else "Register")
        btn.setEnabled(True)
    bridge.reg.connect(_show)

    def _probe_all() -> None:
        try:
            _emit(bridge.reg, "__server__", _reg.server_status())
        except Exception as exc:
            _emit(bridge.reg, "__server__", {"reachable": False, "error": str(exc)})
        for c in _reg.CLIENTS:
            try:
                _emit(bridge.reg, c, _reg.client_status(c))
            except Exception as exc:
                _emit(bridge.reg, c, {"error": str(exc)})

    def _recheck(_=False) -> None:
        recheck.setEnabled(False)
        _badge("checking…", FG_MUTE)
        for state, btn in rows.values():
            state.setText("checking…")
            state.setStyleSheet(f"color: {FG_MUTE};")
            btn.setEnabled(False)
        submit(_probe_all)
    recheck.clicked.connect(_recheck)
    recheck.setEnabled(False)
    submit(_probe_all)

    def _recheck_if_alive() -> None:
        try:
            _recheck()
        except RuntimeError:             # page torn down since the toggle
            pass

    def _on_setting(path: str) -> None:
        if path == "mcp_server.enabled":     # flipped on the MCP page
            # give uvicorn a moment to bind / release before re-probing
            QTimer.singleShot(1500, _recheck_if_alive)
    settings_bus().settingChanged.connect(_on_setting)
    return scroll


_DESIGN_LOCAL_HOOKED = False


def _design_local_hook() -> None:
    """Apply `design.local_tools` to the live proxy registry on change. Idempotent."""
    global _DESIGN_LOCAL_HOOKED
    if _DESIGN_LOCAL_HOOKED:
        return
    _DESIGN_LOCAL_HOOKED = True

    def _on(path: str) -> None:
        if path != "design.local_tools":
            return
        on = bool(get_path(read_settings(), path, True))
        from proxy import managed_tools
        from proxy.runtime_state import load, set_tool
        managed_tools.set_design_local(on)
        if on:
            # back on = all of them; drop per-tool "off"s left from before
            for n, v in (load().get("managed_tools") or {}).items():
                if n.startswith("design_") and not v:
                    set_tool("managed_tools", n, True)
    settings_bus().settingChanged.connect(_on)


_MCP_LIVE_HOOKED = False


_FUNNEL_LIVE_HOOKED = False


def _funnel_live() -> None:
    """Turn the funnel on / off as soon as `proxy.tailscale_funnel` flips. Idempotent hook."""
    global _FUNNEL_LIVE_HOOKED
    if _FUNNEL_LIVE_HOOKED:
        return
    _FUNNEL_LIVE_HOOKED = True

    def _on(path: str) -> None:
        if path == "proxy.tailscale_funnel":
            import tailscale_funnel
            submit(tailscale_funnel.apply)
    settings_bus().settingChanged.connect(_on)


def _mcp_live_start() -> None:
    """Start / stop the MCP server as soon as `mcp_server.enabled` flips, from
    any page. Idempotent hook."""
    global _MCP_LIVE_HOOKED
    if _MCP_LIVE_HOOKED:
        return
    _MCP_LIVE_HOOKED = True

    def _on(path: str) -> None:
        if path != "mcp_server.enabled":
            return
        on = bool(get_path(read_settings(), path, False))

        def _apply() -> None:
            # importing the server pulls in FastMCP and every tool module, and
            # stop joins the server thread: both on a worker, never the Qt thread
            try:
                import config as app_config
                from mcp_server.server import start_mcp_background, stop_mcp_server
                if on:
                    start_mcp_background(app_config.mcp_server_host(), app_config.mcp_server_port())
                else:
                    stop_mcp_server()
            except Exception as exc:
                log.error("MCP server live start/stop failed: %s", exc, exc_info=True)
        submit(_apply)
    settings_bus().settingChanged.connect(_on)


def _absorb(window, layout: QVBoxLayout, builder) -> tuple[Any, Any]:
    """Build an existing page and move its content into `layout`. Returns
    (the original page, kept alive for its closures, its refresh or None)."""
    sub = builder(window)
    inner = sub.takeWidget() if isinstance(sub, QScrollArea) else sub
    lay = inner.layout()
    if lay is not None:
        lay.setContentsMargins(0, 0, 0, 0)
    layout.addWidget(inner)
    return sub, getattr(sub, "refresh", None)


def _tool_servers(window) -> QWidget:
    """MCP server + module switches → live Managed Tools switches → voice
    endpoints: every switch that decides which tool reaches a model, in the
    order a tool passes them (CLAUDE.md "Tool exposure layers")."""
    scroll, _, layout = _page()
    yield scroll                      # a generator: one section per event-loop slice
    kept, refreshers = [], []
    for fn in (_mcp, _managed, _audio):
        sub, ref = _absorb(window, layout, fn)
        kept.append(sub)
        if callable(ref):
            refreshers.append(ref)
        yield
    layout.addStretch(1)
    scroll._parts = kept  # type: ignore[attr-defined]

    def refresh() -> None:
        for r in refreshers:
            r()
    scroll.refresh = refresh  # type: ignore[attr-defined]
    return scroll


def _diagnostics(window) -> QWidget:
    """Sessions / Requests / Logs / Raw settings / Speed test as tabs."""
    from PySide6.QtWidgets import QTabWidget
    host = QWidget()
    yield host
    host.setObjectName("content")
    v = QVBoxLayout(host)
    v.setContentsMargins(0, 10, 0, 0)     # the tab pages keep their own page margins
    v.setSpacing(0)
    tabs = QTabWidget()
    tabs.setDocumentMode(True)
    tabs.setStyleSheet("QTabWidget::tab-bar { left: 26px; }")
    v.addWidget(tabs, 1)
    yield
    refreshers: dict[int, Any] = {}

    def _add(title: str, w: QWidget) -> None:
        i = tabs.addTab(w, title)
        ref = getattr(w, "refresh", None)
        if callable(ref):
            refreshers[i] = ref

    _add("Sessions", _sessions(window))
    yield
    _add("Requests", _requests(window))
    yield

    # Logs: where they are written (paths.logs_dir, moved from Telegram) + the viewer.
    logs_page = _logs(window)
    ld_card, ld_body = _card("Log Files", "paths.logs_dir — relative paths anchor to the settings.json directory")
    yield
    ld_body.addWidget(_line_row("paths.logs_dir", "Logs Dir", "./data/logs",
                                "Where telecode/llama/proxy/mcp/voice logs are written."))
    yield
    ld_card.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
    logs_page.widget().layout().insertWidget(0, ld_card)
    _add("Logs", logs_page)
    yield

    _add("Raw settings", _raw(window))
    yield

    sp_scroll, sp_content, sp_layout = _page()
    sp_card, sp_refresh = _speed_test_card(window)
    yield
    sp_layout.addWidget(sp_card)
    yield
    sp_layout.addStretch(1)
    sp_scroll.refresh = sp_refresh  # type: ignore[attr-defined]
    _add("Speed test", sp_scroll)
    yield

    def refresh() -> None:
        # only the tab on screen: the logs tail and the request list re-read files
        ref = refreshers.get(tabs.currentIndex())
        if callable(ref):
            ref()
    host.refresh = refresh  # type: ignore[attr-defined]
    return host


def _telelab(window) -> QWidget:
    """TeleLab: live weight surgery, restore, LoRA mixing, zero-GPU GGUF patching, damage maps & DGM eval."""
    import webbrowser
    from PySide6.QtCore import QUrl
    from PySide6.QtGui import QDesktopServices

    scroll, _, layout = _page()
    yield scroll

    # ── Studio Launcher ──────────────────────────────────────────────
    card, body = _card("TeleLab Studio",
                       "Web workspace styled after TeleDesign for weight restore, surgical tweaks, runtime LoRAs, "
                       "rank-1 abliteration, McNemar damage maps & GGUF inspection.")
    yield

    btn_row = QWidget()
    brl = QHBoxLayout(btn_row)
    brl.setContentsMargins(0, 0, 0, 0)
    brl.setSpacing(8)
    open_btn = QPushButton("Open TeleLab (/lab)")
    open_btn.setProperty("accent", True)
    exports_btn = QPushButton("Open Patched GGUFs Folder")

    def _open_studio() -> None:
        s = read_settings()
        host = get_path(s, "proxy.host", "127.0.0.1")
        if host == "0.0.0.0":
            host = "127.0.0.1"
        port = int(get_path(s, "proxy.port", 1235) or 1235)
        webbrowser.open(f"http://{host}:{port}/lab")

    def _open_exports() -> None:
        p = Path(get_path(read_settings(), "llamacpp.live_weights_exports", "./data/live_weights/exports"))
        if not p.is_absolute():
            p = Path.cwd() / p
        p.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(p)))

    open_btn.clicked.connect(_open_studio)
    exports_btn.clicked.connect(_open_exports)
    brl.addWidget(open_btn)
    brl.addWidget(exports_btn)
    brl.addStretch(1)
    body.addWidget(_row(row_label("Studio Web UI", "Also reachable from any app navbar (Team · Tasks · Design · TeleLab).", ""), btn_row))
    yield

    status_lbl = QLabel()
    status_lbl.setWordWrap(True)
    status_lbl.setStyleSheet(f"color: {FG_MUTE}; font-size: 11px;")
    body.addWidget(status_lbl)
    layout.addWidget(card)
    yield

    def _refresh_status(_path: str = "") -> None:
        s = read_settings()
        lw = bool(get_path(s, "llamacpp.live_weights", False))
        rt = bool(get_path(s, "llamacpp.routing_trace", False))
        try:
            status_lbl.setText(
                f"Engine toggles (in llama.cpp → Server):  "
                f"Live Weight Editor API = {'ON' if lw else 'OFF'}   ·   "
                f"MoE & QSA Routing Trace = {'ON' if rt else 'OFF'}"
            )
        except RuntimeError:
            pass
    _refresh_status()
    settings_bus().settingChanged.connect(_refresh_status)

    # ── MCP Agent Guard ──────────────────────────────────────────────
    mcard, mbody = _card("Agent Weight Surgery Guard",
                         "Controls whether MCP tools (weights_probe_edit, weights_ablate_direction) may mutate live weights.")
    yield
    mbody.addWidget(_toggle_row("mcp_server.allow_live_weight_edits", "Allow MCP live weight probes",
                                "Hypothesis + prediction required on every MCP call; automatically restores weights unless keep_after_probe=true.",
                                default=True))
    yield
    layout.addWidget(mcard)
    yield

    layout.addStretch(1)
    return scroll


_BUILDERS: dict[str, Callable[[Any], QWidget]] = {
    "llama":       _llama,
    "models":      _models,
    "proxy":       _proxy,
    "toolservers": _tool_servers,
    "teledesign":  _teledesign,
    "telelab":     _telelab,
    "docgraph":    _docgraph,
    "tools":       _tools,
    "telegram":    _telegram,
    "diagnostics": _diagnostics,
}
