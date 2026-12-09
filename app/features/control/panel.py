# -*- coding: utf-8 -*-
"""5177 服务控制台：只监听 127.0.0.1，给浏览器一张九宫格看板。"""

from __future__ import annotations

import atexit
import hmac
import logging
import os
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path

from flask import Flask, Response, jsonify, request

from app.core.config.paths import state_path
from app.features.control.manager import ServiceManager
from app.features.control.specs import ROOT

log = logging.getLogger("control.panel")

CONTROL_PORT = int(os.getenv("CONTROL_PORT", "5177"))
HTML_PATH = ROOT / "web" / "control_panel.html"

_PANEL_RESTART_LOCK = threading.Lock()
_PANEL_RESTARTING = False


# ── 退出探针：抓控制台是从哪条路径、被谁搞掉的（2026-12-07）──────────────
#
# 背景：12-06 / 12-07 连着两天控制台自己没了，日志里既无 traceback 也无
# Windows 崩溃事件，退出路径一直对不上。这套探针把所有能在进程内拦截到的
# 退出路径都追加写进 logs/control-panel-exit.log：
#   - 正常 return / sys.exit       → atexit
#   - 收到终止 / 中断信号           → 信号 handler
#   - 主线程 / 子线程未捕获异常     → excepthook
#   - 面板自身「重启控制台」交接     → _exit_process（os._exit 不触发 atexit）
#
# 抓不到的：taskkill /F / TerminateProcess、断电、整机重启——强制终止进程内
# 钩子来不及跑；这类只能靠看门狗 _kill_console 的记录反推是谁在何时杀的。
_EXIT_LOG = ROOT / "logs" / "control-panel-exit.log"

_ORIG_EXCEPTHOOK = None
_ORIG_THREAD_EXCEPTHOOK = None


def _proc_snapshot() -> dict:
    """进程身份快照：PID / PPID / 启动时间 / 命令行，用来判断是哪条链拉起的。"""
    try:
        import psutil
        me = psutil.Process()
        try:
            parent_pid = me.parent().pid
        except Exception:  # noqa: BLE001
            parent_pid = None
        return {
            "pid": me.pid,
            "ppid": parent_pid,
            "create": time.strftime("%Y-%m-%d %H:%M:%S",
                                    time.localtime(me.create_time())),
            "cmd": " ".join(me.cmdline() or []),
        }
    except Exception:  # noqa: BLE001
        return {"pid": os.getpid(), "ppid": None,
                "create": time.strftime("%Y-%m-%d %H:%M:%S"),
                "cmd": " ".join(sys.argv)}


def _write_exit_record(kind: str, detail: str = "", exc=None) -> None:
    """追加一条退出记录。探针自己绝不抛异常，不能反过来把控制台搞挂。"""
    try:
        snap = _proc_snapshot()
        env = {
            k: os.getenv(v)
            for k, v in (
                ("autostart", "CONTROL_AUTOSTART"),
                ("no_browser", "CONTROL_NO_BROWSER"),
                ("wait_free", "CONTROL_WAIT_FREE"),
            )
        }
        lines = [
            "===== %s [%s] =====" % (
                time.strftime("%Y-%m-%d %H:%M:%S"), kind),
            "pid=%(pid)s ppid=%(ppid)s create=%(create)s" % snap,
            "cmd=%s" % snap["cmd"],
            "env=%s" % env,
        ]
        if detail:
            lines.append("detail=%s" % detail)
        if exc is not None:
            import traceback
            lines.append("".join(traceback.format_exception(*exc)).rstrip())
        _EXIT_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(_EXIT_LOG, "a", encoding="utf-8", buffering=1) as fh:
            fh.write("\n".join(lines) + "\n\n")
    except Exception:  # noqa: BLE001
        pass


def _install_exit_probe() -> None:
    """在 main() 最早期装上探针，兜住 basicConfig 之前就抛异常的情况。"""
    global _ORIG_EXCEPTHOOK, _ORIG_THREAD_EXCEPTHOOK
    _write_exit_record("start", "控制台进程启动")

    atexit.register(
        lambda: _write_exit_record("atexit", "进程正常退出（return / sys.exit）"))

    def _signal_handler(signum, frame):
        _write_exit_record("signal", "收到信号 %s" % signum)
        # 记录完再保持原有退出行为：恢复默认处理并终止本进程。
        signal.signal(signum, signal.SIG_DFL)
        if signum == signal.SIGINT:
            raise KeyboardInterrupt
        raise SystemExit(1)

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGBREAK):
        try:
            signal.signal(sig, _signal_handler)
        except (ValueError, OSError, AttributeError):
            pass

    _ORIG_EXCEPTHOOK = sys.excepthook

    def _excepthook(etype, value, tb):
        _write_exit_record("uncaught-main", "主线程未捕获异常",
                           exc=(etype, value, tb))
        if _ORIG_EXCEPTHOOK:
            _ORIG_EXCEPTHOOK(etype, value, tb)

    sys.excepthook = _excepthook

    _ORIG_THREAD_EXCEPTHOOK = getattr(threading, "excepthook", None)

    def _thread_excepthook(args):
        _write_exit_record(
            "uncaught-thread", "子线程未捕获异常：%s" % args.thread,
            exc=(args.exc_type, args.exc_value, args.exc_traceback))
        if _ORIG_THREAD_EXCEPTHOOK:
            _ORIG_THREAD_EXCEPTHOOK(args)

    threading.excepthook = _thread_excepthook


def _flag(name: str) -> bool:
    return os.getenv(name, "0").lower() in ("1", "true", "yes")


def _control_token() -> str:
    """5177 的鉴权 token，落盘复用。

    以前每次进程启动都是 `secrets.token_urlsafe(24)`，所以看门狗把控制台重新
    拉起一次，已经打开的看板页面上写死的还是旧 token，每个 /api 都回 401，
    看上去就是「控制台又掉了」。令牌固定后，控制台重启不会让旧页面失效。
    """
    path = Path(state_path("control_token.txt"))
    try:
        got = path.read_text(encoding="utf-8").strip()
        if len(got) >= 16:
            return got
    except OSError:
        pass
    token = secrets.token_urlsafe(24)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(token, encoding="utf-8")
    except OSError as e:
        log.warning("控制台 token 落盘失败，本次用临时 token（重启后会变）：%s", e)
    return token


def _wait_for_port_free(port: int, timeout: float = 15.0) -> bool:
    """新控制台先等旧 5177 退出，避免抢不到端口又被 autostart 线程抢先拉服务。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                time.sleep(0.25)
        except OSError:
            return True
    return False


def _spawn_replacement():
    """拉起一个只负责 5177 的新控制台，不碰其它服务。

    关键环境变量：
    - CONTROL_AUTOSTART=0：不再自动启动隧道/网页服务，只接管已有进程；
    - CONTROL_NO_BROWSER=1：不额外开标签页，页面恢复后由前端自行 reload；
    - CONTROL_WAIT_FREE=1：新进程等旧 5177 释放端口后再 bind。
    """
    env = os.environ.copy()
    env["CONTROL_AUTOSTART"] = "0"
    env["CONTROL_NO_BROWSER"] = "1"
    env["CONTROL_WAIT_FREE"] = "1"
    out_path = ROOT / "logs" / "control-panel-restart.out"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out = open(out_path, "ab", buffering=0)
    try:
        subprocess.Popen(
            [sys.executable, "-m", "app.features.control.panel"],
            cwd=str(ROOT),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=out,
            close_fds=True,
            creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
        )
    finally:
        out.close()


def _exit_process():
    # 让先发出的 HTTP 响应有时间落回浏览器，再退出当前 5177。
    _write_exit_record("self-restart", "点了「重启控制台」，旧进程交接给替换进程")
    os._exit(0)


def _begin_panel_restart() -> bool:
    global _PANEL_RESTARTING
    with _PANEL_RESTART_LOCK:
        if _PANEL_RESTARTING:
            return False
        _PANEL_RESTARTING = True
    try:
        _spawn_replacement()
    except Exception:
        with _PANEL_RESTART_LOCK:
            _PANEL_RESTARTING = False
        raise
    timer = threading.Timer(1.2, _exit_process)
    timer.daemon = True
    timer.start()
    return True


def _authorized(app: Flask) -> bool:
    got = request.headers.get("X-Control-Token", "")
    want = app.config["CONTROL_TOKEN"]
    return bool(got) and hmac.compare_digest(str(got), str(want))


def _need_auth(app: Flask):
    if _authorized(app):
        return None
    return jsonify({"ok": False, "error": "forbidden"}), 401


def _register_page_routes(app: Flask) -> None:
    @app.get("/")
    def index():
        try:
            html = app.config["CONTROL_HTML"].read_text(encoding="utf-8")
        except OSError as e:
            return Response("control_panel.html missing: %s" % e, status=500,
                            mimetype="text/plain")
        html = html.replace("__CONTROL_TOKEN__", app.config["CONTROL_TOKEN"])
        return Response(html, content_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-store"})

    @app.get("/health")
    def health():
        return jsonify({"ok": True, "service": "control-panel"})


def _register_api_routes(app: Flask, manager: ServiceManager) -> None:
    @app.get("/api/status")
    def api_status():
        denied = _need_auth(app)
        if denied:
            return denied
        try:
            return jsonify(manager.status())
        except Exception as e:                            # noqa: BLE001
            log.warning("status failed: %s", e)
            return jsonify({"ok": False, "error": str(e)}), 500

    @app.post("/api/services/<sid>/<action>")
    def api_service(sid: str, action: str):
        denied = _need_auth(app)
        if denied:
            return denied
        if action not in ("start", "stop", "restart"):
            return jsonify({"ok": False, "error": "unknown action"}), 404
        try:
            result = getattr(manager, action)(sid)
        except KeyError:
            return jsonify({"ok": False, "error": "unknown service"}), 404
        except Exception as e:                            # noqa: BLE001
            log.warning("%s %s failed: %s", action, sid, e)
            return jsonify({"ok": False, "error": str(e)}), 500
        return jsonify(result)

    @app.post("/api/all/restart")
    def api_restart_all():
        denied = _need_auth(app)
        if denied:
            return denied
        try:
            return jsonify(manager.restart_all())
        except Exception as e:                            # noqa: BLE001
            log.warning("restart all failed: %s", e)
            return jsonify({"ok": False, "error": str(e)}), 500

    @app.post("/api/panel/restart")
    def api_restart_panel():
        """只重启 5177 控制台自身，不重启它托管的隧道/网页/QQ 服务。"""
        denied = _need_auth(app)
        if denied:
            return denied
        try:
            started = _begin_panel_restart()
        except Exception as e:                            # noqa: BLE001
            log.warning("restart panel failed: %s", e)
            return jsonify({"ok": False, "error": str(e)}), 500
        if not started:
            return jsonify({"ok": True, "status": "restarting", "busy": True})
        return jsonify({"ok": True, "status": "restarting"})


def create_app(manager: ServiceManager, token: str | None = None,
               html_path: Path | None = None) -> Flask:
    app = Flask(__name__, static_folder=None)
    app.config["CONTROL_TOKEN"] = token or _control_token()
    app.config["CONTROL_MANAGER"] = manager
    app.config["CONTROL_HTML"] = Path(html_path or HTML_PATH)
    _register_page_routes(app)
    _register_api_routes(app, manager)
    return app


def _autostart_one(manager: ServiceManager, sid: str):
    try:
        manager.start(sid)
    except Exception as e:                                # noqa: BLE001
        log.warning("autostart %s failed: %s", sid, e)


def _autostart(manager: ServiceManager):
    """拉起所有标了 autostart 的服务（2026-11-29 起含看门狗和 ComfyUI）。

    `start_delay > 0` 的服务不在这里当场起，而是挂一个定时器延后：
    看门狗要等其余服务都就绪（它一起来就探活，撞上「启动中」会误判 dead
    并触发重启）。延迟的那几条不占下面的 1.2 秒间隔，互不影响。
    """
    for spec in sorted(manager.specs.values(), key=lambda s: s.order):
        if not spec.autostart:
            continue
        delay = float(getattr(spec, "start_delay", 0) or 0)
        if delay > 0:
            timer = threading.Timer(delay, _autostart_one, args=(manager, spec.id))
            timer.daemon = True
            timer.start()
            log.info("autostart %s 延后 %.0f 秒", spec.id, delay)
            continue
        _autostart_one(manager, spec.id)
        time.sleep(1.2)


def _open_browser():
    if os.getenv("CONTROL_NO_BROWSER", "0").lower() in ("1", "true", "yes"):
        return
    try:
        webbrowser.open("http://127.0.0.1:%d" % CONTROL_PORT)
    except Exception:                                    # noqa: BLE001
        log.warning("open browser failed", exc_info=True)


def main():
    # 探针必须在最早期装上：下面等端口、起服务任何一步崩了都要能落盘。
    _install_exit_probe()
    # 由旧控制台拉起的替换进程会等到 5177 释放后再 bind；否则新进程
    # 直接启动会撞端口，旧进程退出后控制台就真的没了。
    if _flag("CONTROL_WAIT_FREE"):
        _wait_for_port_free(CONTROL_PORT)
    log_dir = ROOT / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[
            logging.FileHandler(str(log_dir / "control-panel.log"),
                                encoding="utf-8"),
        ],
    )
    manager = ServiceManager()
    app = create_app(manager)
    if os.getenv("CONTROL_AUTOSTART", "1").lower() not in ("0", "false", "no", ""):
        threading.Thread(target=_autostart, args=(manager,), daemon=True).start()
    browser_timer = threading.Timer(1.5, _open_browser)
    browser_timer.daemon = True
    browser_timer.start()
    log.info("control panel on http://127.0.0.1:%d", CONTROL_PORT)
    app.run(host="127.0.0.1", port=CONTROL_PORT, threaded=True, use_reloader=False)


if __name__ == "__main__":
    main()
