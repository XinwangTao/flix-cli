<#
    只读：确认本机（.200）是否真的没有 VPN 客户端 / 没有到模型的直连能力。

    这是「级联」这个功能的意义所在：.200 自己没有 VPN，模型全部来自 .7。
#>
$out = Join-Path $env:TEMP "rd-vpn-check.txt"
"=== vpn check $(Get-Date -Format o) ===" | Out-File -FilePath $out -Encoding UTF8
function Say($t) { $t | Out-File -FilePath $out -Append -Encoding UTF8 }

Say "--- Sangfor / EasyConnect 进程 ---"
$vpn = @(Get-Process -ErrorAction SilentlyContinue |
         Where-Object { $_.ProcessName -match 'Sangfor|EasyConnect' })
if ($vpn.Count -eq 0) {
    Say "  无（0 个）"
} else {
    $vpn | ForEach-Object { Say ("  " + $_.ProcessName + " pid=" + $_.Id) }
}

Say "--- Sangfor 服务状态 ---"
$svc = @(Get-Service -ErrorAction SilentlyContinue |
         Where-Object { $_.Name -match 'Sangfor' })
if ($svc.Count -eq 0) { Say "  无 Sangfor 服务" }
$svc | ForEach-Object { Say ("  " + $_.Name + " = " + $_.Status) }

Say "--- 到 claude.jlcops.com 的 TCP 443（有 VPN 才通）---"
$tcp = New-Object System.Net.Sockets.TcpClient
try {
    $task = $tcp.ConnectAsync("claude.jlcops.com", 443)
    $ok = $task.Wait(6000)
    if ($ok -and $tcp.Connected) { Say "  可连（说明能直连上游）" }
    else { Say "  连不上（符合预期：没有 VPN）" }
} catch {
    Say ("  连不上: " + $_.Exception.GetType().Name)
} finally {
    $tcp.Close()
}

Say "--- 本机网关的上游配置 ---"
$prefsPath = Join-Path $env:APPDATA "flixcli\shared_preferences.json"
if (Test-Path $prefsPath) {
    $p = Get-Content -LiteralPath $prefsPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($p.modelGateway) {
        Say ("  upstream = " + $p.modelGateway.upstream)
        Say ("  allow_remote_upstream = " + $p.modelGateway.allow_remote_upstream)
        Say ("  upstream_token 设置 = " + [bool]$p.modelGateway.upstream_token)
    } else { Say "  没有 modelGateway 配置" }
}

Say "--- 本机网关能拿到的模型数 ---"
try {
    $h = Invoke-WebRequest -Uri "http://127.0.0.1:18993/v1/models" `
         -Headers @{ "x-api-key" = $p.modelGateway.token } -TimeoutSec 10 -UseBasicParsing
    $d = $h.Content | ConvertFrom-Json
    Say ("  " + @($d.data).Count + " 个")
} catch { Say ("  失败: " + $_.Exception.Message) }

Say "=== done ==="
Write-Output "written: $out"
