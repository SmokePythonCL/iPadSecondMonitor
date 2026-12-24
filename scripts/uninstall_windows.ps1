<#
.SYNOPSIS
    Removes autostart and the Python environment. Keeps the PIN and pairing in %APPDATA%\ipad-monitor.
#>
$ErrorActionPreference = "Stop"
$HostDir = Join-Path (Split-Path -Parent $PSScriptRoot) "host-server"
$Venv = Join-Path $HostDir ".venv"
$Shortcut = Join-Path ([Environment]::GetFolderPath("Startup")) "iPad Second Monitor.lnk"

Get-CimInstance Win32_Process -Filter "Name = 'python.exe' OR Name = 'pythonw.exe'" |
    Where-Object { $_.ExecutablePath -and $_.CommandLine -like "*$HostDir*host_daemon.py*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force }

foreach ($Path in @($Shortcut, $Venv)) {
    if (Test-Path $Path) { Remove-Item $Path -Recurse -Force }
}
Write-Host "Desinstalado. Tu PIN y tus emparejamientos siguen en $env:APPDATA\ipad-monitor."
