@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"
title Voicemod Loop

:loop
echo.
echo ============================================================
echo   Starting voicemod_loop.py at %date% %time%
echo ============================================================
python "voicemod_loop.py"
set "rc=!errorlevel!"
echo.
echo ============================================================
echo   Script exited with code !rc!
echo   Restarting in 5 seconds... (close this window to stop)
echo ============================================================
timeout /t 5 /nobreak >nul
goto loop