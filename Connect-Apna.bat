@echo off
REM =====================================================================
REM  Connect Apna  --  one-time login to keep the Apna token auto-fresh
REM
REM  Double-click this file. A browser window opens on employer.apna.co.
REM  Log in with your Apna phone number + OTP. As soon as you are in, the
REM  token is saved to Kairos and the window closes on its own.
REM
REM  After this one login, the Kairos server refreshes the token by itself
REM  every 12 hours -- you will not need to do this again for weeks.
REM =====================================================================
cd /d "%~dp0"
title Connect Apna to Kairos
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"

echo.
echo ============================================================
echo   Opening the Apna login window...
echo   Log in with your phone number + OTP in the browser window.
echo   This window will update when you are connected.
echo ============================================================
echo.

"%PY%" apna_token_refresh.py --login

echo.
echo ------------------------------------------------------------
echo  Done. You can close this window.
echo  If it said "needs_login", the browser was closed before
echo  login finished -- just run this file again.
echo ------------------------------------------------------------
echo.
pause
