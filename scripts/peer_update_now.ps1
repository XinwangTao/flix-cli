<#
    在对端上执行换包：所有参数写死，避免经 RDShell 传参时的引号问题。
    由 schtasks 拉起（不能是 RDShell 的子进程，否则会被作业对象回收）。
#>
$ErrorActionPreference = "Continue"
$log = "C:\Users\Administrator\Downloads\rd-update-now.log"
function Log($m) {
    Add-Content -LiteralPath $log -Value ("{0}  {1}" -f (Get-Date -Format "HH:mm:ss"), $m) -Encoding UTF8
}

Log "=== 包装脚本启动 ==="

$script = "C:\Users\Administrator\Downloads\peer_apply_update.ps1"
$newExe = "C:\Users\Administrator\Downloads\RelayDesk (2).exe"
$target = "C:\Users\Administrator\Downloads\RelayDesk-v2.6.5-win64"

foreach ($p in @($script, $newExe)) {
    if (-not (Test-Path -LiteralPath $p)) { Log "ERROR: 缺少 $p"; exit 2 }
}
Log ("新包 {0} 字节" -f (Get-Item -LiteralPath $newExe).Length)

& powershell -NoProfile -ExecutionPolicy Bypass -File $script `
    -NewExe $newExe -TargetDir $target `
    -ModelSource "http://192.168.237.7:18993" `
    -ModelSourceToken "rd-REVOKED-SEE-ENV-RD_MODEL_SOURCE_TOKEN" `
    -LogPath "C:\Users\Administrator\Downloads\rd-update.log" *>&1 |
    ForEach-Object { Log ("  | " + $_) }

Log "=== 包装脚本结束 ==="
