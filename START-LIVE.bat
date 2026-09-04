@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title Kairos Live Launcher

set "ROOT=%~dp0"
set "PY=%ROOT%.venv\Scripts\python.exe"
set "ACTIVATE=%ROOT%.venv\Scripts\activate.bat"
set "CLOUDFLARED_EXE=%ROOT%.tools\cloudflared.exe"

echo.
echo ============================================================
echo   Kairos live startup
echo ============================================================

where python >nul 2>nul
if errorlevel 1 (
  echo [X] Python is not installed.
  echo     Install Python 3.11+ and tick "Add Python to PATH", then run again.
  start "" "https://www.python.org/downloads/"
  pause
  exit /b 1
)

if not exist "%PY%" (
  echo [setup] Creating .venv and installing packages...
  python -m venv "%ROOT%.venv"
  if errorlevel 1 (
    echo [X] Could not create the virtual environment.
    pause
    exit /b 1
  )
  call "%ACTIVATE%"
  python -m pip install --upgrade pip
  pip install -r requirements.txt
  if errorlevel 1 (
    echo [X] Package install failed.
    pause
    exit /b 1
  )
) else (
  call "%ACTIVATE%"
)

if not exist "%ROOT%.env" (
  copy "%ROOT%.env.example" "%ROOT%.env" >nul
  echo [setup] Created .env from template.
)

echo [1/4] Starting server...
start "Kairos Server" /min cmd /c ""%ROOT%server_service.bat""

timeout /t 2 /nobreak >nul

echo [2/4] Starting relay...
start "Kairos Relay" /min cmd /c ""%ROOT%relay_service.bat""

timeout /t 2 /nobreak >nul

echo [3/4] Starting WhatsApp bridge...
start "Kairos WhatsApp" /min cmd /c ""%ROOT%STARTWHATSAPP.bat""

timeout /t 2 /nobreak >nul

if not exist "%ROOT%.tools" mkdir "%ROOT%.tools" >nul 2>nul
if not exist "%CLOUDFLARED_EXE%" (
  echo [setup] Downloading Cloudflare Tunnel...
  powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; Invoke-WebRequest -Uri 'https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-386.exe' -OutFile '.tools\cloudflared.exe'"
  if errorlevel 1 (
    echo [warn] Cloudflare Tunnel download failed.
    echo        The backend is still running locally.
    start "" "http://127.0.0.1:8000/ui/"
    pause
    exit /b 0
  )
)

echo [4/4] Starting Cloudflare Tunnel...
if defined CLOUDFLARE_TUNNEL_TOKEN (
  start "Cloudflare Tunnel" /min cmd /c ""%CLOUDFLARED_EXE%" tunnel run --token %CLOUDFLARE_TUNNEL_TOKEN%"
) else (
  start "Cloudflare Tunnel" /min cmd /c ""%CLOUDFLARED_EXE%" tunnel --url http://127.0.0.1:8000 --no-autoupdate --loglevel info --logfile .tools\cloudflared.log"
)

timeout /t 8 /nobreak >nul
start "" "http://127.0.0.1:8000/ui/"

echo.
echo ============================================================
echo   Local app: http://127.0.0.1:8000/ui/
echo   Backend API: http://127.0.0.1:8000
echo   Cloudflare Tunnel is starting in a separate window.
echo   Keep the open windows running.
echo ============================================================
echo.
exit /b 0
