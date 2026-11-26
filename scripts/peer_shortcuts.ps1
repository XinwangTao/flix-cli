# Read-only: what is the "flix"/"flixd" process, and what shortcuts exist on the Desktop?
"=== flix-family processes ==="
Get-Process flix, flixd, RelayDesk, Felix -ErrorAction SilentlyContinue |
    Select-Object Id, ProcessName, Path |
    Sort-Object ProcessName, Id | Format-Table -AutoSize

"=== desktop shortcuts ==="
$desktops = @(
    [Environment]::GetFolderPath("Desktop"),
    (Join-Path $env:PUBLIC "Desktop")
) | Where-Object { $_ -and (Test-Path -LiteralPath $_) } | Select-Object -Unique
$shell = New-Object -ComObject WScript.Shell
foreach ($d in $desktops) {
    "  [$d]"
    Get-ChildItem -LiteralPath $d -Filter *.lnk -ErrorAction SilentlyContinue | ForEach-Object {
        $lnk = $shell.CreateShortcut($_.FullName)
        "    {0}" -f $_.Name
        "      target : {0}" -f $lnk.TargetPath
        "      args   : {0}" -f $lnk.Arguments
        "      workdir: {0}" -f $lnk.WorkingDirectory
        "      icon   : {0}" -f $lnk.IconLocation
    }
}
