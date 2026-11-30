# Call the local Desktop API the same way the GUI does, so the test covers the
# exact path a user's click takes. ASCII only.
param(
    [Parameter(Mandatory = $true)][string]$PeerFp,
    [string]$Text = "",
    [string]$FilePath = "",
    [string]$ApiBase = "http://127.0.0.1:18998"
)

function Post-Json($path, $obj) {
    $body = $obj | ConvertTo-Json -Compress -Depth 6
    try {
        $r = Invoke-RestMethod -Method Post -Uri ($ApiBase + $path) `
            -Body $body -ContentType "application/json" -TimeoutSec 120
        return ($r | ConvertTo-Json -Compress -Depth 6)
    } catch {
        return ("ERR: " + $_.Exception.Message)
    }
}

if ($Text) {
    "send-text      -> " + (Post-Json "/api/send-text" @{ to = $PeerFp; text = $Text })
    "send-clipboard -> " + (Post-Json "/api/send-clipboard" @{ to = $PeerFp; text = $Text })
}
if ($FilePath) {
    "send-files     -> " + (Post-Json "/api/send-files" @{ to = $PeerFp; paths = @($FilePath) })
}
