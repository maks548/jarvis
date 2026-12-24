@echo off
for /f "delims=" %%P in ('python -c "import sys; print(sys.executable.replace('python.exe','pythonw.exe'))"') do set PYW=%%P
start "" "%PYW%" "%~dp0jarvis_wake.pyw"
echo Jarvis wake listener uruchomiony (ikona w zasobniku).
