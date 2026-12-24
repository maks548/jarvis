@echo off
powershell -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name like 'pythonw.exe' or Name like 'python.exe'\" | Where-Object { $_.CommandLine -like '*jarvis_wake.pyw*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }; Remove-Item 'C:\Users\Maksymilian\Jarvis\wake_heartbeat' -ErrorAction SilentlyContinue"
echo Jarvis wake listener zatrzymany.
