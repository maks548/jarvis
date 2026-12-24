@echo off
chcp 65001 >nul
cd /d "%~dp0"
python jarvis.py %*
if errorlevel 1 pause
