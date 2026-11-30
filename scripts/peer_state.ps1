# Read-only: what is this machine running, on which port, with which identity?
$out = @()
$procs = Get-Process RelayDesk, flixd -ErrorAction SilentlyContinue
foreach ($p in $procs) {
    $out += "proc   : pid=$($p.Id) name=$($p.ProcessName)"
    $out += "  path : $($p.Path)"
    $out += "  start: $($p.StartTime.ToString('yyyy-MM-dd HH:mm:ss'))"
}
$prefs = Join-Path $env:APPDATA "flixcli\shared_preferences.json"
if (Test-Path -LiteralPath $prefs) {
    $j = Get-Content -LiteralPath $prefs -Raw -Encoding UTF8 | ConvertFrom-Json
    $out += "prefs  : $prefs  ($((Get-Item -LiteralPath $prefs).Length) bytes)"
    $out += "  fingerprint: $($j.identity.fingerprint)"
    $out += "  alias      : $($j.identity.alias)"
}
$db = Join-Path $env:APPDATA "flixcli\db.sqlite"
$out += "db     : $db  exists=$(Test-Path -LiteralPath $db)"
$listen = Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue |
    Where-Object { $_.LocalPort -in 8891, 18991, 19091, 8898 }
foreach ($l in $listen) {
    $owner = (Get-Process -Id $l.OwningProcess -ErrorAction SilentlyContinue).ProcessName
    $out += ("listen : 127.0.0.1:{0,-6} -> {1} (pid {2})" -f $l.LocalPort, $owner, $l.OwningProcess)
}
$out -join "`n"
