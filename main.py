"""Telecode — entry point."""
import asyncio
import logging
import os
import shutil
import subprocess
import sys
import threading

# PYTHONDONTWRITEBYTECODE is set machine-wide here. Without .pyc files every
# start compiled telecode and its packages (mcp, aiohttp, PySide6 glue...) from
# source, holding the GIL for seconds - a frozen tray and a ~60 s start. Telecode
# writes its cache once per changed file; the global setting stays untouched.
sys.dont_write_bytecode = False

from telegram.ext import (
    Application, CommandHandler, MessageHandler,
    CallbackQueryHandler, filters,
)

import config
from sessions.manager import SessionManager
from voice.health import get_status as voice_status
from bot.handlers import (
    cmd_start, cmd_help, cmd_new, cmd_stop,
    cmd_settings, cmd_key,
    handle_callback, handle_text, handle_voice_msg, handle_document,
    handle_forum_topic_closed, normalize_mention,
)
from bot.design_handlers import cmd_design, start_design_notifier
from bot.approval_handlers import (CALLBACK_PATTERN as APPROVAL_CB, handle_approval_callback,
                                   handle_approval_reply, start_approval_notifier)
from bot.rate import set_session_manager
from proxy.server import start_proxy_background
from mcp_server.server import start_mcp_background
from llamacpp import config as llama_cfg
from process import get_supervisor, shutdown_supervisor
from tray.app import start_tray_in_thread


# Per-subsystem log files. Each value is the prefix that logger names must
# start with to land in the file. A single Filter dispatches by name so we
# don't have to attach handlers to every individual logger.
_SUB_LOGS = {
    "proxy.log":     ("telecode.proxy", "telecode.runtime_state", "telecode.web_search"),
    "mcp.log":       ("telecode.mcp_server",),
    "bot.log":       ("telecode.handlers", "telecode.live", "telecode.rate",
                      "telecode.topic_manager"),
    "voice.log":     ("telecode.voice",),
    "docgraph.log":  ("telecode.docgraph",),
}


class _PrefixFilter(logging.Filter):
    """Pass records whose logger name starts with any of `prefixes`."""
    def __init__(self, prefixes: tuple[str, ...]) -> None:
        super().__init__()
        self._prefixes = prefixes

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: D401
        return any(record.name == p or record.name.startswith(p + ".")
                   for p in self._prefixes)


def _rotate_previous_logs() -> None:
    """Rotate every per-subsystem log (telecode/llama/proxy/mcp/bot/voice) to
    .prev so traces from the previous run survive a restart. Also prunes old
    proxy_full_*.json dumps. Best-effort — skips files held by other processes."""
    import glob
    logs_dir = config.logs_dir()
    if not os.path.isdir(logs_dir):
        return
    basenames = ["telecode.log", "llama.log"] + list(_SUB_LOGS.keys())
    for basename in basenames:
        current = os.path.join(logs_dir, basename)
        prev = os.path.join(logs_dir, f"{basename}.prev")
        if os.path.exists(current):
            try:
                if os.path.exists(prev):
                    os.unlink(prev)
                os.replace(current, prev)
            except OSError:
                pass  # locked (e.g. llama-server still writing) — append mode continues
    for path in glob.glob(os.path.join(logs_dir, "proxy_full_*.json")):
        try:
            os.unlink(path)
        except OSError:
            pass


def _setup_logging() -> None:
    os.makedirs(config.logs_dir(), exist_ok=True)
    _rotate_previous_logs()
    handlers = []
    # Stream handler — only if stdout is available (not pythonw)
    if sys.stdout is not None:
        try:
            _utf8_stdout = open(sys.stdout.fileno(), mode='w', encoding='utf-8', closefd=False)
            handlers.append(logging.StreamHandler(_utf8_stdout))
        except (AttributeError, OSError):
            pass  # pythonw or no console
    file_handler = logging.FileHandler(
        os.path.join(config.logs_dir(), "telecode.log"), encoding="utf-8"
    )
    handlers.append(file_handler)
    # A dependency may install a handler on the root logger during imports
    # (e.g. RichHandler). plain basicConfig() is then a no-op and telecode.log
    # never receives records — force=True replaces the root configuration.
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )

    # Per-subsystem files. Records still propagate to root (telecode.log) so
    # the unified log keeps everything; these dedicated files just give a
    # focused view (proxy noise vs. bot noise vs. voice noise).
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    root = logging.getLogger()
    for basename, prefixes in _SUB_LOGS.items():
        h = logging.FileHandler(
            os.path.join(config.logs_dir(), basename), encoding="utf-8"
        )
        h.setFormatter(fmt)
        h.addFilter(_PrefixFilter(prefixes))
        root.addHandler(h)


def _install_crash_handlers(log: logging.Logger) -> None:
    """Route uncaught exceptions and unhandled asyncio task exceptions into
    the log file. Under pythonw (no stderr) this is the only place an
    unexpected traceback can land — without it a silent crash just stops the
    process with no trace."""
    def _sys_excepthook(exc_type, exc_value, exc_tb):
        if issubclass(exc_type, KeyboardInterrupt):
            return  # normal Ctrl+C exit
        log.critical("Uncaught exception", exc_info=(exc_type, exc_value, exc_tb))
    sys.excepthook = _sys_excepthook

    try:
        import threading
        def _thread_excepthook(args):
            log.critical(
                "Uncaught thread exception in %s",
                getattr(args.thread, "name", "?"),
                exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
            )
        threading.excepthook = _thread_excepthook
    except Exception:
        pass


def _install_asyncio_exception_handler(log: logging.Logger) -> None:
    """Attach a loop-level handler so exceptions from tasks scheduled with
    ensure_future that never get awaited still land in telecode.log. Must be
    called from inside a running loop (uses ``get_running_loop`` so we don't
    accidentally bind to a non-running default loop on 3.12+)."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    def _handler(_loop, context):
        exc = context.get("exception")
        message = context.get("message", "asyncio error")
        if exc is not None:
            log.error("Asyncio: %s", message, exc_info=exc)
        else:
            log.error("Asyncio: %s (context=%r)", message, context)
    loop.set_exception_handler(_handler)


def _start_tailscale_funnels(log: logging.Logger) -> list[subprocess.Popen]:
    """Start Tailscale Funnel subprocesses for proxy and MCP server.

    Returns list of Popen objects (empty if tailscale not found).
    Processes die automatically when the parent exits.
    """
    if not shutil.which("tailscale"):
        log.warning("Tailscale not found on PATH — HTTPS funnel not available. "
                     "Install Tailscale for external HTTPS access.")
        return []

    # Get the machine's Tailscale FQDN for logging the HTTPS URL
    ts_domain = ""
    try:
        cmd = ["tailscale", "status", "--json"]
        if sys.platform == "win32":
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=5,
                                    creationflags=subprocess.CREATE_NO_WINDOW)
        else:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        if result.returncode == 0:
            import json
            status = json.loads(result.stdout)
            ts_domain = status.get("Self", {}).get("DNSName", "").rstrip(".")
    except Exception as exc:
        log.warning("Could not resolve Tailscale FQDN (%s: %s); funnels will still start.",
                    type(exc).__name__, exc)

    funnels: list[subprocess.Popen] = []
    # Each entry: (https_port, local_port, label)
    # Funnel at root (no --set-path) so paths like /v1/messages arrive unchanged.
    routes: list[tuple[int, int, str]] = []

    if config.get_nested("proxy.enabled", False):
        port = int(config.get_nested("proxy.port", 1235))
        routes.append((443, port, "proxy"))

    if config.get_nested("mcp_server.enabled", False):
        port = int(config.get_nested("mcp_server.port", 1236))
        routes.append((8443, port, "mcp"))

    from process import bind_to_lifetime_job
    for https_port, local_port, label in routes:
        try:
            cmd = ["tailscale", "funnel", "--bg", "--https", str(https_port), str(local_port)]
            if sys.platform == "win32":
                proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                        creationflags=subprocess.CREATE_NO_WINDOW)
            else:
                proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            # Bind to the kill-on-close job so the OS reaps this if we die.
            bind_to_lifetime_job(proc.pid, proc=proc)
            funnels.append(proc)
            port_suffix = "" if https_port == 443 else f":{https_port}"
            url = f"https://{ts_domain}{port_suffix}" if ts_domain else f"<tailscale>{port_suffix}"
            log.info("Tailscale Funnel (%s): %s -> localhost:%d (pid %d)", label, url, local_port, proc.pid)
        except Exception as exc:
            log.warning("Failed to start Tailscale Funnel for %s: %s", label, exc)

    return funnels


async def _preload_one(supervisor, model: str, log) -> None:
    try:
        active = await supervisor.ensure_model(model)
        log.info("llama.cpp: preloaded '%s'", active)
    except Exception as exc:
        log.error("llama.cpp: preload '%s' failed: %s", model, exc)


_STOP_EVENT: asyncio.Event | None = None


async def request_stop() -> None:
    """Signal the main loop to begin shutdown. Called from the tray quit action."""
    if _STOP_EVENT is not None:
        _STOP_EVENT.set()


async def _async_main(token: str) -> None:
    global _STOP_EVENT
    log = logging.getLogger("telecode.main")
    _STOP_EVENT = asyncio.Event()
    _install_asyncio_exception_handler(log)

    os.makedirs(os.path.dirname(config.store_path()) or ".", exist_ok=True)
    log.info("Store path: %s", config.store_path())

    for w in config.validate():
        log.warning(w)

    # Build Application — lifecycle managed manually so the bot is optional.
    # initialize() is deferred to BotSupervisor.start() because it calls
    # bot.get_me() against api.telegram.org and would block offline boot.
    app = Application.builder().token(token).build()

    mgr = SessionManager()
    app.bot_data["session_manager"] = mgr
    set_session_manager(mgr)

    # Store stop hook so tray can signal shutdown without importing main.
    app.bot_data["_request_stop"] = request_stop

    # Register handlers (active regardless of whether polling is running).
    # Replies to an approval's "Edit & approve" prompt (ForceReply) — ahead of
    # everything; a reply that is not to one of those prompts passes through.
    app.add_handler(MessageHandler(filters.TEXT & filters.REPLY, handle_approval_reply), group=-2)
    app.add_handler(MessageHandler(filters.TEXT, normalize_mention), group=-1)
    app.add_handler(CommandHandler("start",    cmd_start))
    app.add_handler(CommandHandler("help",     cmd_help))
    app.add_handler(CommandHandler("new",      cmd_new))
    app.add_handler(CommandHandler("stop",     cmd_stop))
    app.add_handler(CommandHandler("settings", cmd_settings))
    app.add_handler(CommandHandler("key",      cmd_key))
    app.add_handler(CommandHandler("design",   cmd_design))
    start_design_notifier(app)
    # Approvals inbox buttons (apv:a|e|r:<id>) — before the catch-all callback handler.
    app.add_handler(CallbackQueryHandler(handle_approval_callback, pattern=APPROVAL_CB))
    start_approval_notifier(app)
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.StatusUpdate.FORUM_TOPIC_CLOSED, handle_forum_topic_closed))
    app.add_handler(MessageHandler(filters.Document.ALL,           handle_document))
    app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO,  handle_voice_msg))
    app.add_handler(MessageHandler(filters.TEXT, handle_text))

    # BotSupervisor — manages optional start/stop/restart of Telegram polling.
    from bot.supervisor import BotSupervisor, set_supervisor
    bot_sup = BotSupervisor(app, mgr)
    set_supervisor(bot_sup)
    app.bot_data["_bot_supervisor"] = bot_sup

    vs = voice_status()
    log.info("Voice: STT=%s (lazy)", "configured" if vs.stt_configured else "disabled")

    if llama_cfg.enabled():
        try:
            supervisor = await get_supervisor()
            app.bot_data["_llama_supervisor"] = supervisor
            preload = list(llama_cfg.preload_models())
            if llama_cfg.auto_start():
                from llamacpp import state as llama_state
                remembered = llama_state.last_active_model()
                if remembered and remembered in llama_cfg.models():
                    preload.insert(0, remembered)
                    log.info("llama.cpp: auto_start → loading remembered '%s'", remembered)
                else:
                    preload.insert(0, llama_cfg.default_model())
            preload = list(dict.fromkeys(p for p in preload if p))
            for model in preload:
                asyncio.ensure_future(_preload_one(supervisor, model, log))
            if not preload:
                log.info("llama.cpp: lazy mode — model loads on first request")
        except Exception as exc:
            log.error("llama-server supervisor init failed: %s", exc, exc_info=True)

    try:
        runner = await start_proxy_background()
        if runner:
            app.bot_data["_proxy_runner"] = runner
    except Exception as exc:
        log.error("Proxy startup failed: %s", exc, exc_info=True)

    try:
        loop = asyncio.get_running_loop()
        app.bot_data["_tray_thread"] = start_tray_in_thread(app, loop)
    except Exception as exc:
        log.error("Tray startup failed: %s", exc, exc_info=True)

    try:
        mcp_thread = start_mcp_background(config.mcp_server_host(), config.mcp_server_port())
        if mcp_thread:
            app.bot_data["_mcp_thread"] = mcp_thread
    except Exception as exc:
        log.error("MCP server startup failed: %s", exc, exc_info=True)

    try:
        funnels = _start_tailscale_funnels(log)
        if funnels:
            app.bot_data["_tailscale_funnels"] = funnels
    except Exception as exc:
        log.error("Tailscale funnel startup failed: %s", exc, exc_info=True)

    try:
        from docgraph.process import autostart_all as docgraph_autostart
        await docgraph_autostart()
    except Exception as exc:
        log.error("DocGraph auto-start failed: %s", exc, exc_info=True)

    # Auto-start Telegram bot only when configured and (presumably) online.
    if config.telegram_auto_start():
        try:
            await bot_sup.start()
        except Exception as exc:
            log.error("Telegram bot auto-start failed (no internet?): %s", exc)
    else:
        log.info("Telegram bot: auto_start=false — start manually via tray")

    log.info("Telecode running. Stop via tray or Ctrl+C.")
    try:
        await _STOP_EVENT.wait()
    except (asyncio.CancelledError, Exception):
        pass

    log.info("Shutdown signal received.")

    # ── Shutdown (mirrors old _post_shutdown) ─────────────────────────
    # llama-server first (next to DocGraph): its conversations are saved to disk before the kill, and the tray's quit
    # timer ends the process soon after the rest hangs. A closed supervisor loads nothing for requests that still arrive.
    try:
        from docgraph.process import shutdown_all as docgraph_shutdown
        await asyncio.gather(shutdown_supervisor(), docgraph_shutdown(), return_exceptions=True)
    except Exception:
        pass

    runner = app.bot_data.get("_proxy_runner")
    if runner:
        try:
            await runner.cleanup()
        except Exception:
            pass

    try:
        await bot_sup.stop()
    except Exception:
        pass

    for proc in app.bot_data.get("_tailscale_funnels", []):
        try:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
        except Exception:
            pass

    try:
        await bot_sup.shutdown_app()
    except Exception as exc:
        log.error("Application shutdown error: %s", exc)


def main() -> None:
    _setup_logging()
    log = logging.getLogger("telecode.main")
    _install_crash_handlers(log)

    from single_instance import acquire as _acquire_instance
    if not _acquire_instance():
        log.warning("Another telecode instance is already running — exiting")
        sys.exit(0)

    try:
        token = config.telegram_token()
    except (KeyError, FileNotFoundError) as e:
        print(str(e))
        sys.exit(1)

    log.info("Starting Telecode")
    try:
        asyncio.run(_async_main(token))
    except KeyboardInterrupt:
        log.info("Bot stopped by user.")
    except Exception as exc:
        log.critical("Bot crashed: %s", exc, exc_info=exc)
        raise
    # A clean shutdown ends here. With the Qt tray alive on its (parked) thread, the interpreter's own teardown would
    # destroy Qt objects from this thread, not the one that owns them: leave without it. Children are bound to the
    # kill-on-close Job, settings were flushed by the tray's quit handler.
    if any(t.name == "telecode-qt" and t.is_alive() for t in threading.enumerate()):
        log.info("Telecode stopped.")
        logging.shutdown()
        os._exit(0)


if __name__ == "__main__":
    main()
