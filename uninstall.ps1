<#
KaroX uninstaller for Windows. In the chat or a terminal: `karox uninstall`; without a
working KaroX, one line in PowerShell:

    irm https://raw.githubusercontent.com/kar0777/KaroX/main/uninstall.ps1 | iex

Removes the KaroX program (the uv tool and older venv installs with their launchers) and
its data folder (settings, saved API keys, sessions, logs: ~/.karox6 or KAROX_HOME). It
lists everything first and asks once. KAROX_UNINSTALL_YES=1 skips the question;
KAROX_KEEP_DATA=1 keeps the data folder.
#>
param([int]$WaitPid = 0, [switch]$Yes, [switch]$KeepData)
# Continue: native tools report through exit codes (uv writes progress to stderr,
# which Windows PowerShell 5.1 would turn into a terminating error under "Stop").
$ErrorActionPreference = "Continue"

function Step([string]$text) { Write-Host "  > $text" -ForegroundColor DarkGray }
function Done([string]$text) { Write-Host "  + $text" -ForegroundColor Green }
function Warn([string]$text) { Write-Host "  ! $text" -ForegroundColor Yellow }

$Yes = $Yes -or $env:KAROX_UNINSTALL_YES -eq "1"
$KeepData = $KeepData -or $env:KAROX_KEEP_DATA -eq "1"
Write-Host ""
Write-Host "  KaroX" -ForegroundColor Magenta -NoNewline
Write-Host "  uninstaller" -ForegroundColor DarkGray
Write-Host ""

if ($WaitPid) {  # started by `karox uninstall`: let that KaroX exit first
    Step "waiting for KaroX to close"
    try { Wait-Process -Id $WaitPid -Timeout 60 -ErrorAction SilentlyContinue } catch { }
    Start-Sleep -Milliseconds 500
}

$localBin = Join-Path $HOME ".local\bin"
$uv = (Get-Command uv -ErrorAction SilentlyContinue).Source
if (-not $uv -and (Test-Path (Join-Path $localBin "uv.exe"))) { $uv = Join-Path $localBin "uv.exe" }
$toolBin = $null
if ($uv) { $toolBin = (& $uv tool dir --bin 2>$null | Select-Object -First 1); if ($toolBin) { $toolBin = $toolBin.Trim() } }

# --- What is there --------------------------------------------------------------------
$plan = @()
$uvTool = $false
if ($uv) {
    $tools = (& $uv tool list 2>$null | Out-String)
    if ($tools -match "(?m)^karox6 ") { $uvTool = $true; $plan += "the KaroX program (uv tool karox6)" }
}
function Venv-Of([string]$launcher) {
    # A pip launcher .exe ends with a zip whose __main__ starts with #!"<python.exe>".
    try {
        $bytes = [System.IO.File]::ReadAllBytes($launcher)
        $text = [System.Text.Encoding]::UTF8.GetString($bytes, [Math]::Max(0, $bytes.Length - 4096), [Math]::Min(4096, $bytes.Length))
        $m = [regex]::Match($text, '#!"?([^"\r\n]+python[w]?\.exe)')
        if ($m.Success) { return Split-Path (Split-Path $m.Groups[1].Value) }
    } catch { }
    return $null
}
$launchers = @(); $venvs = @()
# Launchers of older venv installs; the uv tool's own launchers go with `uv tool uninstall`.
foreach ($dir in @($localBin, $toolBin) | Where-Object { $_ } | Select-Object -Unique) {
    if ($uvTool -and $dir -eq $toolBin) { continue }
    foreach ($name in "karox.exe", "karox6.exe") {
        $exe = Join-Path $dir $name
        if (-not (Test-Path -LiteralPath $exe)) { continue }
        $venv = Venv-Of $exe
        if (-not $venv -or -not (Test-Path -LiteralPath (Join-Path $venv "Lib\site-packages\karox6"))) { continue }
        $launchers += $exe
        if ($venvs -notcontains $venv) { $venvs += $venv }
    }
}
$default = Join-Path $HOME "karox6-venv"
if ((Test-Path (Join-Path $default "Scripts\python.exe")) -and ($venvs -notcontains $default)) { $venvs += $default }
foreach ($exe in $launchers) { $plan += "launcher $exe" }
foreach ($venv in $venvs) {
    if ((Split-Path $venv -Leaf) -match "karox") { $plan += "older install $venv (the whole folder)" }
    else { $plan += "the karox6 package inside $venv (the folder stays)" }
}
$data = if ($env:KAROX_HOME) { $env:KAROX_HOME } else { Join-Path $HOME ".karox6" }
$dataThere = Test-Path -LiteralPath $data
if ($dataThere) {  # KAROX_HOME is the home folder or above it
    $full = (Get-Item -LiteralPath $data -Force).FullName.TrimEnd("\") + "\"
    # The names can differ (a junction): a file put into the home folder shows it too.
    $mark = ".karox-check-$PID"
    $inside = ($HOME.TrimEnd("\") + "\").StartsWith($full, [StringComparison]::OrdinalIgnoreCase)
    try {
        [IO.File]::WriteAllText((Join-Path $HOME $mark), "")
        $below = $mark
        foreach ($name in @($HOME.TrimEnd("\").Split("\"))[-1..-20]) {
            if (Test-Path -LiteralPath (Join-Path $data $below)) { $inside = $true }
            if ($name) { $below = Join-Path $name $below }
        }
        Remove-Item -LiteralPath (Join-Path $HOME $mark) -Force
    } catch { }
    if ($inside) {
        Warn "KAROX_HOME ($data) holds more than KaroX: that folder stays"
        $KeepData = $true
    }
}
if ($dataThere -and -not $KeepData) {
    $mb = [Math]::Round(((Get-ChildItem -LiteralPath $data -Recurse -Force -ErrorAction SilentlyContinue | Measure-Object Length -Sum).Sum / 1MB), 1)
    $plan += "data $data ($mb MB: settings, saved API keys, sessions, logs)"
}
$running = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
    $_.ProcessId -ne $PID -and $_.ProcessId -ne $WaitPid -and (
        $_.Name -in "karox.exe", "karox6.exe" -or
        ($_.Name -match "^pythonw?(3[.0-9]*)?\.exe$" -and $_.CommandLine -match " -m karox6( |$)"))
})

if (-not $plan) {
    Done "KaroX is not installed here; nothing to remove"
    Write-Host ""
    return
}
Write-Host "  This removes:" -ForegroundColor White
foreach ($item in $plan) { Write-Host "    - $item" }
if ($running) {
    Write-Host ""
    Warn "KaroX is running ($($running.Count) processes: a chat or /bridge); they will be stopped"
}
if ($dataThere -and $KeepData) { Write-Host "  The data folder $data stays." -ForegroundColor DarkGray }
Write-Host ""
if (-not $Yes) {
    $answer = Read-Host "  Remove all of this? [y/N]"
    if ($answer -notmatch "^(y|yes|d|da)$") {
        Write-Host "  Nothing was removed." -ForegroundColor DarkGray
        Write-Host ""
        return
    }
}

# --- Remove ---------------------------------------------------------------------------
foreach ($p in $running) {
    try { Stop-Process -Id $p.ProcessId -Force -ErrorAction Stop } catch { }
}
if ($running) { Start-Sleep -Milliseconds 800; Done "stopped the running KaroX" }

$failed = @()
if ($uvTool) {
    $out = & $uv tool uninstall karox6 2>&1
    if ($LASTEXITCODE -eq 0) { Done "removed the KaroX program" } else { $failed += "uv tool uninstall karox6: $($out | Out-String)" }
}
foreach ($venv in $venvs) {
    if ((Split-Path $venv -Leaf) -match "karox") {
        try { Remove-Item -Recurse -Force -LiteralPath $venv -ErrorAction Stop; Done "removed $venv" } catch { $failed += "$venv ($($_.Exception.Message))" }
    } else {
        & (Join-Path $venv "Scripts\python.exe") -m pip uninstall -y --quiet karox6 2>$null
        if ($LASTEXITCODE -eq 0) { Done "removed karox6 from $venv" } else { $failed += "karox6 in $venv" }
    }
}
foreach ($exe in $launchers) {
    if (Test-Path -LiteralPath $exe) {
        try { Remove-Item -Force -LiteralPath $exe -ErrorAction Stop; Done "removed $exe" } catch { $failed += "$exe ($($_.Exception.Message))" }
    }
}
if ($dataThere -and -not $KeepData) {
    try { Remove-Item -Recurse -Force -LiteralPath $data -ErrorAction Stop; Done "removed $data" } catch { $failed += "$data ($($_.Exception.Message))" }
}

Write-Host ""
if ($failed) {
    Warn "could not remove:"
    foreach ($item in $failed) { Write-Host "    - $item" }
    Write-Host "  Close every KaroX window and run this again." -ForegroundColor DarkGray
} else {
    Write-Host "  KaroX is removed. To install it again:" -ForegroundColor White
    Write-Host ""
    Write-Host "      irm https://raw.githubusercontent.com/kar0777/KaroX/main/install.ps1 | iex" -ForegroundColor Cyan
}
Write-Host ""
if ($WaitPid) { Read-Host "  Press Enter to close this window" | Out-Null }
