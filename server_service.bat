@echo off
REM =====================================================================
REM  Kairos - SERVER SERVICE (auto-restart supervisor)
REM  Runs uvicorn in a loop; if it crashes it restarts in 10s.
REM  If port 8000 is already taken (e.g. a manually-started server is
REM  still running), it just waits instead of fighting for the port.
REM  Started at logon by the KairosServer scheduled task.
REM =====================================================================
cd /d "%~dp0"
title Kairos Server  (keep this window open)

set "LOG=%~dp0server_supervisor.log"
set "PY=C:\Users\Kirti.chand\AppData\Local\Programs\Python\Python312\python.exe"
if not exist "%PY%" set "PY=python"

echo [%date% %time%] Supervisor starting (PY=%PY%) >> "%LOG%"

:loop
netstat -ano | findstr "LISTENING" | findstr ":8000" >nul
if %errorlevel%==0 (
  REM someone already serves :8000 - wait and re-check
  timeout /t 30 /nobreak >nul
  goto loop
)
echo [%date% %time%] Launching uvicorn ... >> "%LOG%"
"%PY%" -m uvicorn main:app --host 0.0.0.0 --port 8000
echo [%date% %time%] Server exited (code %errorlevel%). Restarting in 10s ... >> "%LOG%"
timeout /t 10 /nobreak >nul
goto loop
