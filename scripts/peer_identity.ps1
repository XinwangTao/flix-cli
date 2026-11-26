# Read-only: show the peer's identity + gateway config after the upgrade.
$p = Join-Path $env:APPDATA "flixcli\shared_preferences.json"
if (-not (Test-Path -LiteralPath $p)) { "no prefs at $p"; exit 1 }
$c = Get-Content -LiteralPath $p -Raw -Encoding UTF8 | ConvertFrom-Json
"fingerprint       : " + $c.identity.fingerprint
"alias             : " + $c.identity.alias
$gw = $c.modelGateway
if ($gw) {
    "gateway.enabled   : " + $gw.enabled
    "gateway.port      : " + $gw.port
    "gateway.upstream  : " + $gw.upstream
    "gateway.up_token  : " + [bool]$gw.upstream_token
}
"prefs bytes       : " + (Get-Item -LiteralPath $p).Length
