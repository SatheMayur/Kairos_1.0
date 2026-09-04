@echo off
REM =====================================================================
REM  Kairos - Naukri Relay SERVICE (auto-restart supervisor)
REM  Runs naukri_playwright_scout.py --relay in a loop; if it ever exits
REM  (crash, session drop, Chrome closed), it waits 15s and restarts.
REM  Started automatically at logon by the KairosNaukriRelay scheduled task.
REM  You can also just double-click this to run it manually. Keep window open.
REM =====================================================================
cd /d "%~dp0"
title Kairos Naukri Relay  (keep this window open)

set "LOG=%~dp0relay_supervisor.log"

REM --- Prefer the project virtualenv, then fall back to system Python ---
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=C:\Users\Kirti.chand\AppData\Local\Programs\Python\Python312\python.exe"
if not exist "%PY%" set "PY=python"

echo [%date% %time%] Supervisor starting (PY=%PY%) >> "%LOG%"

REM --- Ensure Playwright is present (first run only; quiet, non-fatal) ---
"%PY%" -c "import playwright" 1>nul 2>nul || "%PY%" -m pip install --quiet playwright 1>nul 2>nul

:loop
echo [%date% %time%] Launching relay ... >> "%LOG%"
"%PY%" "%~dp0naukri_playwright_scout.py" --relay
echo [%date% %time%] Relay exited (code %errorlevel%). Restarting in 15s ... >> "%LOG%"
timeout /t 15 /nobreak >nul
goto loop
