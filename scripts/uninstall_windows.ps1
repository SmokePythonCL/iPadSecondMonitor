<#
.SYNOPSIS
    Removes autostart and the Python environment. Keeps the PIN and pairing in %APPDATA%\ipad-monitor.
#>
$ErrorActionPreference = "Stop"
$HostDir = Join-Path (Split-Path -Parent $PSScriptRoot) "host-server"
$Venv = Join-Path $HostDir ".venv"
$Shortcut = Join-Path ([Environment]::GetFolderPath("Startup")) "iPad Second Monitor.lnk"

# The python.exe of an environment only launches the real one, as its child
$Processes = Get-CimInstance Win32_Process -Filter "Name = 'python.exe' OR Name = 'pythonw.exe'"
$Launchers = @($Processes | Where-Object {
    $_.ExecutablePath -and $_.ExecutablePath.StartsWith($Venv, [StringComparison]::OrdinalIgnoreCase)
})
$Children = @($Processes | Where-Object { $Launchers.ProcessId -contains $_.ParentProcessId })
$Launchers + $Children | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
if ($Launchers) { Start-Sleep -Seconds 1 }

foreach ($Path in @($Shortcut, $Venv)) {
    if (Test-Path $Path) { Remove-Item $Path -Recurse -Force }
}
Write-Host "Desinstalado. Tu PIN y tus emparejamientos siguen en $env:APPDATA\ipad-monitor."
