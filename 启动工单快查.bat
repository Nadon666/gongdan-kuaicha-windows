@echo off
chcp 65001 >nul
title 工单快查 - 本地服务
cd /d "%~dp0工单快查"

echo ============================================
echo   工单快查 - 正在启动本地服务
echo ============================================
echo.

where python >nul 2>nul
if errorlevel 1 (
    echo [错误] 未找到 Python，请先安装 Python 3 并勾选"Add Python to PATH"
    echo 下载地址：https://www.python.org/downloads/
    pause
    exit /b 1
)

echo 正在启动服务，请稍候...
start "工单快查服务" /min cmd /c "python server.py > server.log 2>&1"

echo 等待服务就绪（最多 15 秒）...
set /a n=0
:loop
curl -s --max-time 2 "http://127.0.0.1:8899/api/ping" 2>nul | findstr /C:"ok" >nul
if not errorlevel 1 goto ready
set /a n+=1
if %n% geq 15 goto failed
timeout /t 1 /nobreak >nul
goto loop

:ready
echo 服务已就绪，正在打开浏览器...
start "" "http://127.0.0.1:8899/index.html"
echo.
echo 提示：以后刷新数据直接点网页右上角的"刷新数据"按钮即可。
echo 关闭这个黑窗口不会停服务；要彻底停止服务，请关掉"工单快查服务"那个窗口。
echo.
pause
exit /b 0

:failed
echo [失败] 服务未能启动，日志如下：
type server.log
echo.
echo 请确认：1) 已连接公司内网/VPN  2) mcp.json 配置正确  3) 端口 8899 未被占用
pause
exit /b 1
