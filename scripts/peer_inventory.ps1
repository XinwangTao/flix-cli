# Read-only inventory: which flix-family processes run here and who owns the ports.
"=== processes ==="
Get-CimInstance Win32_Process -Filter "Name='RelayDesk.exe' OR Name='flixd.exe' OR Name='flix.exe'" |
    Select-Object ProcessId, ParentProcessId, Name, CommandLine |
    Sort-Object Name, ProcessId | Format-Table -Wrap -AutoSize

"=== listeners ==="
foreach ($port in 8891, 8898, 18991, 18998) {
    $c = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($c) {
        $p = Get-Process -Id $c.OwningProcess -ErrorAction SilentlyContinue
        "  {0,-6} -> {1} pid={2}  {3}" -f $port, $p.ProcessName, $c.OwningProcess, $p.Path
    } else {
        "  {0,-6} -> (free)" -f $port
    }
}

"=== identity ==="
$prefs = Join-Path $env:APPDATA "flixcli\shared_preferences.json"
if (Test-Path -LiteralPath $prefs) {
    $j = Get-Content -LiteralPath $prefs -Raw -Encoding UTF8 | ConvertFrom-Json
    "  fingerprint: $($j.identity.fingerprint)"
    "  alias      : $($j.identity.alias)"
}
