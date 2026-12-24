<#
.SYNOPSIS
    Installs the iPad Second Monitor host on Windows. EXPERIMENTAL: never tested on real hardware.
.PARAMETER Autostart
    Start the host with Windows, for the current user only. Does not need administrator rights.
#>
param([switch]$Autostart)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$HostDir = Join-Path $RepoRoot "host-server"
$Venv = Join-Path $HostDir ".venv"
$Python = Join-Path $Venv "Scripts\python.exe"
$Daemon = Join-Path $HostDir "host_daemon.py"

Write-Warning "EXPERIMENTAL: el soporte para Windows no se ha probado en hardware real."

function Invoke-Checked([string]$Program, [string[]]$Arguments) {
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Fallo ($LASTEXITCODE): $Program $($Arguments -join ' ')" }
}

if (-not (Test-Path $Python)) {
    if (-not (Get-Command py -ErrorAction SilentlyContinue)) {
        throw "Instala Python 3.13 de 64 bits desde https://www.python.org/downloads/ y vuelve a ejecutar este script."
    }
    Invoke-Checked "py" @("-3.13", "-m", "venv", $Venv)
}
& $Python -c "import struct, sys; sys.exit(struct.calcsize('P') != 8 or sys.version_info[:2] != (3, 13))"
if ($LASTEXITCODE -ne 0) { throw "Se necesita Python 3.13 de 64 bits. Borra $Venv e instala esa versión." }
Invoke-Checked $Python @("-m", "pip", "install", "--upgrade", "-r", (Join-Path $HostDir "requirements-windows.txt"))

if ($Autostart) {
    $Shortcut = Join-Path ([Environment]::GetFolderPath("Startup")) "iPad Second Monitor.lnk"
    $Link = (New-Object -ComObject WScript.Shell).CreateShortcut($Shortcut)
    $Link.TargetPath = Join-Path $Venv "Scripts\pythonw.exe"
    $Link.Arguments = "`"$Daemon`""
    $Link.WorkingDirectory = $HostDir
    $Link.Save()
    Write-Host "Se iniciará con Windows. Registro: $env:APPDATA\ipad-monitor\daemon.log"
}

Write-Host ""
Invoke-Checked $Python @($Daemon, "--show-pin")
Write-Host ""
Write-Host "Monitores detectados:"
Invoke-Checked $Python @($Daemon, "--list-monitors")
Write-Host @"

Pasos que decides tú:
  - Cable USB: instala 'Apple Devices' desde Microsoft Store (o iTunes) y confía en el PC desde el iPad.
  - Monitor extendido: instala Virtual Display Driver. Sin él, se duplica la pantalla principal.
      https://github.com/VirtualDrivers/Virtual-Display-Driver
  - Wi-Fi: permite el puerto en redes privadas, desde una consola de administrador:
      New-NetFirewallRule -DisplayName "iPad Second Monitor" -Direction Inbound -Protocol TCP -LocalPort 8889 -Profile Private -RemoteAddress LocalSubnet -Action Allow

Iniciar ahora:
  & "$Python" "$Daemon"
"@
