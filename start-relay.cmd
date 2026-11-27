@echo off
REM MCP Relay Manager — foreground launcher for Windows.
REM Edit the two variables below to match your setup, then double-click.
setlocal

set LISTEN_PORT=9019
set ALLOW=192.168.1.50

REM Target MCP port: Reqable 9000 (抓包 -> 代理端口), Yakit 11432.
set TARGET_PORT=9000

cd /d "%~dp0"

REM One instance only: exit quietly when the port is already served.
netstat -ano | findstr /C:"LISTENING" | findstr /C:":%LISTEN_PORT% " >nul 2>&1
if not errorlevel 1 (
    echo Port %LISTEN_PORT% is already in use; nothing to do.
    exit /b 0
)

python mcp_relay.py --listen-port %LISTEN_PORT% --target-port %TARGET_PORT% --allow %ALLOW%
if errorlevel 1 (
    echo.
    echo Relay exited with an error. Check that Python 3.9+ is on PATH ^(python --version^).
    pause
)
