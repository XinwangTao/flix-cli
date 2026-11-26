# Install RelayDesk to a stable folder, stop competing instances, and rebuild the
# Desktop shortcut so it no longer points at an old build.
#
# Runs ON the target machine.  Killing RelayDesk would kill an RDShell child, so
# launch this through schtasks when the target is a remote peer.
#
# ASCII only: PowerShell 5.1 reads a BOM-less .ps1 as ANSI.
param(
    [Parameter(Mandatory = $true)][string]$Source,
    [string]$InstallDir = "$env:LOCALAPPDATA\RelayDesk",
    [int]$DevicePort = 18991,
    [int]$ApiPort = 18998,
    [switch]$NoStart
)

$ErrorActionPreference = "Continue"
$log = Join-Path $env:TEMP "relaydesk-install.log"
function Say($m) {
    $line = "{0}  {1}" -f (Get-Date -Format "HH:mm:ss"), $m
    Add-Content -LiteralPath $log -Value $line -Encoding UTF8
    Write-Host $line
}

Say "=== install start ==="
Say "source : $Source"
Say "install: $InstallDir"

if (-not (Test-Path -LiteralPath $Source)) {
    Say "FAIL source exe not found"
    exit 2
}

# 1) stop every flix-family server so nothing fights over the ports.
$stopped = 0
foreach ($name in @("RelayDesk", "flixd")) {
    Get-Process $name -ErrorAction SilentlyContinue | ForEach-Object {
        Say ("stop {0} pid={1}" -f $name, $_.Id)
        & taskkill /PID $_.Id /T /F 2>&1 | Out-Null
        $stopped++
    }
}
if ($stopped -gt 0) { Start-Sleep -Seconds 3 }
Say "stopped $stopped process(es)"

# 2) install
New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null
$target = Join-Path $InstallDir "RelayDesk.exe"
Copy-Item -LiteralPath $Source -Destination $target -Force
$ver = (& $target --version 2>&1 | Select-Object -First 1)
Say "installed $target  ($((Get-Item -LiteralPath $target).Length) bytes)  -> $ver"

# 3) desktop shortcut
$desktop = [Environment]::GetFolderPath("Desktop")
$lnkPath = Join-Path $desktop "RelayDesk.lnk"
$shell = New-Object -ComObject WScript.Shell
$lnk = $shell.CreateShortcut($lnkPath)
$lnk.TargetPath = $target
$lnk.WorkingDirectory = $InstallDir
$lnk.IconLocation = "$target,0"
$lnk.Description = "RelayDesk - LAN file transfer / remote shell / model sharing"
$lnk.Arguments = ""
$lnk.Save()
Say "shortcut $lnkPath -> $target"

# 4) start the device channel
if (-not $NoStart) {
    Start-Process -FilePath $target -WorkingDirectory $InstallDir `
        -ArgumentList @("serve", "--device-port", "$DevicePort",
                        "--api-port", "$ApiPort") -WindowStyle Hidden
    Start-Sleep -Seconds 12
    $live = Get-NetTCPConnection -LocalPort $DevicePort -State Listen -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($live) { Say "device channel listening on $DevicePort" }
    else { Say "WARN device channel did not come up on $DevicePort" }
}

Say "=== install done ==="
