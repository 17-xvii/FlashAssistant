@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ====================================================
echo   FlashAssistant v1.0.0（早期原型 · 暂不可用）
echo   命令行调试启动（平时推荐直接双击桌面快捷方式）
echo ====================================================
if not exist ".venv\Scripts\python.exe" (
    echo [错误] 未找到虚拟环境 .venv，请先运行 uv venv ^&^& uv pip install -e ".[dev]"
    pause
    exit /b 1
)
set FLASH_ASSISTANT_PORT=8765
echo 正在启动本地服务（全离线可用）...
echo 电脑浏览器访问: http://127.0.0.1:8765
".venv\Scripts\python.exe" -c "import socket; s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); s.connect(('8.8.8.8',80)); print('安卓手机（同一 Wi-Fi）访问: http://' + s.getsockname()[0] + ':8765'); s.close()" 2>nul
echo.
start "" "http://127.0.0.1:8765"
".venv\Scripts\python.exe" -m uvicorn src.app:app --host 0.0.0.0 --port 8765
pause
