@echo off
REM =====================================================================
REM  Kairos - WHATSAPP BRIDGE SERVICE (auto-restart supervisor)
REM  Runs bridge.js in a loop; if it exits (crash, WA logout, net drop)
REM  it restarts in 15s. Uses the portable Node that STARTWHATSAPP.bat
REM  downloaded, or system Node. Started at logon by the
REM  KairosWhatsAppBridge scheduled task.
REM =====================================================================
cd /d "%~dp0"
title Kairos WhatsApp Bridge  (keep this window open)

set "LOG=%~dp0bridge_supervisor.log"
set "NODEDIR=node-v20.18.1-win-x64"
if exist "%~dp0%NODEDIR%\node.exe" set "PATH=%~dp0%NODEDIR%;%PATH%"

REM bridge.js + node_modules live in the waha-bridge subfolder — run FROM there,
REM else "node bridge.js" fails with "Cannot find module" and crash-loops
REM (root cause of the 2026-07-08 bridge outage).
cd /d "%~dp0waha-bridge"

where node >nul 2>nul
if %errorlevel% neq 0 (
  echo [%date% %time%] Node not found - run STARTWHATSAPP.bat once first. >> "%LOG%"
  exit /b 1
)

if "%VERCEL_URL%"=="" set "VERCEL_URL=http://127.0.0.1:8000"
echo [%date% %time%] Supervisor starting (server=%VERCEL_URL%) >> "%LOG%"

:loop
echo [%date% %time%] Launching bridge ... >> "%LOG%"
node bridge.js
echo [%date% %time%] Bridge exited (code %errorlevel%). Restarting in 15s ... >> "%LOG%"
timeout /t 15 /nobreak >nul
goto loop
