# Remove desktop shortcuts that point at obsolete RelayDesk builds.
# Keeps the one pointing at %LOCALAPPDATA%\RelayDesk\RelayDesk.exe.
$live = Join-Path $env:LOCALAPPDATA "RelayDesk\RelayDesk.exe"
$shell = New-Object -ComObject WScript.Shell
$desktop = [Environment]::GetFolderPath("Desktop")
$removed = @()
Get-ChildItem -LiteralPath $desktop -Filter *.lnk -ErrorAction SilentlyContinue |
    ForEach-Object {
        $lnk = $shell.CreateShortcut($_.FullName)
        if ($lnk.TargetPath -like "*RelayDesk*.exe" -and
            $lnk.TargetPath -ne $live) {
            $removed += ("{0} -> {1}" -f $_.Name, $lnk.TargetPath)
            Remove-Item -LiteralPath $_.FullName -Force -ErrorAction SilentlyContinue
        }
    }
if ($removed.Count -eq 0) { "no stale RelayDesk shortcut" }
else { $removed | ForEach-Object { "removed: $_" } }

"remaining:"
Get-ChildItem -LiteralPath $desktop -Filter *.lnk -ErrorAction SilentlyContinue |
    ForEach-Object {
        $lnk = $shell.CreateShortcut($_.FullName)
        if ($lnk.TargetPath -like "*RelayDesk*.exe") {
            "  {0} -> {1}" -f $_.Name, $lnk.TargetPath
        }
    }
