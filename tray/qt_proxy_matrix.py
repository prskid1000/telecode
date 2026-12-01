"""Proxy → Behavior: one matrix for every request-transform setting.

Rows are settings, columns are scopes: **Global** (`proxy.<key>`) and one
column per client profile (`proxy.client_profiles[i].<key>`), in match order.
The key column and the header row are frozen; the value columns scroll
horizontally, the rows vertically, and the panes stay in step.

The inherit semantics mirror `proxy/server.py` exactly:

  * `_pget(key)` — a profile overrides when the key is PRESENT in it (any
    value, even false / "" / 0); absent = the global value.
  * `system_instruction` / `inject_managed` — same "present wins" rule
    (`_inject_system_prompt`, `_prepare_internal_body`).
  * `core_tools` — `profile.get("core_tools") or global`: an EMPTY profile
    list inherits too, so only a non-empty list counts as an override.
  * `context_overflow` — a profile value wins over the model's own
    `inference_defaults.context_overflow`; there is no `proxy.*` twin, so its
    Global cell only points at the Models page.

A profile cell that inherits shows the value it inherits, faded, with
"inherited" beside it; touching the control writes an override (full
opacity, accent bar, ↺ to drop it again). Right-click a profile cell to pin
the inherited value as an explicit override or to go back to inheriting.

Profile management (add / edit name + match rule / duplicate / reorder /
remove) lives in the column headers, so there is one place for profiles.
Everything writes through `patch_settings` / `remove_path`, and the matrix
re-reads on every `settings_bus()` change under `proxy`.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QFontMetrics
from PySide6.QtWidgets import (
    QAbstractItemView, QButtonGroup, QComboBox, QCompleter, QDialog, QDialogButtonBox,
    QFrame, QGraphicsOpacityEffect, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QMenu, QMessageBox, QPlainTextEdit,
    QPushButton, QRadioButton, QScrollArea,
    QToolButton, QVBoxLayout, QWidget,
)

from tray.qt_helpers import (
    get_path, patch_settings, read_settings, remove_path, settings_bus,
)
from tray.qt_theme import (
    ACCENT, BG, BG_CARD, BG_ELEV, BG_ROW, BORDER, BORDER_SOFT, FG, FG_DIM,
    FG_MUTE, WARN,
)
from tray.qt_widgets import Toggle, WrapLabel

_MONO = '"JetBrains Mono", Consolas, "Courier New", monospace'

# Geometry. Every row has a fixed height so the frozen key column and the
# scrolling body line up without any per-row measuring.
KEY_W = 330
COL_W = 210
HEAD_H = 60
ROW_H = 46
GROUP_H = 28
MAX_BODY_H = 500
_SB = 14          # scrollbar allowance (theme: 12px + margin)

_ROW_A = BG_CARD
_ROW_B = "#191c19"
_OVR_BG = "#212820"          # accent at ~9% over BG_CARD, opaque (a translucent fill shows the viewport through)


# ══════════════════════════════════════════════════════════════════════
# Setting copy
# ══════════════════════════════════════════════════════════════════════

# One entry per setting: (label, one-line summary, full help). The full help
# is the tooltip and the text of the help strip under the matrix.
_COPY: dict[str, tuple[str, str, str]] = {
    "tool_search": (
        "Tool Search (BM25)",
        "Core tools stay loaded, the rest load on demand",
        "Split the client's tools into a core set that stays loaded and a "
        "deferred set the model retrieves on demand through ToolSearch."),
    "auto_load_tools": (
        "Auto-Load Tool Schemas",
        "Blind call to a deferred tool injects its schema",
        "A blind first call to a deferred tool injects that tool's schema "
        "automatically instead of failing. Only meaningful with Tool Search on "
        "(deferred tools exist only then)."),
    "sort_tools": (
        "Sort Tools Alphabetically",
        "Stable tool order keeps the prompt cache warm",
        "Sort body.tools by name before forwarding. Stabilises the prompt "
        "prefix when a client reorders its tool list (cache-friendly), at the "
        "cost of overriding any deliberate primacy ordering."),
    "core_tools": (
        "Core Tools",
        "Client tools that stay loaded under Tool Search",
        "Of the tools the client sends, the ones that stay always-loaded. "
        "Everything else becomes deferred and is reachable only through "
        "ToolSearch. A filter, not a source: naming a tool here cannot conjure "
        "it if the client never sent it. On a profile an EMPTY list inherits "
        "the Global list (that is how the proxy reads it)."),
    "strip_tool_names": (
        "Strip Tool Names",
        "Client tools the model never sees",
        "Client tools the model never sees: each listed name is dropped from every "
        "request's tool list before anything else happens. `prefix*` = by prefix "
        "(e.g. `mcp__claude_ai_*` drops every claude.ai connector tool). A profile "
        "list replaces the global list entirely — a profile that sets an empty list "
        "strips nothing — so unlike Core Tools, an empty profile list is a real "
        "override; ↺ removes it to inherit Global again."),
    "inject_managed": (
        "Inject Managed Tools",
        "Proxy-handled tools offered to the model",
        "Which proxy-handled tools (web_search, code_execution, DocGraph, …) "
        "to advertise to the client. Global 'All' leaves the key unset so newly "
        "registered tools are picked up automatically; 'None' is an explicit "
        "empty list. Tools switched off under Tool servers → Managed Tools are never "
        "injected, whatever is selected here."),
    "system_instruction": (
        "Instruction File",
        "Markdown prepended to the system block",
        "Markdown file from proxy/instructions/ prepended to the system block. "
        "Matters most with Strip Client System Prompt on, where the request "
        "would otherwise reach the model with no system prompt. On a profile, "
        "'(none)' is an explicit override meaning no instruction."),
    "inject_date_location": (
        "Inject Date/Location",
        "Date + location line at the tail of the system block",
        "Append today's date and the configured location to the tail of the "
        "system block (the tail, so the daily date change only re-prefills the "
        "conversation after it)."),
    "location": (
        "Location",
        "Used by the date line; empty = auto-detect",
        "Where the model is told it is running, for Inject Date/Location. "
        "Empty = auto via ip-api.com. Global only — every profile that injects "
        "the date line uses this value."),
    "mid_system_messages": (
        "Mid-Session System Messages",
        "What to do with a system message after turn 1",
        "What to do with a `system` message that arrives after the conversation "
        "has started. Chat templates like Qwen's refuse a system message that is "
        "not first. Demote (re-role to user, keep position) is the only option "
        "that is both template-safe and cache-safe; Merge into top makes the "
        "front block grow every turn, which pins llama.cpp's prefix cache and "
        "re-prefills the whole history on every request; Keep may 500 on strict "
        "templates."),
    "strip_reminders": (
        "Strip Client Bookkeeping",
        "Drop <system-reminder> and token-budget lines",
        "Remove <system-reminder> blocks and per-turn <total_tokens> budget "
        "lines from the message history before forwarding. Skills listings, "
        "the deferred-tool listing and our own date/location injection are "
        "kept. The Keep counts below decide what survives of the CLAUDE.md "
        "block inside the reminder."),
    "strip_client_system_prompt": (
        "Strip Client System Prompt",
        "Replace the client's system prompt with the Instruction File",
        "Drop the client's own system prompt and let the Instruction File "
        "stand in its place. Applies to EVERY matching request — including "
        "Claude Code's session-title call, whose whole instruction lives in "
        "that block. With no Instruction File set, the model gets no system "
        "prompt at all."),
    "strip_agent_types": (
        "Strip Agent Roster",
        "Drop the Agent tool's subagent list",
        "Drop `Available agent types for the Agent tool:`. Same carrier as the "
        "skills catalogue. Turn off for clients that use the Agent / Workflow "
        "tools — without it the model guesses subagent_type names."),
    "strip_skills": (
        "Strip Skills Listing",
        "Drop the skills catalogue (~8.5KB)",
        "Drop the `The following skills are available…` catalogue (~8.5KB). "
        "It arrives in a per-turn system message, so Strip Client Bookkeeping "
        "never reaches it. The model can no longer pick a skill by name."),
    "strip_mcp_instructions": (
        "Strip MCP Instructions",
        "Drop the MCP servers' own guidance",
        "Drop `# MCP Server Instructions`. Same carrier as the skills "
        "catalogue. This one is guidance your MCP servers supplied — "
        "stripping it makes the model use those tools blind."),
    "keep_claude_md": (
        "Keep CLAUDE.md Files",
        "CLAUDE.md documents to keep (All / None / first N)",
        "How many CLAUDE.md documents to keep, in load order — managed policy, "
        "then each directory's CLAUDE.md and CLAUDE.local.md from ~/.claude "
        "down to the project. Rules and auto-memory are NOT counted here; each "
        "has its own count. Also the exclusion from Strip Client Bookkeeping: "
        "the block rides inside the <system-reminder>, so anything but 'All' is "
        "honoured either way."),
    "keep_rules": (
        "Keep Rules Files",
        ".claude/rules documents to keep",
        "How many .claude/rules/**.md documents to keep. Counted apart from "
        "CLAUDE.md because rules are many and small where CLAUDE.md files are "
        "few and large — a shared limit of 2 would keep the two big files and "
        "drop every rule. Path-scoped rules never appear here; they arrive "
        "later, when Claude reads a matching file."),
    "keep_memory": (
        "Keep Auto-Memory",
        "Auto-memory index documents to keep",
        "How many auto-memory documents to keep — the MEMORY.md index Claude "
        "Code loads at session start. Counted separately from CLAUDE.md because "
        "memory loads LAST and is the smallest document, so one shared count "
        "would drop it first."),
    "context_overflow": (
        "Context Overflow",
        "Trim a prompt that is longer than the context",
        "What the proxy does when the prepared prompt exceeds the model's "
        "context: drop whole messages from the middle / oldest / newest end, "
        "or forward it and let llama.cpp reject it (Error). Truncate Middle "
        "keeps the head byte-identical, so the prefix cache survives. The "
        "default is per model (Models page → inference_defaults.context_overflow); "
        "a profile value wins over it."),
}

_MID_SYS_OPTIONS = [
    ("Demote to user", "demote"),
    ("Strip", "strip"),
    ("Merge into top ⚠ cache", "merge_top"),
    ("Keep as is ⚠", "keep"),
]
_OVERFLOW_OPTIONS = [
    ("Truncate middle", "truncate_middle"),
    ("Truncate left", "truncate_left"),
    ("Truncate right", "truncate_right"),
    ("Error", "error"),
]


def _instruction_options(current: str = "") -> list[tuple[str, str]]:
    """[(display, value)] of the files in proxy/instructions/, '(none)' first.
    `current` is appended when it names something not in the directory, so a
    hand-edited value stays visible instead of silently reading as '(none)'."""
    opts: list[tuple[str, str]] = [("(none)", "")]
    d = Path(__file__).resolve().parent.parent / "proxy" / "instructions"
    if d.is_dir():
        opts += [(f.name, f.name) for f in sorted(d.iterdir()) if f.is_file()]
    if current and not any(v == current for _, v in opts):
        opts.append((current, current))
    return opts


# ══════════════════════════════════════════════════════════════════════
# Row specs
# ══════════════════════════════════════════════════════════════════════

@dataclass
class _Row:
    key: str
    kind: str                       # bool | enum | count | instruction | line | managed | core | strip
    default: Any = None
    scope: str = "both"             # both | global | profile
    options: list[tuple[str, Any]] = field(default_factory=list)
    needs_tool_search: bool = False


@dataclass
class _Group:
    title: str
    sub: str = ""


_ROWS: list[_Row | _Group] = [
    _Group("Tools", "which tools the model sees and how they load"),
    _Row("tool_search", "bool", False),
    _Row("auto_load_tools", "bool", False, needs_tool_search=True),
    _Row("core_tools", "core", [], needs_tool_search=True),
    _Row("sort_tools", "bool", False),
    _Row("strip_tool_names", "strip", []),
    _Row("inject_managed", "managed", None),
    _Group("System prompt", "what the proxy adds to the system block"),
    _Row("system_instruction", "instruction", ""),
    _Row("inject_date_location", "bool", True),
    _Row("location", "line", "", scope="global"),
    _Row("mid_system_messages", "enum", "demote", options=_MID_SYS_OPTIONS),
    _Group("Client context", "what the proxy drops from what the client sent"),
    _Row("strip_client_system_prompt", "bool", False),
    _Row("strip_reminders", "bool", False),
    _Row("strip_agent_types", "bool", True),
    _Row("strip_skills", "bool", False),
    _Row("strip_mcp_instructions", "bool", False),
    _Row("keep_claude_md", "count", -1),
    _Row("keep_rules", "count", -1),
    _Row("keep_memory", "count", -1),
    _Group("Context window"),
    _Row("context_overflow", "enum", None, scope="profile", options=_OVERFLOW_OPTIONS),
]

# Keys the matrix owns (profile side). Used by tests / callers.
PROFILE_KEYS = tuple(r.key for r in _ROWS if isinstance(r, _Row) and r.scope != "global")
GLOBAL_KEYS = tuple(r.key for r in _ROWS if isinstance(r, _Row) and r.scope != "profile")

_MISSING = object()


# ══════════════════════════════════════════════════════════════════════
# Settings model — mirrors proxy/server.py's resolution
# ══════════════════════════════════════════════════════════════════════

def _profiles(snap: dict) -> list[dict]:
    v = get_path(snap, "proxy.client_profiles", []) or []
    return [p if isinstance(p, dict) else {} for p in v] if isinstance(v, list) else []


def _global_value(snap: dict, row: _Row) -> Any:
    v = get_path(snap, f"proxy.{row.key}", _MISSING)
    if row.kind == "managed":
        return v if isinstance(v, list) else None     # None = whole registry
    if v is _MISSING or v is None:
        return copy.deepcopy(row.default)
    return v


def _is_override(prof: dict, row: _Row) -> bool:
    if row.kind == "core":
        return bool(prof.get(row.key))               # `profile.get("core_tools") or global`
    return row.key in prof                           # `_pget`: present wins


def _effective(snap: dict, col: int, row: _Row) -> tuple[Any, bool]:
    """(value, overridden) for column `col` (-1 = Global)."""
    if col < 0:
        return _global_value(snap, row), False
    profs = _profiles(snap)
    prof = profs[col] if 0 <= col < len(profs) else {}
    if row.scope != "global" and _is_override(prof, row):
        return prof.get(row.key), True
    if row.scope == "profile":
        return None, False                           # model default
    return _global_value(snap, row), False


def _write(col: int, row: _Row, value: Any) -> None:
    if col < 0:
        patch_settings(f"proxy.{row.key}", value)
        return
    profs = copy.deepcopy(_profiles(read_settings()))
    if 0 <= col < len(profs):
        profs[col][row.key] = value
        patch_settings("proxy.client_profiles", profs)


def _unset(col: int, row: _Row) -> None:
    if col < 0:
        remove_path(f"proxy.{row.key}")
        return
    profs = copy.deepcopy(_profiles(read_settings()))
    if 0 <= col < len(profs) and row.key in profs[col]:
        profs[col].pop(row.key, None)
        patch_settings("proxy.client_profiles", profs)


def _managed_registry() -> list[str]:
    try:
        from proxy import managed_tools as _mt
        return sorted(_mt._REGISTRY.keys())
    except Exception:
        return []


def _managed_enabled(name: str) -> bool:
    try:
        from proxy.runtime_state import is_managed_enabled
        return bool(is_managed_enabled(name))
    except Exception:
        return True


# ══════════════════════════════════════════════════════════════════════
# Small widgets
# ══════════════════════════════════════════════════════════════════════

class _NoWheel(QObject):
    """Combos and spin boxes in a scrolling table must not eat the wheel:
    scrolling past them would silently change settings."""

    def eventFilter(self, obj, ev):  # noqa: N802
        if ev.type() == QEvent.Type.Wheel and not obj.hasFocus():
            ev.ignore()
            return True
        return False


_NO_WHEEL = None


def _no_wheel(w: QWidget) -> QWidget:
    global _NO_WHEEL
    if _NO_WHEEL is None:
        _NO_WHEEL = _NoWheel()
    w.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
    w.installEventFilter(_NO_WHEEL)
    return w


def _keep_text(v: int) -> str:
    return "All" if v < 0 else ("None" if v == 0 else f"First {v}")


class _KeepStepper(QWidget):
    """-1 All · 0 None · N first N, stepped with − / +. A spin box would do
    the same, but the theme's QSpinBox styling drops its arrow glyphs.
    `changed` fires only on a click, never on setValue()."""

    changed = Signal(int)

    def __init__(self) -> None:
        super().__init__()
        self._v = -1
        h = QHBoxLayout(self)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(0)
        btn_css = (f"QToolButton {{ color: {FG_DIM}; background: {BG_ROW}; border: 1px solid {BORDER};"
                   f" font-size: 12px; padding: 0; }}"
                   f" QToolButton:hover {{ color: {FG}; border-color: {ACCENT}; }}"
                   f" QToolButton:disabled {{ color: {FG_MUTE}; }}")
        self.minus = QToolButton()
        self.minus.setText("−")
        self.plus = QToolButton()
        self.plus.setText("+")
        for b, rad in ((self.minus, "border-top-left-radius: 4px; border-bottom-left-radius: 4px;"),
                       (self.plus, "border-top-right-radius: 4px; border-bottom-right-radius: 4px;")):
            b.setFixedSize(22, 26)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setStyleSheet(btn_css.replace("padding: 0;", "padding: 0; " + rad))
        self.lbl = QLabel()
        self.lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl.setFixedSize(62, 26)
        self.lbl.setStyleSheet(f"color: {FG}; background: #0f110f; border: 1px solid {BORDER};"
                               f" border-left: none; border-right: none; font-size: 12px;")
        h.addWidget(self.minus)
        h.addWidget(self.lbl)
        h.addWidget(self.plus)
        self.minus.clicked.connect(lambda: self._step(-1))
        self.plus.clicked.connect(lambda: self._step(+1))
        self.setFixedWidth(106)
        self.setToolTip("All = keep every document · None = drop them · First N = keep the first N")
        self.setValue(-1)

    def value(self) -> int:
        return self._v

    def setValue(self, v: int) -> None:  # noqa: N802
        self._v = max(-1, min(99, int(v)))
        self.lbl.setText(_keep_text(self._v))
        self.minus.setEnabled(self._v > -1)
        self.plus.setEnabled(self._v < 99)

    def _step(self, d: int) -> None:
        self.setValue(self._v + d)
        self.changed.emit(self._v)


def _label(text: str, *, size: float = 12, color: str = FG, mono: bool = False,
           bold: bool = False) -> QLabel:
    lbl = QLabel(text)
    fam = f"font-family: {_MONO};" if mono else ""
    lbl.setStyleSheet(
        f"color: {color}; font-size: {size}px; {fam}"
        f"{' font-weight: 600;' if bold else ''} background: transparent; border: none;")
    return lbl


def _elide(lbl: QLabel, text: str, width: int) -> None:
    lbl.ensurePolished()               # pick up the stylesheet font before measuring
    fm = QFontMetrics(lbl.font())
    lbl.setText(fm.elidedText(text, Qt.TextElideMode.ElideRight, width))


def _dialog_style(d: QDialog) -> None:
    d.setStyleSheet(
        f"QDialog {{ background: {BG_CARD}; }}"
        f" QLabel {{ color: {FG}; }}"
        f" QRadioButton {{ color: {FG}; spacing: 6px; }}"
        f" QListWidget {{ background: #0f110f; border: 1px solid {BORDER};"
        f" border-radius: 4px; color: {FG}; padding: 4px; }}"
        f" QListWidget::item {{ padding: 3px 2px; }}"
        f" QListWidget:disabled {{ color: {FG_MUTE}; }}"
        # The theme styles no indicators; unstyled ones vanish on this background.
        f" QRadioButton::indicator {{ width: 12px; height: 12px; border-radius: 7px;"
        f" border: 1px solid {FG_DIM}; background: #0f110f; }}"
        f" QRadioButton::indicator:checked {{ background: {ACCENT}; border: 1px solid {ACCENT}; }}"
        f" QListWidget::indicator {{ width: 12px; height: 12px; border-radius: 3px;"
        f" border: 1px solid {FG_DIM}; background: #0f110f; }}"
        f" QListWidget::indicator:checked {{ background: {ACCENT}; border: 1px solid {ACCENT}; }}"
        f" QListWidget::indicator:disabled {{ border: 1px solid {BORDER}; }}")


# ══════════════════════════════════════════════════════════════════════
# Dialogs
# ══════════════════════════════════════════════════════════════════════

class _ProfileDialog(QDialog):
    """Name + match rule for a new or existing profile."""

    HEADERS = ["User-Agent", "Referer", "Origin", "X-Client-Name", "Anthropic-Client"]

    def __init__(self, parent: QWidget, title: str, prof: dict, taken: set[str]) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(440)
        _dialog_style(self)
        self._taken = taken
        v = QVBoxLayout(self)
        v.setSpacing(8)

        m = prof.get("match") or {}
        v.addWidget(_label("Name", color=FG_DIM, size=11))
        self.name = QLineEdit(str(prof.get("name", "")))
        v.addWidget(self.name)

        v.addWidget(_label("Match when request header…", color=FG_DIM, size=11))
        self.header = QComboBox()
        self.header.setEditable(True)
        self.header.addItems(self.HEADERS)
        self.header.setCurrentText(str(m.get("header", "") or "User-Agent"))
        v.addWidget(self.header)

        v.addWidget(_label("…contains (case-insensitive substring)", color=FG_DIM, size=11))
        self.contains = QLineEdit(str(m.get("contains", "")))
        self.contains.setPlaceholderText("e.g. claude-cli")
        v.addWidget(self.contains)

        note = WrapLabel("Profiles are tried left to right; the first whose header "
                         "contains the text wins. A profile with an empty header or "
                         "text never matches.")
        note.setStyleSheet(f"color: {FG_MUTE}; font-size: 10.5px;")
        v.addWidget(note)

        self.err = _label("", color=WARN, size=11)
        v.addWidget(self.err)

        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                              | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self._ok)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)

    def _ok(self) -> None:
        n = self.name.text().strip()
        if not n:
            self.err.setText("Name is required.")
            return
        if n in self._taken:
            self.err.setText(f"A profile named '{n}' already exists.")
            return
        self.accept()

    def result_fields(self) -> tuple[str, dict]:
        return (self.name.text().strip(),
                {"header": self.header.currentText().strip(),
                 "contains": self.contains.text().strip()})


class _ManagedDialog(QDialog):
    """inject_managed editor. Modes: unset (Global: whole registry /
    profile: inherit) · none ([]) · custom ([names])."""

    def __init__(self, parent: QWidget, title: str, is_profile: bool,
                 current: list[str] | None, overridden: bool, inherited_text: str) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumSize(460, 520)
        _dialog_style(self)
        v = QVBoxLayout(self)
        v.setSpacing(8)

        self.mode_unset = QRadioButton(
            f"Inherit Global  ({inherited_text})" if is_profile
            else "All registered tools (key unset — new tools picked up automatically)")
        self.mode_none = QRadioButton("None — inject nothing")
        self.mode_custom = QRadioButton("Custom — exactly these:")
        grp = QButtonGroup(self)
        for b in (self.mode_unset, self.mode_none, self.mode_custom):
            grp.addButton(b)
            v.addWidget(b)

        flt = QLineEdit()
        flt.setPlaceholderText("Filter…")
        v.addWidget(flt)
        self.lst = QListWidget()
        self.lst.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        v.addWidget(self.lst, 1)

        reg = _managed_registry()
        cur = list(current or [])
        names = sorted(set(reg) | set(cur))
        for n in names:
            suffix = ""
            if n not in reg:
                suffix = "   · not registered (kept)"
            elif not _managed_enabled(n):
                suffix = "   · off under Tool servers → Managed Tools"
            it = QListWidgetItem(n + suffix)
            it.setData(Qt.ItemDataRole.UserRole, n)
            it.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
            it.setCheckState(Qt.CheckState.Checked if n in cur else Qt.CheckState.Unchecked)
            self.lst.addItem(it)

        row = QHBoxLayout()
        b_all = QPushButton("Check all")
        b_none = QPushButton("Clear")
        row.addWidget(b_all)
        row.addWidget(b_none)
        row.addStretch(1)
        v.addLayout(row)

        def _set_all(state: Qt.CheckState) -> None:
            for i in range(self.lst.count()):
                if not self.lst.item(i).isHidden():
                    self.lst.item(i).setCheckState(state)
        b_all.clicked.connect(lambda: _set_all(Qt.CheckState.Checked))
        b_none.clicked.connect(lambda: _set_all(Qt.CheckState.Unchecked))

        def _filter(t: str) -> None:
            t = t.lower()
            for i in range(self.lst.count()):
                it = self.lst.item(i)
                it.setHidden(bool(t) and t not in it.text().lower())
        flt.textChanged.connect(_filter)

        if (is_profile and not overridden) or (not is_profile and current is None):
            self.mode_unset.setChecked(True)
        elif not cur:
            self.mode_none.setChecked(True)
        else:
            self.mode_custom.setChecked(True)

        def _sync_enabled() -> None:
            on = self.mode_custom.isChecked()
            for w in (self.lst, flt, b_all, b_none):
                w.setEnabled(on)
        grp.buttonToggled.connect(lambda *_: _sync_enabled())
        _sync_enabled()

        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                              | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)

    def result_value(self) -> tuple[str, list[str]]:
        if self.mode_unset.isChecked():
            return "unset", []
        if self.mode_none.isChecked():
            return "set", []
        names = [self.lst.item(i).data(Qt.ItemDataRole.UserRole)
                 for i in range(self.lst.count())
                 if self.lst.item(i).checkState() == Qt.CheckState.Checked]
        return "set", names


def _known_client_tool_names(snap: dict) -> list[str]:
    """Client tool names this install already knows about, for suggestions:
    every Core Tools / Strip Tool Names entry, globally and in any profile.
    The proxy keeps no record of the tools clients send, so settings are the
    only source that needs nothing running."""
    names: set[str] = set()
    sources = [get_path(snap, "proxy.core_tools", []), get_path(snap, "proxy.strip_tool_names", [])]
    for p in _profiles(snap):
        sources += [p.get("core_tools"), p.get("strip_tool_names")]
    for src in sources:
        if isinstance(src, list):
            names.update(str(n).strip() for n in src if str(n).strip())
    return sorted(names, key=str.lower)


class _StripNamesDialog(QDialog):
    """strip_tool_names editor: the list, a free-text add box (names or
    `prefix*`) and suggestions from known client tool names. A profile can
    also go back to inheriting from here."""

    def __init__(self, parent: QWidget, title: str, is_profile: bool,
                 current: list[str], inherited: list[str], suggestions: list[str]) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumSize(440, 520)
        _dialog_style(self)
        self.inherit = False
        self._start = list(current)
        v = QVBoxLayout(self)
        v.setSpacing(8)
        hint = WrapLabel(
            "Client tools dropped from every request before the model sees them. "
            "End an entry with * to match by prefix (mcp__claude_ai_*). "
            + (f"This list REPLACES the Global one ({_fmt_strip(inherited)}); an empty "
               "list here strips nothing." if is_profile else ""))
        hint.setStyleSheet(f"color: {FG_DIM}; font-size: 11px;")
        v.addWidget(hint)

        self.lst = QListWidget()
        self.lst.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.lst.setStyleSheet(f"font-family: {_MONO}; font-size: 11.5px;")
        for n in current:
            self.lst.addItem(n)
        v.addWidget(self.lst, 1)

        add_row = QHBoxLayout()
        self.add_edit = QLineEdit()
        self.add_edit.setPlaceholderText("Tool name or prefix*  (Enter to add)")
        comp = QCompleter(suggestions, self.add_edit)
        comp.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        comp.setFilterMode(Qt.MatchFlag.MatchContains)
        self.add_edit.setCompleter(comp)
        b_add = QPushButton("Add")
        b_rm = QPushButton("Remove selected")
        add_row.addWidget(self.add_edit, 1)
        add_row.addWidget(b_add)
        add_row.addWidget(b_rm)
        v.addLayout(add_row)
        b_add.clicked.connect(lambda: self._add(self.add_edit.text()))
        self.add_edit.returnPressed.connect(lambda: self._add(self.add_edit.text()))
        b_rm.clicked.connect(self._remove_selected)

        if suggestions:
            v.addWidget(_label("Known client tool names (from Core / Strip lists) — double-click to add",
                               size=10.5, color=FG_MUTE))
            self.sug = QListWidget()
            self.sug.setStyleSheet(f"font-family: {_MONO}; font-size: 11px;")
            self.sug.setMaximumHeight(130)
            for n in suggestions:
                self.sug.addItem(n)
            self.sug.itemDoubleClicked.connect(lambda it: self._add(it.text()))
            v.addWidget(self.sug)

        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                              | QDialogButtonBox.StandardButton.Cancel)
        if is_profile:
            b_inh = bb.addButton("Inherit Global", QDialogButtonBox.ButtonRole.ResetRole)
            b_inh.clicked.connect(self._inherit)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)

    def _add(self, text: str) -> None:
        n = text.strip()
        if n and n not in self.names():
            self.lst.addItem(n)
        self.add_edit.clear()

    def _remove_selected(self) -> None:
        for it in self.lst.selectedItems():
            self.lst.takeItem(self.lst.row(it))

    def _inherit(self) -> None:
        self.inherit = True
        self.accept()

    def names(self) -> list[str]:
        return [self.lst.item(i).text() for i in range(self.lst.count())]

    def changed(self) -> bool:
        return self.names() != self._start


class _CoreToolsDialog(QDialog):
    def __init__(self, parent: QWidget, title: str, is_profile: bool,
                 current: list[str], inherited: list[str]) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumSize(380, 440)
        _dialog_style(self)
        v = QVBoxLayout(self)
        hint = WrapLabel(
            "One tool name per line — the client tools that stay loaded under Tool "
            "Search. " + ("Leave empty to inherit Global "
                          f"({len(inherited)} tool{'s' if len(inherited) != 1 else ''})."
                          if is_profile else "Empty = no core tools (everything deferred)."))
        hint.setStyleSheet(f"color: {FG_DIM}; font-size: 11px;")
        v.addWidget(hint)
        self.edit = QPlainTextEdit("\n".join(current))
        self.edit.setStyleSheet(f"font-family: {_MONO}; font-size: 11.5px;")
        v.addWidget(self.edit, 1)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                              | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)

    def names(self) -> list[str]:
        out: list[str] = []
        for ln in self.edit.toPlainText().splitlines():
            n = ln.strip()
            if n and n not in out:
                out.append(n)
        return out


# ══════════════════════════════════════════════════════════════════════
# Cells
# ══════════════════════════════════════════════════════════════════════

def _fmt_bool(v: Any) -> str:
    return "on" if v else "off"


def _fmt_managed(v: list[str] | None) -> str:
    if v is None:
        return f"All ({len(_managed_registry())})"
    return "None" if not v else f"{len(v)} tool{'s' if len(v) != 1 else ''}"


def _fmt_strip(v: list[str] | None) -> str:
    v = v or []
    return "none" if not v else f"{len(v)} name{'s' if len(v) != 1 else ''}"


def _fmt_core(v: list[str] | None) -> str:
    v = v or []
    return "none" if not v else f"{len(v)} tool{'s' if len(v) != 1 else ''}"


class _Cell(QFrame):
    """One (row, column) cell. Column -1 = Global."""

    def __init__(self, matrix: "BehaviorMatrix", row: _Row, col: int, stripe: str) -> None:
        super().__init__()
        self.m = matrix
        self.row = row
        self.col = col
        self.stripe = stripe
        self.setObjectName("mcell")
        self.setFixedSize(COL_W, ROW_H)
        self._ovr = False
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 0, 8, 0)
        lay.setSpacing(6)
        self.ctl: QWidget | None = None
        self.reset: QToolButton | None = None
        self.inh: QLabel | None = None
        self._effect: QGraphicsOpacityEffect | None = None

        is_profile = col >= 0
        if (is_profile and row.scope == "global") or (not is_profile and row.scope == "profile"):
            self._build_placeholder(lay)
        else:
            self._build_control(lay)
            if is_profile:
                self.inh = _label("inherited", size=10, color=FG_MUTE)
                self.reset = QToolButton()
                self.reset.setText("↺")
                self.reset.setToolTip("Drop this override — inherit the Global value again")
                self.reset.setCursor(Qt.CursorShape.PointingHandCursor)
                self.reset.setStyleSheet(
                    f"QToolButton {{ color: {FG_DIM}; background: transparent; border: 1px solid {BORDER};"
                    f" border-radius: 4px; padding: 0 5px; font-size: 12px; }}"
                    f" QToolButton:hover {{ color: {FG}; border-color: {ACCENT}; }}")
                self.reset.clicked.connect(lambda: _unset(self.col, self.row))
                lay.addStretch(1)
                lay.addWidget(self.inh)
                lay.addWidget(self.reset)
                self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
                self.customContextMenuRequested.connect(self._menu)
            else:
                lay.addStretch(1)
        self._paint(False)

    # ── construction ────────────────────────────────────────────────
    def _build_placeholder(self, lay: QHBoxLayout) -> None:
        if self.col >= 0:
            lbl = _label("—", color=FG_MUTE)
            self.setToolTip("Global only — profiles cannot override this setting.")
        else:
            lbl = _label("per model", size=11, color=FG_MUTE)
            self.setToolTip("No proxy.* value: the default is each model's "
                            "inference_defaults.context_overflow (Models page). "
                            "A profile value set here wins over it.")
        lay.addWidget(lbl)
        lay.addStretch(1)

    def _build_control(self, lay: QHBoxLayout) -> None:
        r = self.row
        if r.kind == "bool":
            t = Toggle()
            t.stateChanged.connect(lambda _, w=t: self._commit(bool(w.isChecked())))
            self.ctl = t
        elif r.kind in ("enum", "instruction"):
            cb = _no_wheel(QComboBox())
            cb.setFixedWidth(COL_W - 84 if self.col >= 0 else COL_W - 30)
            cb.setStyleSheet("QComboBox { font-size: 12px; padding: 3px 18px 3px 7px; }")
            opts = r.options if r.kind == "enum" else _instruction_options()
            for disp, val in opts:
                cb.addItem(disp, val)
            cb.view().setMinimumWidth(220)
            cb.activated.connect(lambda i, w=cb: self._commit(w.itemData(i)))
            self.ctl = cb
        elif r.kind == "count":
            sp = _KeepStepper()
            sp.changed.connect(lambda v: self._commit(int(v)))
            self.ctl = sp
        elif r.kind == "line":
            le = QLineEdit()
            le.setPlaceholderText("auto (ip-api.com)")
            le.setFixedWidth(COL_W - 30)
            le.editingFinished.connect(lambda w=le: self._commit(w.text().strip()))
            self.ctl = le
        elif r.kind in ("managed", "core", "strip"):
            b = QPushButton()
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setFixedWidth(104)
            b.clicked.connect(self._open_list_dialog)
            self.ctl = b
        if self.ctl is not None:
            if self.col >= 0:
                self._effect = QGraphicsOpacityEffect(self.ctl)
                self._effect.setOpacity(1.0)
                self.ctl.setGraphicsEffect(self._effect)
            lay.addWidget(self.ctl, 0, Qt.AlignmentFlag.AlignVCenter)

    # ── behaviour ───────────────────────────────────────────────────
    def _commit(self, value: Any) -> None:
        # Signals are blocked while sync() pushes values in, so anything that
        # reaches here is a user action: on a profile column that pins an
        # override, even when it equals the inherited value.
        if self.m.syncing:
            return
        if value == "__model__":                 # context_overflow → model default
            _unset(self.col, self.row)
            return
        _write(self.col, self.row, value)

    def _menu(self, pos) -> None:
        snap = read_settings()
        val, ovr = _effective(snap, self.col, self.row)
        menu = QMenu(self)
        if ovr:
            a = QAction("Inherit Global (drop override)", menu)
            a.triggered.connect(lambda: _unset(self.col, self.row))
        else:
            a = QAction("Override with this value", menu)
            a.setEnabled(self.row.scope != "profile" and self.row.kind != "core")
            a.triggered.connect(lambda: _write(self.col, self.row, copy.deepcopy(val)))
        menu.addAction(a)
        menu.exec(self.mapToGlobal(pos))

    def _open_list_dialog(self) -> None:
        snap = read_settings()
        val, ovr = _effective(snap, self.col, self.row)
        g = _global_value(snap, self.row)
        scope_name = "Global" if self.col < 0 else self.m.profile_name(self.col)
        label = _COPY[self.row.key][0]
        is_profile = self.col >= 0
        if self.row.kind == "managed":
            d = _ManagedDialog(self, f"{label} — {scope_name}", is_profile,
                               val, ovr, _fmt_managed(g))
            if d.exec() != QDialog.DialogCode.Accepted:
                return
            mode, names = d.result_value()
            if mode == "unset":
                _unset(self.col, self.row)
            else:
                _write(self.col, self.row, names)
        elif self.row.kind == "strip":
            d = _StripNamesDialog(self, f"{label} — {scope_name}", is_profile,
                                  list(val or []), list(g or []),
                                  _known_client_tool_names(snap))
            if d.exec() != QDialog.DialogCode.Accepted:
                return
            if d.inherit:
                _unset(self.col, self.row)
            elif d.changed() or ovr or not is_profile:
                # Present-empty is a real override here (strips nothing), so an
                # emptied profile list is written, not removed. An inherited cell
                # is only pinned when its list was actually edited.
                _write(self.col, self.row, d.names())
        else:
            d = _CoreToolsDialog(self, f"{label} — {scope_name}", is_profile,
                                 list(val or []) if (ovr or not is_profile) else [],
                                 list(g or []))
            if d.exec() != QDialog.DialogCode.Accepted:
                return
            names = d.names()
            if is_profile and not names:
                _unset(self.col, self.row)       # empty profile list = inherit
            else:
                _write(self.col, self.row, names)

    # ── display ─────────────────────────────────────────────────────
    def _paint(self, ovr: bool) -> None:
        self._ovr = ovr
        if ovr:
            self.setStyleSheet(
                f"QFrame#mcell {{ background: {_OVR_BG}; border: none;"
                f" border-left: 2px solid {ACCENT}; border-right: 1px solid {BORDER_SOFT}; }}")
        else:
            self.setStyleSheet(
                f"QFrame#mcell {{ background: {self.stripe}; border: none;"
                f" border-right: 1px solid {BORDER_SOFT}; }}")

    def sync(self, snap: dict) -> None:
        if self.ctl is None:
            return
        val, ovr = _effective(snap, self.col, self.row)
        r = self.row
        c = self.ctl
        c.blockSignals(True)
        try:
            if r.kind == "bool":
                c.setChecked(bool(val))
            elif r.kind in ("enum", "instruction"):
                shown = val
                if r.key == "context_overflow" and not ovr:
                    shown = None
                i = c.findData(shown if shown is not None else "")
                if i < 0 and shown not in (None, ""):
                    c.addItem(str(shown), shown)
                    i = c.count() - 1
                if r.key == "context_overflow" and shown is None:
                    if c.findData("__model__") < 0:
                        c.insertItem(0, "model default", "__model__")
                    i = c.findData("__model__")
                elif r.key == "context_overflow":
                    j = c.findData("__model__")
                    if j >= 0:
                        c.removeItem(j)
                        i = c.findData(shown)
                c.setCurrentIndex(max(0, i))
            elif r.kind == "count":
                try:
                    c.setValue(int(val))
                except (TypeError, ValueError):
                    c.setValue(-1)
            elif r.kind == "line":
                if not c.hasFocus():
                    c.setText(str(val or ""))
            elif r.kind == "managed":
                c.setText(_fmt_managed(val))
                c.setToolTip("\n".join(val) if val else
                             ("Every registered managed tool" if val is None else "Nothing injected"))
            elif r.kind == "strip":
                c.setText(_fmt_strip(val))
                c.setToolTip("\n".join(val or []) or "Nothing stripped")
            elif r.kind == "core":
                c.setText(_fmt_core(val))
                c.setToolTip("\n".join(val or []) or "No core tools")
        finally:
            c.blockSignals(False)

        if self.col >= 0:
            self._paint(ovr)
            if self._effect is not None:
                self._effect.setOpacity(1.0 if ovr else 0.42)
            if self.inh is not None:
                self.inh.setVisible(not ovr)
            if self.reset is not None:
                self.reset.setVisible(ovr)
            if ovr:
                tip = "Overridden for this profile. ↺ or right-click → inherit Global."
            elif r.scope == "profile":
                tip = "Not set — the model's own default applies. Pick a value to override."
            else:
                tip = (f"Inherited from Global ({self._fmt(val)}). Change it here to "
                       "override for this profile; right-click to pin the current value.")
            self.setToolTip(tip)

        # Per-column dependency: auto-load / core tools only act under Tool Search.
        if r.needs_tool_search:
            ts_row = _ROW_BY_KEY["tool_search"]
            ts, _ = _effective(snap, self.col, ts_row)
            c.setEnabled(bool(ts))
            if not ts:
                c.setToolTip("Tool Search is off in this column, so this has no effect.")
        if r.key == "location":
            # Global-only, read whenever ANY scope injects the date line.
            any_on = any(_effective(snap, cc, _ROW_BY_KEY["inject_date_location"])[0]
                         for cc in range(-1, len(_profiles(snap))))
            c.setEnabled(bool(any_on))

    def _fmt(self, v: Any) -> str:
        k = self.row.kind
        if k == "bool":
            return _fmt_bool(v)
        if k == "count":
            return _keep_text(int(v if v is not None else -1))
        if k == "managed":
            return _fmt_managed(v)
        if k == "core":
            return _fmt_core(v)
        if k == "strip":
            return _fmt_strip(v)
        if k == "instruction":
            return v or "(none)"
        if k == "enum":
            return next((d for d, x in self.row.options if x == v), str(v))
        return str(v)


_ROW_BY_KEY = {r.key: r for r in _ROWS if isinstance(r, _Row)}


# ══════════════════════════════════════════════════════════════════════
# Key column + headers
# ══════════════════════════════════════════════════════════════════════

class _KeyCell(QFrame):
    def __init__(self, matrix: "BehaviorMatrix", row: _Row, stripe: str) -> None:
        super().__init__()
        self.m = matrix
        self.row = row
        self.stripe = stripe
        self.setObjectName("kcell")
        self.setFixedSize(KEY_W, ROW_H)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        label, summary, full = _COPY[row.key]
        v = QVBoxLayout(self)
        v.setContentsMargins(14, 5, 10, 5)
        v.setSpacing(1)
        top = QHBoxLayout()
        top.setSpacing(8)
        name = _label(label, size=12)
        top.addWidget(name)
        # The name always shows in full; the mono key takes what is left.
        key = _label("", size=9.5, color=FG_MUTE, mono=True)
        name.ensurePolished()
        room = KEY_W - 24 - 8 - QFontMetrics(name.font()).horizontalAdvance(label) - 10
        _elide(key, row.key, max(room, 30))
        top.addWidget(key)
        top.addStretch(1)
        v.addLayout(top)
        s = _label("", size=10.5, color=FG_MUTE)
        _elide(s, summary, KEY_W - 28)
        v.addWidget(s)
        paths = []
        if row.scope != "profile":
            paths.append(f"Global: proxy.{row.key}")
        if row.scope != "global":
            paths.append(f"Per profile: proxy.client_profiles[].{row.key}"
                         " (set = overrides, unset = inherits)")
        self.setToolTip(f"<b>{label}</b><br>{full}<br><br><span style='font-family:Consolas'>"
                        + "<br>".join(paths) + "</span>")
        self.selected(False)

    def selected(self, on: bool) -> None:
        bg = BG_ROW if on else self.stripe
        edge = ACCENT if on else "transparent"
        self.setStyleSheet(f"QFrame#kcell {{ background: {bg}; border: none;"
                           f" border-left: 2px solid {edge}; border-right: 1px solid {BORDER}; }}")

    def mousePressEvent(self, e) -> None:  # noqa: N802
        self.m.select_row(self.row.key)
        super().mousePressEvent(e)


def _group_band(g: _Group, width: int, with_text: bool) -> QFrame:
    f = QFrame()
    f.setObjectName("gband")
    f.setFixedSize(width, GROUP_H)
    f.setStyleSheet(f"QFrame#gband {{ background: {BG_ELEV}; border: none;"
                    f" border-top: 1px solid {BORDER}; border-bottom: 1px solid {BORDER_SOFT}; }}")
    if with_text:
        h = QHBoxLayout(f)
        h.setContentsMargins(14, 0, 8, 0)
        h.setSpacing(8)
        t = _label(g.title.upper(), size=10, color=FG_DIM, bold=True)
        t.setStyleSheet(t.styleSheet() + " letter-spacing: 1px;")
        h.addWidget(t)
        h.addStretch(1)
    elif g.sub:
        # The subtitle rides in the body band: the key pane is too narrow for it.
        h = QHBoxLayout(f)
        h.setContentsMargins(12, 0, 8, 0)
        h.addWidget(_label(g.sub, size=10, color=FG_MUTE))
        h.addStretch(1)
    return f


# ══════════════════════════════════════════════════════════════════════
# The matrix
# ══════════════════════════════════════════════════════════════════════

class BehaviorMatrix(QWidget):
    """Frozen key column + frozen header row; value columns scroll."""

    def __init__(self) -> None:
        super().__init__()
        self.syncing = False
        self._cells: list[_Cell] = []
        self._keycells: dict[str, _KeyCell] = {}
        self._sig: Any = None
        self._pending = False
        self._reg_sig: tuple = ()
        self._sel = ""

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(8)

        # Toolbar: legend + add.
        bar = QHBoxLayout()
        bar.setSpacing(14)
        legend = QLabel(
            f"<span style='color:{FG_DIM}'>Profiles are tried left → right, first match wins "
            f"(none = Global).</span>&nbsp;&nbsp;"
            f"<span style='color:{ACCENT}'>▌</span><span style='color:{FG_DIM}'> overridden</span>"
            f"&nbsp;&nbsp;<span style='color:{FG_MUTE}'>faded = inherited from Global</span>"
            f"&nbsp;&nbsp;<span style='color:{FG_DIM}'>↺ inherit again</span>"
            f"&nbsp;&nbsp;<span style='color:{FG_MUTE}'>— global only</span>")
        legend.setTextFormat(Qt.TextFormat.RichText)
        legend.setStyleSheet("font-size: 10.5px;")
        legend.setWordWrap(True)
        bar.addWidget(legend, 1)
        add = QPushButton("+ Add Profile")
        add.setProperty("class", "primary")
        add.clicked.connect(self._add_profile)
        bar.addWidget(add, 0, Qt.AlignmentFlag.AlignTop)
        outer.addLayout(bar)

        # Four panes in a frame.
        frame = QFrame()
        frame.setObjectName("mframe")
        frame.setStyleSheet(f"QFrame#mframe {{ border: 1px solid {BORDER}; border-radius: 6px;"
                            f" background: {BG_CARD}; }}")
        fl = QVBoxLayout(frame)
        fl.setContentsMargins(1, 1, 1, 1)
        fl.setSpacing(0)

        def _sa(h_off: bool, v_off: bool) -> QScrollArea:
            sa = QScrollArea()
            sa.setFrameShape(QFrame.Shape.NoFrame)
            sa.setWidgetResizable(False)
            sa.setStyleSheet(f"QScrollArea {{ background: {BG_CARD}; border: none; }}")
            # The viewport and the corner between the scrollbars are unstyled by
            # default and paint the light system palette wherever content ends.
            sa.viewport().setObjectName("mviewport")
            sa.viewport().setStyleSheet(f"QWidget#mviewport {{ background: {BG_CARD}; }}")
            corner = QWidget()
            corner.setObjectName("mcorner")
            corner.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
            corner.setStyleSheet(f"QWidget#mcorner {{ background: {BG_ELEV}; }}")
            sa.setCornerWidget(corner)
            sa.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff if h_off
                                            else Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            sa.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff if v_off
                                          else Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            return sa

        top = QHBoxLayout()
        top.setSpacing(0)
        self.corner = QFrame()
        self.corner.setObjectName("corner")
        self.corner.setFixedSize(KEY_W, HEAD_H)
        self.corner.setStyleSheet(f"QFrame#corner {{ background: {BG_ELEV}; border: none;"
                                  f" border-bottom: 1px solid {BORDER}; border-right: 1px solid {BORDER}; }}")
        cl = QVBoxLayout(self.corner)
        cl.setContentsMargins(14, 8, 10, 8)
        cl.setSpacing(2)
        cl.addWidget(_label("SETTING", size=10, color=FG_MUTE, bold=True))
        cl.addWidget(_label("click a row for its full description", size=10, color=FG_MUTE))
        top.addWidget(self.corner)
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

        # Help strip — the "expander" for the selected row.
        self.help = WrapLabel("")
        self.help.setTextFormat(Qt.TextFormat.RichText)
        self.help.setStyleSheet(f"color: {FG_DIM}; font-size: 11px; background: {BG_ELEV};"
                                f" border: 1px solid {BORDER_SOFT}; border-radius: 6px; padding: 8px 10px;")
        outer.addWidget(self.help)

        # Keep panes in step.
        self.body.horizontalScrollBar().valueChanged.connect(self.head.horizontalScrollBar().setValue)
        self.body.verticalScrollBar().valueChanged.connect(self.keys.verticalScrollBar().setValue)
        self.keys.verticalScrollBar().valueChanged.connect(self.body.verticalScrollBar().setValue)
        self.head.horizontalScrollBar().valueChanged.connect(self.body.horizontalScrollBar().setValue)

        # A plain closure, not the bound method: disconnecting a bound method
        # of an already-deleted QWidget raises inside PySide.
        bus = settings_bus()

        def _on(path: str) -> None:
            try:
                self._on_setting(path)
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
        self.select_row("tool_search")

    # ── helpers ─────────────────────────────────────────────────────
    def profile_name(self, col: int) -> str:
        profs = _profiles(read_settings())
        return str(profs[col].get("name", f"profile-{col}")) if 0 <= col < len(profs) else "?"

    @staticmethod
    def _structure(snap: dict) -> tuple:
        return tuple((p.get("name"), json_key(p.get("match"))) for p in _profiles(snap))

    def select_row(self, key: str) -> None:
        self._sel = key
        for k, kc in self._keycells.items():
            kc.selected(k == key)
        label, _, full = _COPY[key]
        r = _ROW_BY_KEY[key]
        paths = []
        if r.scope != "profile":
            paths.append(f"proxy.{key}")
        if r.scope != "global":
            paths.append(f"proxy.client_profiles[].{key}")
        self.help.setText(f"<b style='color:{FG}'>{label}</b>&nbsp;&nbsp;"
                          f"<span style='font-family:Consolas; color:{FG_MUTE}'>{' · '.join(paths)}</span>"
                          f"<br>{full}")

    # ── build ───────────────────────────────────────────────────────
    def rebuild(self) -> None:
        snap = read_settings()
        self._sig = self._structure(snap)
        self._reg_sig = tuple(_managed_registry())
        profs = _profiles(snap)
        ncols = 1 + len(profs)
        width = ncols * COL_W
        hpos = self.body.horizontalScrollBar().value()
        vpos = self.body.verticalScrollBar().value()

        # Header row.
        head = QWidget()
        head.setObjectName("mhead")
        head.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        head.setStyleSheet(f"QWidget#mhead {{ background: {BG_ELEV}; }}")
        hl = QHBoxLayout(head)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(0)
        hl.addWidget(self._global_header())
        for i, p in enumerate(profs):
            hl.addWidget(self._profile_header(i, p, len(profs)))
        pad = QWidget()
        pad.setFixedWidth(_SB)
        hl.addWidget(pad)
        head.setFixedSize(width + _SB, HEAD_H)

        # Key column + body.
        keys = QWidget()
        # Its last _SB pixels sit beside the body's horizontal scrollbar: paint
        # them like the scrollbar track instead of the default light palette.
        keys.setObjectName("mkeys")
        keys.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        keys.setStyleSheet(f"QWidget#mkeys {{ background: {BG_ELEV}; }}")
        kl = QVBoxLayout(keys)
        kl.setContentsMargins(0, 0, 0, 0)
        kl.setSpacing(0)
        body = QWidget()
        body.setObjectName("mbody")
        body.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        body.setStyleSheet(f"QWidget#mbody {{ background: {BG_CARD}; }}")
        bl = QVBoxLayout(body)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(0)
        self._cells = []
        self._keycells = {}
        total_h = sum(GROUP_H if isinstance(s, _Group) else ROW_H for s in _ROWS)
        keys.setFixedSize(KEY_W, total_h + _SB)
        body.setFixedSize(width, total_h)
        self.head.setWidget(head)
        self.keys.setWidget(keys)
        self.body.setWidget(body)
        h = min(total_h, MAX_BODY_H) + _SB
        self.keys.setFixedHeight(h)
        self.body.setFixedHeight(h)

        # ~90 cells of real widgets take most of a second: the rows are added
        # in event-loop slices (qt_bg.drive) so the page never freezes; a new
        # rebuild cancels one still in progress.
        def _rows():
            n = 0
            for spec in _ROWS:
                if isinstance(spec, _Group):
                    kl.addWidget(_group_band(spec, KEY_W, True))
                    bl.addWidget(_group_band(spec, width, False))
                    n = 0
                    yield
                    continue
                stripe = _ROW_A if n % 2 == 0 else _ROW_B
                n += 1
                kc = _KeyCell(self, spec, stripe)
                self._keycells[spec.key] = kc
                kl.addWidget(kc)
                rw = QWidget()
                rl = QHBoxLayout(rw)
                rl.setContentsMargins(0, 0, 0, 0)
                rl.setSpacing(0)
                cur = read_settings()
                self.syncing = True
                try:
                    for col in range(-1, len(profs)):
                        cell = _Cell(self, spec, col, stripe)
                        self._cells.append(cell)
                        rl.addWidget(cell)
                        cell.sync(cur)
                finally:
                    self.syncing = False
                rw.setFixedSize(width, ROW_H)
                bl.addWidget(rw)
                yield
            self.sync()
            if self._sel:
                self.select_row(self._sel)
            self.body.horizontalScrollBar().setValue(hpos)
            self.body.verticalScrollBar().setValue(vpos)

        from tray.qt_bg import drive
        prev = getattr(self, "_rows_drive", None)
        if prev is not None:
            prev.cancel()
        self._rows_drive = drive(_rows(), owner=self, budget_ms=25)

    def _global_header(self) -> QWidget:
        f = QFrame()
        f.setObjectName("hcell")
        f.setFixedSize(COL_W, HEAD_H)
        f.setStyleSheet(f"QFrame#hcell {{ background: {BG_ELEV}; border: none;"
                        f" border-bottom: 1px solid {BORDER}; border-right: 1px solid {BORDER}; }}")
        v = QVBoxLayout(f)
        v.setContentsMargins(12, 8, 8, 8)
        v.setSpacing(2)
        v.addWidget(_label("Global", size=12.5, bold=True))
        v.addWidget(_label("proxy.* · no profile matched", size=9.5, color=FG_MUTE, mono=True))
        f.setToolTip("The default for requests matching no profile, and the value every "
                     "profile inherits for a setting it leaves unset.")
        return f

    def _profile_header(self, i: int, p: dict, n: int) -> QWidget:
        f = QFrame()
        f.setObjectName("hcell")
        f.setFixedSize(COL_W, HEAD_H)
        f.setStyleSheet(f"QFrame#hcell {{ background: {BG_ELEV}; border: none;"
                        f" border-bottom: 1px solid {BORDER}; border-right: 1px solid {BORDER_SOFT}; }}")
        v = QVBoxLayout(f)
        v.setContentsMargins(12, 6, 6, 6)
        v.setSpacing(2)
        top = QHBoxLayout()
        top.setSpacing(6)
        badge = _label(f"{i + 1}", size=9.5, color=BG, bold=True)
        badge.setStyleSheet(badge.styleSheet() + f" background: {FG_DIM}; border-radius: 3px; padding: 0 4px;")
        badge.setToolTip(f"Match order: tried {['first', 'second', 'third'][i] if i < 3 else f'#{i + 1}'}")
        top.addWidget(badge)
        name = str(p.get("name", f"profile-{i}"))
        nl = _label("", size=12.5, bold=True)
        _elide(nl, name, COL_W - 74)
        nl.setToolTip(name)
        top.addWidget(nl, 1)
        btn = QToolButton()
        btn.setText("⋯")
        btn.setToolTip("Edit, reorder or remove this profile")
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        btn.setStyleSheet(f"QToolButton {{ color: {FG_DIM}; background: transparent; border: 1px solid transparent;"
                          f" border-radius: 4px; padding: 0 6px; font-size: 13px; }}"
                          f" QToolButton:hover {{ color: {FG}; border-color: {BORDER}; }}"
                          f" QToolButton::menu-indicator {{ image: none; width: 0; }}")
        menu = QMenu(btn)
        self._act(menu, "Edit name && match rule…", lambda: self._edit_profile(i))
        self._act(menu, "Duplicate", lambda: self._duplicate(i))
        menu.addSeparator()
        self._act(menu, "◀  Move earlier (higher priority)", lambda: self._move(i, -1), i > 0)
        self._act(menu, "▶  Move later", lambda: self._move(i, +1), i < n - 1)
        menu.addSeparator()
        self._act(menu, "Reset all overrides (inherit everything)", lambda: self._reset_all(i))
        self._act(menu, "Remove profile…", lambda: self._remove(i))
        btn.setMenu(menu)
        top.addWidget(btn)
        v.addLayout(top)

        m = p.get("match") or {}
        hdr, needle = str(m.get("header", "") or ""), str(m.get("contains", "") or "")
        if hdr and needle:
            ml = _label("", size=9.5, color=FG_MUTE, mono=True)
            _elide(ml, f"{hdr} ∋ {needle}", COL_W - 20)
            ml.setToolTip(f"Matches requests whose {hdr} header contains “{needle}” (case-insensitive).")
        else:
            ml = _label("⚠ match rule incomplete", size=10, color=WARN)
            ml.setToolTip("A profile needs both a header and a substring; until then it never matches.")
        v.addWidget(ml)
        f.mouseDoubleClickEvent = lambda _, i=i: self._edit_profile(i)  # type: ignore[assignment]
        return f

    @staticmethod
    def _act(menu: QMenu, text: str, fn: Callable[[], None], enabled: bool = True) -> None:
        a = QAction(text, menu)
        a.setEnabled(enabled)
        a.triggered.connect(fn)
        menu.addAction(a)

    # ── sync ────────────────────────────────────────────────────────
    def sync(self, snap: dict | None = None) -> None:
        snap = snap if snap is not None else read_settings()
        self.syncing = True
        try:
            for c in self._cells:
                c.sync(snap)
        finally:
            self.syncing = False

    def _on_setting(self, path: str) -> None:
        if not (path == "proxy" or path.startswith("proxy.")):
            return
        if self._pending:
            return
        self._pending = True
        QTimer.singleShot(0, self._apply_pending)

    def _apply_pending(self) -> None:
        self._pending = False
        try:
            snap = read_settings()
            if self._structure(snap) != self._sig:
                self.rebuild()
            else:
                self.sync(snap)
        except RuntimeError:
            pass   # widget torn down

    def tick(self) -> None:
        """Cheap periodic check: re-sync when the managed-tool registry changes
        (DocGraph host start/stop), which moves the 'All (N)' counts."""
        reg = tuple(_managed_registry())
        if reg != self._reg_sig:
            self._reg_sig = reg
            self.sync()

    # ── profile management ──────────────────────────────────────────
    def _save(self, profs: list[dict]) -> None:
        patch_settings("proxy.client_profiles", profs)

    def _add_profile(self) -> None:
        profs = copy.deepcopy(_profiles(read_settings()))
        d = _ProfileDialog(self, "Add Profile", {"match": {"header": "User-Agent"}},
                           {str(p.get("name", "")) for p in profs})
        if d.exec() != QDialog.DialogCode.Accepted:
            return
        name, match = d.result_fields()
        # Only what makes it a profile: every other key stays absent so it
        # inherits Global until set in its column.
        profs.append({"name": name, "match": match})
        self._save(profs)
        QTimer.singleShot(50, lambda: self.body.horizontalScrollBar().setValue(
            self.body.horizontalScrollBar().maximum()))

    def _edit_profile(self, i: int) -> None:
        profs = copy.deepcopy(_profiles(read_settings()))
        if not 0 <= i < len(profs):
            return
        taken = {str(p.get("name", "")) for j, p in enumerate(profs) if j != i}
        d = _ProfileDialog(self, "Edit Profile", profs[i], taken)
        if d.exec() != QDialog.DialogCode.Accepted:
            return
        name, match = d.result_fields()
        profs[i]["name"] = name
        profs[i]["match"] = {**(profs[i].get("match") or {}), **match}
        self._save(profs)

    def _duplicate(self, i: int) -> None:
        profs = copy.deepcopy(_profiles(read_settings()))
        if not 0 <= i < len(profs):
            return
        names = {str(p.get("name", "")) for p in profs}
        base = f"{profs[i].get('name', 'profile')}-copy"
        name, k = base, 2
        while name in names:
            name, k = f"{base}{k}", k + 1
        dup = copy.deepcopy(profs[i])
        dup["name"] = name
        profs.insert(i + 1, dup)
        self._save(profs)

    def _move(self, i: int, d: int) -> None:
        profs = copy.deepcopy(_profiles(read_settings()))
        j = i + d
        if 0 <= i < len(profs) and 0 <= j < len(profs):
            profs[i], profs[j] = profs[j], profs[i]
            self._save(profs)

    def _reset_all(self, i: int) -> None:
        profs = copy.deepcopy(_profiles(read_settings()))
        if not 0 <= i < len(profs):
            return
        nm = profs[i].get("name", f"profile-{i}")
        if QMessageBox.question(self, "Reset Overrides",
                                f"Drop every behavior override of '{nm}' so it inherits Global?") \
                != QMessageBox.StandardButton.Yes:
            return
        for k in PROFILE_KEYS:
            profs[i].pop(k, None)
        self._save(profs)

    def _remove(self, i: int) -> None:
        profs = copy.deepcopy(_profiles(read_settings()))
        if not 0 <= i < len(profs):
            return
        nm = profs[i].get("name", f"profile-{i}")
        if QMessageBox.question(self, "Remove Profile", f"Delete profile '{nm}'?") \
                != QMessageBox.StandardButton.Yes:
            return
        del profs[i]
        self._save(profs)


def json_key(v: Any) -> str:
    import json
    try:
        return json.dumps(v, sort_keys=True)
    except Exception:
        return repr(v)


def build_behavior_matrix() -> BehaviorMatrix:
    return BehaviorMatrix()
