@echo off
REM ====================================================================
REM  Start the AI Recruitment System on THIS computer.
REM  Double-click this file. Keep the window open while you use it.
REM ====================================================================
cd /d "%~dp0"

if not exist ".venv\Scripts\activate.bat" (
  echo [X] Not set up yet. Double-click setup.bat first, then run this.
  pause
  exit /b 1
)

call ".venv\Scripts\activate.bat"

REM --- find this PC's local network address (so you can open it from a phone too)
set "LOCALIP=localhost"
for /f %%i in ('python -c "import socket;s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);s.connect(('8.8.8.8',80));print(s.getsockname()[0]);s.close()" 2^>nul') do set "LOCALIP=%%i"

echo.
echo ============================================================
echo    Your hiring system is starting on THIS computer.
echo.
echo    Once you see "Application startup complete", open:
echo.
echo       On this PC:          http://localhost:8000/ui/start
echo       From phone/other PC: http://%LOCALIP%:8000/ui/start
echo                            (must be on the same Wi-Fi/network)
echo.
echo    KEEP THIS WINDOW OPEN. Close it to stop the system.
echo ============================================================
echo.
python -m uvicorn main:app --host 0.0.0.0 --port 8000
pause
