# Read-only: what exe is this peer actually running, and does it match the release?
$proc = Get-Process RelayDesk -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $proc) { "no RelayDesk process"; exit 1 }
"pid      : " + $proc.Id
"path     : " + $proc.Path
"started  : " + $proc.StartTime.ToString("yyyy-MM-dd HH:mm:ss")
$h = (Get-FileHash -LiteralPath $proc.Path -Algorithm SHA256).Hash.ToLower()
"sha256   : " + $h
"version  : " + (& $proc.Path --version 2>&1 | Select-Object -First 1)
"size     : " + (Get-Item -LiteralPath $proc.Path).Length
