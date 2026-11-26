# One-shot wrapper: replace the peer's RelayDesk.exe with the official v2.6.6 build
# and keep the cascade config pointing at the VPN machine.
# ASCII only (PowerShell 5.1 reads a BOM-less .ps1 as ANSI).
#
# NOTE: both paths are hardcoded. `$MyInvocation.MyCommand.Path` came back empty
# when launched through schtasks, so `& $apply` silently did nothing and the log
# showed "apply exit=" with no value. $PSScriptRoot works, but hardcoding the two
# known locations removes the whole class of problem.
$ErrorActionPreference = "Continue"
$log = "C:\Users\Administrator\Downloads\rd-upgrade-266.log"

function Say($m) {
    $line = "{0}  {1}" -f (Get-Date -Format "HH:mm:ss"), $m
    Add-Content -LiteralPath $log -Value $line -Encoding UTF8
}

Say "=== wrapper start ==="
Say ("psroot  : " + $PSScriptRoot)

$dirs = @($PSScriptRoot, "C:\Users\Administrator\Downloads") | Where-Object { $_ }
$apply = $null
foreach ($d in $dirs) {
    $cand = Join-Path $d "rd_apply_266.ps1"
    if (Test-Path -LiteralPath $cand) { $apply = $cand; break }
}
if (-not $apply) {
    Say "FAIL cannot locate peer_apply_update.ps1 (looked in $($dirs -join ' ; '))"
    exit 3
}
Say ("apply   : " + $apply)

$newExe = "C:\Users\Administrator\Downloads\RelayDesk (4).exe"
$targetDir = "C:\Users\Administrator\Downloads\RelayDesk-v2.6.5-win64"
Say ("new exe : " + $newExe + "  exists=" + (Test-Path -LiteralPath $newExe))
Say ("target  : " + $targetDir + "  exists=" + (Test-Path -LiteralPath $targetDir))

try {
    & $apply -NewExe $newExe -TargetDir $targetDir `
        -ModelSource "http://192.168.237.7:18993" `
        -ModelSourceToken "rd-REVOKED-SEE-ENV-RD_MODEL_SOURCE_TOKEN" `
        -LogPath "C:\Users\Administrator\Downloads\rd-update.log"
    Say ("apply returned, exit=" + $LASTEXITCODE)
} catch {
    Say ("apply threw: " + $_.Exception.Message)
}
Say "=== wrapper done ==="
