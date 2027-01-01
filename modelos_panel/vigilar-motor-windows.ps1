$ErrorActionPreference = 'Stop'
$healthUrl = 'http://127.0.0.1:8765/api/session'
try {
    if ((Invoke-RestMethod $healthUrl -TimeoutSec 3).panel -eq 'modelos') { exit 0 }
} catch {}

$log = Join-Path $PSScriptRoot 'logs\panel-monitor.log'
function Write-MonitorLog($message) {
    Add-Content -LiteralPath $log -Value "$(Get-Date -Format s) $message"
}

$listeners = [System.Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners()
if ($listeners.Port -contains 8765) {
    Write-MonitorLog 'La API no responde y el puerto sigue ocupado.'
    exit 1
}

Write-MonitorLog 'Motor caido. Intentando arrancar.'
$launcher = Join-Path $PSScriptRoot 'Arrancar motor del panel.cmd'
& $env:ComSpec /d /c ('"' + $launcher + '" < NUL')
$result = $LASTEXITCODE
Write-MonitorLog "Resultado del arranque: $result"
exit $result