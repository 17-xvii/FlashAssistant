"""FlashAssistant 独立无黑框桌面软件启动器（适配 Windows pythonw.exe）。

用法：
  pythonw.exe src/desktop_app.py              正常启动独立窗口
  pythonw.exe src/desktop_app.py --self-test  静默自检（验证日志、uvicorn 启动与健康接口后优雅退出）
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

LOGS_DIR = ROOT / "logs"
LOG_FILE = LOGS_DIR / "app.log"
DEFAULT_PORT = 8765


def _setup_safe_stdio() -> None:
    """Windows pythonw.exe 下 stdout/stderr 为 None，提前重定向到 UTF-8 日志避免 uvicorn 崩溃。"""
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    log_fp = LOG_FILE.open("a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = log_fp
    if sys.stderr is None:
        sys.stderr = log_fp


def _log(msg: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(f"[{ts}] {msg}\n")
    except Exception:
        pass


def get_lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def _is_flash_assistant_running(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=0.8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data.get("app_name") == "FlashAssistant"
    except Exception:
        return False


def _is_port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def _choose_port(preferred: int = DEFAULT_PORT) -> tuple[int, bool]:
    """返回 (port, reuse_existing)。"""
    if _is_flash_assistant_running(preferred):
        return preferred, True
    if _is_port_free(preferred):
        return preferred, False
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1]), False


def _find_chromium_app_browser() -> str | None:
    candidates = [
        os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%LocalAppData%\Google\Chrome\Application\chrome.exe"),
        shutil.which("msedge"),
        shutil.which("chrome"),
    ]
    for c in candidates:
        if c and Path(c).exists():
            return c
    return None


def _wait_ready(port: int, timeout: float = 12.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _is_flash_assistant_running(port):
            return True
        time.sleep(0.15)
    return False


def _build_uvicorn_log_config() -> dict:
    """无颜色、无 isatty 依赖的 uvicorn 日志配置（适配 pythonw.exe）。"""
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "default": {
                "format": "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            },
        },
        "handlers": {
            "file": {
                "class": "logging.FileHandler",
                "filename": str(LOG_FILE),
                "encoding": "utf-8",
                "formatter": "default",
            },
        },
        "loggers": {
            "uvicorn": {"handlers": ["file"], "level": "INFO", "propagate": False},
            "uvicorn.error": {"handlers": ["file"], "level": "INFO", "propagate": False},
            "uvicorn.access": {"handlers": ["file"], "level": "WARNING", "propagate": False},
        },
    }


def main() -> int:
    _setup_safe_stdio()
    self_test = "--self-test" in sys.argv

    import uvicorn
    from src.app import app
    from src.version import APP_NAME, __version__

    _log(f"Starting {APP_NAME} v{__version__} (self_test={self_test})")

    # 自检模式强制使用空闲随机端口，避免干扰已有进程
    if self_test:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = int(s.getsockname()[1])
        reuse = False
    else:
        port, reuse = _choose_port(DEFAULT_PORT)

    os.environ["FLASH_ASSISTANT_PORT"] = str(port)
    url = f"http://127.0.0.1:{port}/"
    server = None
    thread = None

    if not reuse:
        config = uvicorn.Config(
            app,
            host="0.0.0.0" if not self_test else "127.0.0.1",
            port=port,
            log_config=_build_uvicorn_log_config(),
        )
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()

        if not _wait_ready(port, timeout=12.0):
            _log(f"ERROR: server failed to become ready on port {port}")
            return 1
        _log(f"Server ready at {url} (LAN: http://{get_lan_ip()}:{port}/)")
    else:
        _log(f"Reusing existing FlashAssistant server at {url}")

    if self_test:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/server-info", timeout=3.0) as resp:
                info = json.loads(resp.read().decode("utf-8"))
            assert info["app_name"] == APP_NAME and info["version"] == __version__
            _log(f"SELF-TEST OK: {json.dumps(info, ensure_ascii=False)}")
            return 0
        except Exception as e:
            _log(f"SELF-TEST FAILED: {e!r}")
            return 2
        finally:
            if server is not None:
                server.should_exit = True
            if thread is not None:
                thread.join(timeout=5.0)

    # 拉起独立无地址栏应用窗口
    browser = _find_chromium_app_browser()
    profile_dir = Path(os.environ.get("LOCALAPPDATA", str(ROOT))) / "FlashAssistant" / "WebProfile"
    profile_dir.mkdir(parents=True, exist_ok=True)

    if browser:
        cmd = [
            browser,
            f"--app={url}",
            f"--user-data-dir={profile_dir}",
            "--window-size=1180,860",
            "--no-first-run",
            "--no-default-browser-check",
        ]
        _log(f"Launching app window: {browser}")
        try:
            proc = subprocess.Popen(cmd)
            proc.wait()
            _log(f"App window closed (code={proc.returncode})")
        except Exception as e:
            _log(f"Failed to launch Chromium app window: {e!r}; falling back to webbrowser")
            webbrowser.open(url)
            if thread is not None:
                thread.join()
    else:
        _log("No Edge/Chrome found, falling back to system default browser")
        webbrowser.open(url)
        if thread is not None:
            try:
                while thread.is_alive():
                    time.sleep(0.5)
            except KeyboardInterrupt:
                pass

    if server is not None:
        server.should_exit = True
    if thread is not None:
        thread.join(timeout=5.0)
    _log("Shutdown complete.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
