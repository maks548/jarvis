$ErrorActionPreference = 'Stop'
$lnk = Join-Path ([Environment]::GetFolderPath('Startup')) 'Jarvis Wake.lnk'
if (Test-Path $lnk) {
    Remove-Item $lnk
    Write-Host 'Usunieto Jarvis z autostartu.'
} else {
    $pyw = (python -c "import sys; print(sys.executable.replace('python.exe','pythonw.exe'))").Trim()
    $ws = New-Object -ComObject WScript.Shell
    $s = $ws.CreateShortcut($lnk)
    $s.TargetPath = $pyw
    $s.Arguments = '"C:\Users\Maksymilian\Jarvis\jarvis_wake.pyw"'
    $s.WorkingDirectory = 'C:\Users\Maksymilian\Jarvis'
    $s.Description = 'Jarvis - nasluchuje na Hey Jarvis'
    $s.IconLocation = 'C:\Users\Maksymilian\Jarvis\jarvis.ico'
    $s.Save()
    Write-Host 'Dodano Jarvis do autostartu.'
}
