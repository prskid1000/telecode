"""Qt-based tray launcher. Runs in a daemon thread started by main.py.

Architecture:
  - Qt (QApplication, QSystemTrayIcon, SettingsWindow) lives on its own
    daemon thread. All GUI work happens there.
  - Telegram bot lives on the main thread (run_polling + asyncio loop).
  - Menu + window actions that need to call async code dispatch via
    asyncio.run_coroutine_threadsafe(coro, bot_loop).
  - Quit signals the bot via bot_app.stop_running() scheduled on the loop.

One entry point: `start_tray_in_thread(bot_app, bot_loop)`. Called from
main.py:_post_init once the Telegram application is up.
"""
from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

log = logging.getLogger("telecode.tray")


def start_tray_in_thread(bot_app, bot_loop: asyncio.AbstractEventLoop) -> threading.Thread:
    """Spawn the Qt tray + window on a daemon thread. Returns the thread.
    The bot process keeps running on the main thread as usual."""
    def _go():
        try:
            _run_qt(bot_app, bot_loop)
        except Exception:
            log.exception("Qt thread crashed")
    t = threading.Thread(target=_go, daemon=True, name="telecode-qt")
    t.start()
    return t


def _set_app_user_model_id(app_id: str) -> None:
    """Give this process its own taskbar identity. Without it Windows groups
    the window under pythonw.exe and shows that exe's generic icon."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception:
        pass


def _run_qt(bot_app, bot_loop: asyncio.AbstractEventLoop) -> None:
    log.info("tray: Qt thread starting")
    # The UI thread gets above-normal priority: with the CPU pegged by other
    # programs, Windows otherwise left it unscheduled for 300-700 ms while
    # every thread of ours was idle (seen by the stall watchdog).
    if sys.platform == "win32":
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            k32.SetThreadPriority(k32.GetCurrentThread(), 1)   # THREAD_PRIORITY_ABOVE_NORMAL
        except Exception:
            pass
    # Import Qt only inside the thread that'll own it — keeps qApp bound here.
    from PySide6.QtCore import Qt, QCoreApplication
    from PySide6.QtGui import QIcon, QPixmap, QAction
    from PySide6.QtWidgets import QApplication, QSystemTrayIcon, QMenu

    from tray.qt_theme import QSS
    from tray.qt_window import SettingsWindow
    from tray import icon as icon_factory
    from tray.qt_helpers import schedule, read_settings, get_path, build_status, humanize, format_protocol

    # Qt wants high-DPI attributes set before QApplication is instantiated
    QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_EnableHighDpiScaling, True)

    _set_app_user_model_id("Telecode.Tray")
    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setApplicationName("telecode")
    app.setQuitOnLastWindowClosed(False)
    app.setStyleSheet(QSS)

    # Main window (hidden at start — shown by tray click). Built right after
    # the tray icon is shown, from the event loop, so the icon never waits on
    # it (its first build loads fonts: ~0.5-1 s). A click before then builds
    # it on the spot.
    _win: list = []

    def _window() -> SettingsWindow:
        if not _win:
            _win.append(SettingsWindow(bot_app, bot_loop))
        return _win[0]

    # Pages are built lazily, so install the MCP live start/stop hook now —
    # otherwise the tray menu's MCP → Enabled would only take effect after a
    # restart unless the MCP page had been opened first.
    from tray.qt_sections import _mcp_live_start
    _mcp_live_start()

    # Tray icon — render our PIL bolt to a QPixmap
    def _make_qicon() -> QIcon:
        pil = icon_factory.make_icon(size=64)
        from io import BytesIO
        buf = BytesIO()
        pil.save(buf, format="PNG")
        pm = QPixmap()
        # Auto-detect from PNG magic bytes — passing a format arg here triggers
        # a PySide6 overload-resolution bug on some versions ("called with
        # wrong argument values") even though the stubs allow bytes.
        pm.loadFromData(buf.getvalue())
        return QIcon(pm)

    def _make_window_qicon() -> QIcon:
        # Multi-size so the taskbar / Alt+Tab pick a crisp frame at any DPI.
        from io import BytesIO
        qi = QIcon()
        for size in (16, 24, 32, 48, 64, 128, 256):
            buf = BytesIO()
            icon_factory.make_icon(size=size).save(buf, format="PNG")
            pm = QPixmap()
            pm.loadFromData(buf.getvalue())
            qi.addPixmap(pm)
        return qi

    # Taskbar / Alt+Tab icon for every window (the tray icon alone doesn't do it).
    app.setWindowIcon(_make_window_qicon())

    tray = QSystemTrayIcon(_make_qicon(), app)
    tray.setToolTip("telecode")

    menu = QMenu()
    menu.setStyleSheet(QSS)

    def _sched(coro_factory):
        try:
            schedule(bot_loop, coro_factory())
        except Exception as exc:
            log.warning("schedule: %s", exc)

    # ── Llama submenu ────────────────────────────────────────────────
    llama_menu = menu.addMenu("⬡ Llama")
    llama_header = QAction("Disabled", llama_menu); llama_header.setEnabled(False)
    llama_model  = QAction("Model: —", llama_menu); llama_model.setEnabled(False)
    llama_menu.addAction(llama_header)
    llama_menu.addAction(llama_model)
    # Auto-start is a launch preference, not a quick action: it lives only on
    # the llama.cpp page (Lifecycle → Auto-Start On Launch).
    llama_menu.addSeparator()
    load_action    = QAction("Load Now",   llama_menu)
    unload_action  = QAction("Unload",     llama_menu)
    restart_action = QAction("Restart",    llama_menu)
    def _load():
        async def _do():
            from process import get_supervisor
            from llamacpp import config as cfg
            sup = await get_supervisor()
            await sup.ensure_model(cfg.default_model())
        _sched(_do)
    def _unload():
        async def _do():
            from process import get_supervisor
            sup = await get_supervisor()
            await sup.stop()
        _sched(_do)
    def _restart():
        async def _do():
            from process import get_supervisor
            sup = await get_supervisor()
            await sup.stop()
            await sup.start_default()
        _sched(_do)
    load_action.triggered.connect(_load)
    unload_action.triggered.connect(_unload)
    restart_action.triggered.connect(_restart)
    llama_menu.addAction(load_action)
    llama_menu.addAction(unload_action)
    llama_menu.addAction(restart_action)

    # ── Proxy submenu ────────────────────────────────────────────────
    proxy_menu = menu.addMenu("⬡ Proxy")
    proxy_header = QAction("Disabled", proxy_menu); proxy_header.setEnabled(False)
    proxy_protos = QAction("Protocols: —", proxy_menu); proxy_protos.setEnabled(False)
    proxy_menu.addAction(proxy_header)
    proxy_menu.addAction(proxy_protos)
    proxy_menu.addSeparator()
    # Status only: every setting is edited in one place (its settings page);
    # the menu just reports. Proxy → Debug Logging changes this one.
    proxy_debug = QAction("Debug logging: off", proxy_menu); proxy_debug.setEnabled(False)
    proxy_menu.addAction(proxy_debug)

    # ── MCP submenu ──────────────────────────────────────────────────
    mcp_menu = menu.addMenu("⬡ MCP")
    mcp_header = QAction("Disabled", mcp_menu); mcp_header.setEnabled(False)
    mcp_tools  = QAction("Tools: 0", mcp_menu); mcp_tools.setEnabled(False)
    mcp_menu.addAction(mcp_header)
    mcp_menu.addAction(mcp_tools)
    # Status only (the header above) — MCP → Enabled is the one switch.

    # ── Bot submenu ──────────────────────────────────────────────────
    bot_menu = menu.addMenu("⬢ Bot")
    bot_status   = QAction("Status: —",        bot_menu); bot_status.setEnabled(False)
    bot_sessions = QAction("Sessions: 0 / 0",  bot_menu); bot_sessions.setEnabled(False)
    bot_group    = QAction("Group: —",         bot_menu); bot_group.setEnabled(False)
    bot_users    = QAction("Allowed Users: 0", bot_menu); bot_users.setEnabled(False)
    bot_menu.addAction(bot_status)
    bot_menu.addAction(bot_sessions)
    bot_menu.addAction(bot_group)
    bot_menu.addAction(bot_users)
    bot_menu.addSeparator()
    bot_start_action   = QAction("▶ Start Bot",  bot_menu)
    bot_stop_action    = QAction("Stop Bot",           bot_menu)
    bot_restart_action = QAction("Restart Bot",        bot_menu)
    def _bot_start():
        async def _do():
            from bot.supervisor import get_supervisor
            sup = get_supervisor()
            if sup:
                await sup.start()
        _sched(_do)
    def _bot_stop():
        async def _do():
            from bot.supervisor import get_supervisor
            sup = get_supervisor()
            if sup:
                await sup.stop()
        _sched(_do)
    def _bot_restart():
        async def _do():
            from bot.supervisor import get_supervisor
            sup = get_supervisor()
            if sup:
                await sup.restart()
        _sched(_do)
    bot_start_action.triggered.connect(_bot_start)
    bot_stop_action.triggered.connect(_bot_stop)
    bot_restart_action.triggered.connect(_bot_restart)
    bot_menu.addAction(bot_start_action)
    bot_menu.addAction(bot_stop_action)
    bot_menu.addAction(bot_restart_action)

    menu.addSeparator()

    # Open settings (default left-click action)
    open_settings_action = QAction("Open Settings Window", menu)
    open_settings_action.triggered.connect(lambda: _window().toggle_visibility())
    menu.addAction(open_settings_action)
    menu.setDefaultAction(open_settings_action)

    def _open_proxy_page(path: str):
        import webbrowser
        settings = read_settings()
        host = get_path(settings, "proxy.host", "127.0.0.1")
        if host == "0.0.0.0": host = "127.0.0.1"
        port = get_path(settings, "proxy.port", 1235)
        webbrowser.open(f"http://{host}:{port}{path}")

    # Launchers for TeleDesign and TeleLab (the shared top bar switches Team · Tasks · Design · TeleLab).
    open_ui_action = QAction("Open Web UI (TeleDesign)", menu)
    open_ui_action.triggered.connect(lambda: _open_proxy_page("/design"))
    menu.addAction(open_ui_action)

    open_lab_action = QAction("Open TeleLab (Weights && LoRAs)", menu)
    open_lab_action.triggered.connect(lambda: _open_proxy_page("/lab"))
    menu.addAction(open_lab_action)

    def _open_docgraph_ui():
        import webbrowser
        settings = read_settings()
        host = get_path(settings, "docgraph.host.host", "127.0.0.1") or "127.0.0.1"
        if host == "0.0.0.0":
            host = "127.0.0.1"
        port = get_path(settings, "docgraph.host.port", 5500) or 5500
        webbrowser.open(f"http://{host}:{port}")

    open_docgraph_action = QAction("Open Index Manager", menu)
    open_docgraph_action.triggered.connect(_open_docgraph_ui)
    open_docgraph_action.setVisible(False)
    menu.addAction(open_docgraph_action)

    menu.addSeparator()

    quit_action = QAction("Quit Telecode", menu)
    def _quit():
        log.info("tray: quit requested")
        # settings are written behind: put the last edit on disk before exiting
        # (the one place a short wait on the Qt thread is right — we are leaving)
        try:
            from tray.qt_helpers import flush_settings
            flush_settings(3.0)
        except Exception as exc:
            log.warning("settings flush at quit: %s", exc)
        # Signal the async main loop to shut down via the stored stop hook.
        try:
            stop_fn = bot_app.bot_data.get("_request_stop")
            if stop_fn:
                schedule(bot_loop, stop_fn())
        except Exception as exc:
            log.warning("request_stop: %s", exc)
        # Tear down Qt on this thread
        tray.hide()
        app.quit()
        # Hard-stop watchdog: if graceful shutdown is still hanging after 5 s
        # (stuck HTTP long-poll, blocked await in _post_shutdown, deadlock,
        # …) force-exit. os._exit() releases our Windows Job Object handle,
        # so every child process bound via proc_group (llama-server, Tailscale
        # funnels, PTY-driven CLIs) is kernel-reaped automatically.
        # While llama-server's conversations are being written to disk the 5 s start again (40 s at most).
        def _nuke() -> None:
            import time
            from process import supervisor_saving
            hard = time.monotonic() + 40.0
            limit = time.monotonic() + 5.0
            while time.monotonic() < min(limit, hard):
                time.sleep(0.2)
                if supervisor_saving():
                    limit = time.monotonic() + 5.0
            log.warning("tray: graceful shutdown timed out — forcing os._exit(0)")
            os._exit(0)
        threading.Thread(target=_nuke, name="quit-timer").start()
    quit_action.triggered.connect(_quit)
    menu.addAction(quit_action)

    tray.setContextMenu(menu)
    from tray import qt_stall
    menu.aboutToShow.connect(lambda: qt_stall.set_modal(True))
    menu.aboutToHide.connect(lambda: qt_stall.set_modal(False))

    # Left click → toggle window
    def _on_activated(reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:  # left click
            w = _window()
            w.toggle_visibility()
            if w.isVisible():
                _update_timer_cadence()
                _refresh_info()
    tray.activated.connect(_on_activated)

    # ── Live menu labels ─────────────────────────────────────────────
    from PySide6.QtCore import QTimer
    menu_timer = QTimer()
    _IDLE_POLL_MS = 30000
    _ACTIVE_POLL_MS = 2000
    menu_timer.setInterval(_IDLE_POLL_MS)

    def _ui_active() -> bool:
        win = _win[0] if _win else None
        return bool(menu.isVisible() or (win is not None and win.isVisible()))

    def _update_timer_cadence() -> None:
        want_ms = _ACTIVE_POLL_MS if _ui_active() else _IDLE_POLL_MS
        if menu_timer.interval() != want_ms:
            menu_timer.setInterval(want_ms)

    menu.aboutToShow.connect(lambda: (_update_timer_cadence(), _refresh_info()))
    menu.aboutToHide.connect(_update_timer_cadence)

    # Everything _refresh_info shows is gathered on the tray's worker pool (status of llama / proxy / MCP / sessions, settings, the
    # bot snapshot, DocGraph's status, which makes an HTTP request): on the Qt thread these blocked the UI for up to 4 s while the
    # machine was busy. Only changed labels and tooltips are pushed to Qt/Win32 (skipping redundant Shell_NotifyIconW IPC calls).
    _ui_cache: dict[str, Any] = {}

    def _set_cached(key: str, fn, val) -> None:
        if _ui_cache.get(key) != val:
            _ui_cache[key] = val
            fn(val)

    def _gather() -> dict:
        active = _ui_active()
        snap: dict = {"st": build_status(), "settings": read_settings(), "bot": {}, "dg_alive": False}
        try:
            from bot.supervisor import status_snapshot as _bot_snap
            snap["bot"] = _bot_snap()
        except Exception:
            pass
        if active:
            try:
                from docgraph.process import status_snapshot as _dg_status
                snap["dg_alive"] = bool(_dg_status().get("host", {}).get("alive"))
            except Exception:
                pass
        return snap

    def _refresh_info():
        _update_timer_cadence()
        if menu.isVisible():
            return
        from tray.qt_bg import run_in_bg
        run_in_bg(_gather, lambda snap, err: _apply_info(snap) if err is None and snap else None,
                  key="tray-menu-info", name="tray menu info")

    def _apply_info(snap: dict):
        if menu.isVisible():
            return
        st = snap["st"]
        llama = st.get("llama") or {}
        proxy = st.get("proxy") or {}
        mcp   = st.get("mcp")   or {}
        sessions = st.get("sessions") or []
        settings = snap["settings"]

        # ── Llama ────────────────────────────────────────────────────
        alive_bool = bool(llama.get("alive"))
        llama_enabled = bool(llama.get("enabled"))
        if llama_enabled:
            _set_cached("llama_title", llama_menu.setTitle, f"⬢ Llama: {llama.get('active_model') or 'Idle'}" if alive_bool else "⬡ Llama: Idle")
            _set_cached("llama_hdr", llama_header.setText, "Running" if alive_bool else "Idle")
        else:
            _set_cached("llama_title", llama_menu.setTitle, "⬡ Llama: Disabled")
            _set_cached("llama_hdr", llama_header.setText, "Disabled")
        _set_cached("llama_model", llama_model.setText, f"Model: {llama.get('active_model') or llama.get('default_model') or '—'}")
        _set_cached("llama_load", load_action.setEnabled, llama_enabled and not alive_bool)
        _set_cached("llama_unload", unload_action.setEnabled, llama_enabled and alive_bool)
        _set_cached("llama_restart", restart_action.setEnabled, llama_enabled and alive_bool)

        # ── Proxy ────────────────────────────────────────────────────
        if proxy.get("enabled"):
            protos = ", ".join(format_protocol(p) for p in proxy.get("protocols", []))
            _set_cached("proxy_title", proxy_menu.setTitle, f"⬢ Proxy: :{proxy.get('port', '?')}")
            _set_cached("proxy_hdr", proxy_header.setText, f"Port :{proxy.get('port', '?')}")
            _set_cached("proxy_protos", proxy_protos.setText, f"Protocols: {protos or '—'}")
        else:
            _set_cached("proxy_title", proxy_menu.setTitle, "⬡ Proxy: Disabled")
            _set_cached("proxy_hdr", proxy_header.setText, "Disabled")
            _set_cached("proxy_protos", proxy_protos.setText, "Protocols: —")
        _set_cached("proxy_dbg", proxy_debug.setText, "Debug logging: " + ("on" if get_path(settings, "proxy.debug", False) else "off"))

        # ── MCP ──────────────────────────────────────────────────────
        if mcp.get("enabled"):
            n_tools = len(mcp.get("registered_tools", []))
            _set_cached("mcp_title", mcp_menu.setTitle, f"⬢ MCP: :{mcp.get('port', '?')}")
            _set_cached("mcp_hdr", mcp_header.setText, f"Port :{mcp.get('port', '?')}")
            _set_cached("mcp_tools", mcp_tools.setText, f"Tools: {n_tools}")
        else:
            _set_cached("mcp_title", mcp_menu.setTitle, "⬡ MCP: Disabled")
            _set_cached("mcp_hdr", mcp_header.setText, "Disabled")
            _set_cached("mcp_tools", mcp_tools.setText, "Tools: 0")

        # ── Bot ──────────────────────────────────────────────────────
        bot_snap = snap["bot"] or {}
        bot_alive = bool(bot_snap.get("alive"))
        bot_busy  = bool(bot_snap.get("busy"))
        bot_err   = bot_snap.get("last_error") or ""
        if bot_alive:
            _set_cached("bot_title", bot_menu.setTitle, "⬢ Bot: polling")
            _set_cached("bot_status", bot_status.setText, "Status: polling")
        elif bot_err:
            _set_cached("bot_title", bot_menu.setTitle, "⬡ Bot: error")
            _set_cached("bot_status", bot_status.setText, f"Status: error — {bot_err[:60]}")
        else:
            _set_cached("bot_title", bot_menu.setTitle, "⬡ Bot: stopped")
            _set_cached("bot_status", bot_status.setText, "Status: stopped")
        _set_cached("bot_start", bot_start_action.setEnabled, not bot_alive and not bot_busy)
        _set_cached("bot_stop", bot_stop_action.setEnabled, bot_alive and not bot_busy)
        _set_cached("bot_restart", bot_restart_action.setEnabled, bot_alive and not bot_busy)
        alive = sum(1 for s in sessions if s.get("alive"))
        _set_cached("bot_sessions", bot_sessions.setText, f"Sessions: {alive} / {len(sessions)}")
        group_id = get_path(settings, "telegram.group_id", "—")
        _set_cached("bot_group", bot_group.setText, f"Group: {group_id}")
        allowed = get_path(settings, "telegram.allowed_user_ids", []) or []
        _set_cached("bot_users", bot_users.setText, f"Allowed Users: {len(allowed)}")

        # ── DocGraph: surface the "Open UI" link only when host is alive ──
        _set_cached("dg_vis", open_docgraph_action.setVisible, bool(snap["dg_alive"]))

        # Tray hover tooltip — only push to Qt/Shell_NotifyIconW when changed.
        tooltip_lines: list[str] = ["telecode"]
        if llama.get("enabled"):
            if alive_bool and llama.get("active_model"):
                tooltip_lines.append(f"Llama: {llama['active_model']} (alive)")
            else:
                tooltip_lines.append("Llama: stopped")
        if proxy.get("enabled"):
            tooltip_lines.append(
                f"Proxy :{proxy.get('port', '?')} · {', '.join(proxy.get('protocols') or [])}"
            )
        if mcp.get("enabled"):
            n_tools = len(mcp.get("registered_tools", []))
            tooltip_lines.append(f"MCP :{mcp.get('port', '?')} · {n_tools} tools")
        tooltip_lines.append(f"Sessions: {alive} / {len(sessions)}")
        _set_cached("tooltip", tray.setToolTip, "\n".join(tooltip_lines))

    menu_timer.timeout.connect(_refresh_info)
    menu_timer.start()
    _refresh_info()

    tray.show()
    log.info("tray: icon shown (visible=%s, supported=%s)",
             tray.isVisible(), QSystemTrayIcon.isSystemTrayAvailable())

    QTimer.singleShot(0, _window)

    # Block this thread on the Qt event loop
    app.exec()
    log.info("tray: Qt loop exited")
    # Never return from here. Returning drops this frame's Qt objects (the application, the tray icon, the menu, the
    # window) in whatever order the interpreter picks, and a QApplication destroyed before the widgets and pixmaps
    # that need it is an access violation in Qt6Gui.dll (seen at every tray quit, in the middle of the shutdown of
    # the main thread). Parked, the frame keeps them alive until the process exits; the thread is a daemon, so it
    # does not hold the exit up.
    threading.Event().wait()
