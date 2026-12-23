@echo off
cd /d "%~dp0"
title Change Voicemod Soundboard

echo ============================================================
echo   Change the soundboard used by voicemod_loop.py
echo ============================================================
echo.
python "voicemod_loop.py" --pick
echo.
echo ============================================================
echo   Soundboard updated. You can close this window.
echo ============================================================
pause