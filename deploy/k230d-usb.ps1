# Restore the Windows loopback forwards after reconnecting the EasyDuck K230D.
[CmdletBinding()]
param(
    [string]$Serial = '0123456789ABCDEF',
    [string]$AdbPath,
    [switch]$NoBrowser
)
$ErrorActionPreference = 'Stop'
if (-not $AdbPath) {
    $tool = Get-Command adb.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    $AdbPath = if ($tool) { $tool.Source } else { 'D:\platform-tools\adb.exe' }
}
if (-not (Test-Path -LiteralPath $AdbPath -PathType Leaf)) {
    throw 'Install Android platform-tools or pass -AdbPath C:\path\adb.exe'
}
function Invoke-EasyDuckAdb {
    $result = & $AdbPath -H 127.0.0.1 -P 5037 -s $Serial @args
    if ($LASTEXITCODE -ne 0) { throw 'ADB failed. Check USB and the device serial.' }
    return $result
}
$model = (Invoke-EasyDuckAdb shell 'cat /proc/device-tree/model' | Out-String).Trim([char[]]@(0,10,13,32))
if ($model -cne 'K230D CanMV Lushanpi Lite') { throw 'Unexpected USB device model.' }
$service = Invoke-EasyDuckAdb shell '/etc/init.d/S52easyduck-web status'
if ($service -notmatch 'easyduck-web running') { throw 'The K230D USB web service is not running.' }
$ports = @(80,9527,8766,2222)
$existing = @(Invoke-EasyDuckAdb forward --list)
foreach ($port in $ports) {
    $remote = if ($port -eq 2222) { 22 } else { $port }
    $entry = $existing | Where-Object { $_ -match "^\S+\s+tcp:$port\s" }
    if ($entry -and $entry.Trim() -ne "$Serial tcp:$port tcp:$remote") {
        throw "There is another ADB forward on TCP $port."
    }
    if (-not $entry) {
        Invoke-EasyDuckAdb forward --no-rebind "tcp:$port" "tcp:$remote" | Out-Null
    }
}
foreach ($port in $ports) {
    $listeners = @(Get-NetTCPConnection -LocalPort $port -State Listen)
    if (-not $listeners -or ($listeners | Where-Object { $_.LocalAddress -notin '127.0.0.1','::1' })) {
        throw "Unexpected listener for port $port."
    }
}
$url = 'http://127.0.0.1/'
$status = Invoke-RestMethod -Uri ($url+'api/status') -TimeoutSec 6
if (-not $status.data.usb_only) { throw 'Unexpected setup server.' }
Write-Output "EasyDuck K230D  $url"
Write-Output "USB SSH         ssh -p 2222 root@127.0.0.1"
if (-not $NoBrowser) { Start-Process -FilePath $url }
