@echo off
REM =====================================================================
REM  Kairos - SERVER SERVICE (auto-restart supervisor)
REM  Runs uvicorn in a loop; if it crashes it restarts in 10s.
REM  If port 8000 is already taken (e.g. a manually-started server is
REM  still running), it just waits instead of fighting for the port.
REM  Started at logon by the KairosServer scheduled task.
REM
REM  SINGLE-INSTANCE: holds an exclusive handle on a lock file for its
REM  whole lifetime. If a second supervisor starts (task re-run, manual
REM  double-click, etc.) its lock-file redirection fails and it exits at
REM  once -- so two supervisors can never race to launch uvicorn, which
REM  used to make the loser exit code 1 and flap (2026-07-11). The lock
REM  is an OS file handle: it releases automatically when the process
REM  dies, so there is never a stale lock to clear.
REM =====================================================================
cd /d "%~dp0"
title Kairos Server  (keep this window open)

set "LOG=%~dp0server_supervisor.log"
set "LOCK=%~dp0.server_supervisor.lock"
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=C:\Users\Kirti.chand\AppData\Local\Programs\Python\Python312\python.exe"
if not exist "%PY%" set "PY=python"

REM Try to grab the lock (exclusive write handle on FD 9). If another supervisor
REM already holds it, this redirection fails -> we log and exit without launching.
call :run 9>>"%LOCK%" || (
  echo [%date% %time%] Another server supervisor is already running - exiting this one. >> "%LOG%"
  exit /b 0
)
exit /b 0

:run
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
