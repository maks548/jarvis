@echo off
chcp 65001 >nul
echo Installing JARVIS dependencies...
python -m pip install --upgrade pip
python -m pip install -r "%~dp0requirements.txt"
if errorlevel 1 (
    echo.
    echo Installation failed. Make sure Python 3.9+ is installed and on PATH.
    pause
    exit /b 1
)
echo.
echo Running startup check...
python "%~dp0jarvis.py" --check
echo.
echo Setup complete. Run run.bat to start JARVIS.
pause
