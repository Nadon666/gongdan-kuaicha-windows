@echo off
chcp 65001 >nul
title 工单快查 - 刷新数据
cd /d "%~dp0工单快查"

echo ============================================
echo   工单快查 - 正在同步最新工单数据
echo ============================================
echo.

where python >nul 2>nul
if errorlevel 1 (
    echo [错误] 未找到 Python，请先安装 Python 3 并勾选"Add Python to PATH"
    pause
    exit /b 1
)

python sync.py

echo.
echo 同步结束。现在可以打开 http://127.0.0.1:8899/index.html 查看最新数据。
echo 如果失败，请确认：1) 已连接公司内网/VPN  2) mcp.json 里的连接配置正确。
echo.
pause
