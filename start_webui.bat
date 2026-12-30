@echo off
chcp 65001 >nul
cd /d "%~dp0"
python jarvis_web.py %*
if errorlevel 1 pause
