<#
    在 .200 上执行：把 RelayDesk 换成新构建，并把自己配成「级联中继」——
    不登 VPN，模型来自局域网里有 VPN 的 .7。

    必须分离进程运行（本脚本会杀掉 RelayDesk，而 RDShell 的执行器是它的子进程）。
#>
param(
    [string]$NewExe = "C:\Users\Administrator\Downloads\RelayDesk (1).exe",
    [string]$TargetDir = "C:\Users\Administrator\Downloads\RelayDesk-v2.6.5-win64",
    [string]$ModelSource = "http://192.168.237.7:18993",
    [string]$ModelSourceToken = "",
    [string]$LogPath = "C:\Users\Administrator\Downloads\rd-update.log"
)

$ErrorActionPreference = "Continue"
function Log($m) {
    $line = "{0}  {1}" -f (Get-Date -Format "HH:mm:ss"), $m
    Add-Content -LiteralPath $LogPath -Value $line -Encoding UTF8
}

Log "=== 开始换包 ==="
Log "新包: $NewExe"
Log "目标: $TargetDir"

Start-Sleep -Seconds 3   # 让 launch 命令先返回

try {
    if (-not (Test-Path -LiteralPath $NewExe)) { Log "ERROR: 新包不存在"; exit 2 }
    $newInfo = Get-Item -LiteralPath $NewExe
    Log ("新包大小 {0}" -f $newInfo.Length)

    # 1) 停掉所有 RelayDesk（含 GUI 与 serve）
    $procs = @(Get-Process RelayDesk -ErrorAction SilentlyContinue)
    Log ("停止 {0} 个进程: {1}" -f $procs.Count, ($procs.Id -join ","))
    foreach ($p in $procs) { try { Stop-Process -Id $p.Id -Force -ErrorAction Stop } catch { Log "  停止 $($p.Id) 失败: $_" } }
    Start-Sleep -Seconds 3

    $left = @(Get-Process RelayDesk -ErrorAction SilentlyContinue)
    Log ("剩余进程 {0}" -f $left.Count)
    foreach ($p in $left) { & taskkill /PID $p.Id /T /F *> $null }
    Start-Sleep -Seconds 2

    # 2) 备份 + 替换
    $target = Join-Path $TargetDir "RelayDesk.exe"
    if (Test-Path -LiteralPath $target) {
        $bak = Join-Path $TargetDir ("RelayDesk.exe.prev-" + (Get-Date -Format "yyyyMMdd-HHmmss"))
        Move-Item -LiteralPath $target -Destination $bak -Force
        Log "已备份旧包 -> $(Split-Path $bak -Leaf)"
    }
    Copy-Item -LiteralPath $NewExe -Destination $target -Force
    $after = (Get-Item -LiteralPath $target).Length
    Log ("替换完成，新 exe 大小 {0}" -f $after)
    if ($after -ne $newInfo.Length) { Log "WARNING: 大小不一致" }

    # 3) 配成级联中继：网关上游指向 .7（用它的 VPN），本机不需要登 VPN
    $prefsPath = Join-Path $env:APPDATA "flixcli\shared_preferences.json"
    if (Test-Path -LiteralPath $prefsPath) {
        $prefs = Get-Content -LiteralPath $prefsPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if (-not $prefs.modelGateway) {
            $prefs | Add-Member -NotePropertyName modelGateway -NotePropertyValue ([pscustomobject]@{}) -Force
        }
        $gw = $prefs.modelGateway
        $set = @{
            enabled = $true
            port = 18993
            upstream = $ModelSource
            allow_remote_upstream = $true
        }
        if ($ModelSourceToken) { $set.upstream_token = $ModelSourceToken }
        foreach ($k in $set.Keys) {
            if ($gw.PSObject.Properties.Name -contains $k) { $gw.$k = $set[$k] }
            else { $gw | Add-Member -NotePropertyName $k -NotePropertyValue $set[$k] -Force }
        }
        $json = $prefs | ConvertTo-Json -Depth 8
        [IO.File]::WriteAllText($prefsPath, $json, (New-Object Text.UTF8Encoding($false)))
        Log ("已配置级联: upstream={0} token={1}" -f $ModelSource, ($(if ($ModelSourceToken) { "已设置" } else { "未设置" })))
    } else {
        Log "WARN: 找不到 prefs，跳过级联配置"
    }

    # 4) 以 serve 启动（设备通道 18991 + Desktop API 18998 + 网关 18993）
    Start-Process -FilePath $target -WindowStyle Hidden `
        -ArgumentList @("serve", "--device-port", "18991", "--api-port", "18998")
    Start-Sleep -Seconds 10

    $running = @(Get-Process RelayDesk -ErrorAction SilentlyContinue)
    Log ("启动后进程 {0}: {1}" -f $running.Count, ($running.Id -join ","))

    # 5) 本机自检
    try {
        $h = Invoke-WebRequest -Uri "http://127.0.0.1:18993/health" -TimeoutSec 8 -UseBasicParsing
        Log ("网关健康 {0} {1}" -f $h.StatusCode, $h.Content.Substring(0, [Math]::Min(120, $h.Content.Length)))
    } catch { Log ("网关探测失败: {0}" -f $_.Exception.Message) }

    Log "=== 完成 ==="
} catch {
    Log ("ERROR: {0}" -f $_.Exception.Message)
    exit 1
}
