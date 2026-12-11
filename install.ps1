<#
KaroX installer for Windows. One line in PowerShell:

    irm https://raw.githubusercontent.com/kar0777/KaroX/main/install.ps1 | iex

Installs the newest KaroX release with uv (installed first when missing; uv brings its
own Python, so nothing else is needed). Run it again to update. Options as environment
variables: KAROX_VERSION=v6.0.0b2 picks a release; KAROX_REPO=owner/name another fork;
KAROX_NO_MODIFY_PATH=1 leaves PATH alone.
#>
# Continue: native tools report through exit codes (uv writes progress to stderr,
# which Windows PowerShell 5.1 would turn into a terminating error under "Stop").
$ErrorActionPreference = "Continue"
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

function Step([string]$text) { Write-Host "  > $text" -ForegroundColor DarkGray }
function Done([string]$text) { Write-Host "  + $text" -ForegroundColor Green }
function Stop-Install([string]$text) {
    Write-Host ""
    Write-Host "  x $text" -ForegroundColor Red
    Write-Host ""
    throw "KaroX was not installed"
}

$repo = if ($env:KAROX_REPO) { $env:KAROX_REPO } else { "kar0777/KaroX" }
Write-Host ""
Write-Host "  KaroX" -ForegroundColor Magenta -NoNewline
Write-Host "  installer" -ForegroundColor DarkGray
Write-Host ""

# A running KaroX (a chat, or the /bridge it started) holds its files: uv would swap
# part of them under it and then fail. Ask first, before anything is changed.
$running = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
    $_.ProcessId -ne $PID -and (
        $_.Name -in "karox.exe", "karox6.exe" -or
        ($_.Name -match "^pythonw?(3[.0-9]*)?\.exe$" -and $_.CommandLine -match " -m karox6( |$)"))
})
if ($running.Count -gt 0) {
    Stop-Install "KaroX is running (a chat or /bridge). Close it (Ctrl+D in the chat), then run this again. Nothing was changed."
}

# 1. The release: the newest one, or KAROX_VERSION.
Step "looking up the release"
$api = if ($env:KAROX_VERSION) { "https://api.github.com/repos/$repo/releases/tags/$($env:KAROX_VERSION)" }
       else { "https://api.github.com/repos/$repo/releases/latest" }
try {
    $release = Invoke-RestMethod -Uri $api -Headers @{ "User-Agent" = "karox-installer" } -ErrorAction Stop
} catch {
    Stop-Install "cannot read the release from GitHub ($api): $($_.Exception.Message)"
}
$wheel = $release.assets | Where-Object { $_.name -like "karox6-*.whl" } | Select-Object -First 1
if (-not $wheel) { Stop-Install "release $($release.tag_name) has no karox6 wheel" }
Done "release $($release.tag_name)"

# 2. uv: the installer and the Python it needs.
$localBin = Join-Path $HOME ".local\bin"
function Find-Uv {
    $found = Get-Command uv -ErrorAction SilentlyContinue
    if ($found) { return $found.Source }
    foreach ($candidate in (Join-Path $localBin "uv.exe"), (Join-Path $HOME ".cargo\bin\uv.exe")) {
        if (Test-Path $candidate) { return $candidate }
    }
    return $null
}
$uv = Find-Uv
if (-not $uv) {
    Step "installing uv (the Python package installer, from astral.sh)"
    try {
        $script = Invoke-RestMethod -Uri "https://astral.sh/uv/install.ps1" -ErrorAction Stop
        $null = & ([scriptblock]::Create($script)) 6>&1 *>&1
    } catch {
        Stop-Install "could not install uv: $($_.Exception.Message). Install it by hand: https://docs.astral.sh/uv/"
    }
    $uv = Find-Uv
    if (-not $uv) { Stop-Install "uv was installed but cannot be found; open a new terminal and run this again" }
}
Done "uv $((& $uv --version) -replace '^uv ', '')"
$toolBin = (& $uv tool dir --bin 2>$null | Select-Object -First 1)
if ($toolBin) { $localBin = $toolBin.Trim() }

# 3. KaroX itself (Python 3.12+ comes with uv when the machine has none).
Step "installing KaroX $($release.tag_name)"
$out = & $uv tool install --force --python ">=3.12" "karox6 @ $($wheel.browser_download_url)" 2>&1
if ($LASTEXITCODE -ne 0) {
    $text = ($out | Out-String).Trim()
    if ($text -match "(?i)access is denied|being used by another process|os error 32|os error 5") {
        Stop-Install "a running KaroX holds its files: close every KaroX window (and /bridge), then run this again"
    }
    Stop-Install "uv could not install KaroX:`n$text"
}
if ($env:KAROX_NO_MODIFY_PATH -ne "1") { $null = & $uv tool update-shell 2>&1 }
if (($env:Path -split ";") -notcontains $localBin) { $env:Path = "$localBin;$env:Path" }

$karox = Join-Path $localBin "karox.exe"
if (-not (Test-Path $karox)) { $karox = (Get-Command karox -ErrorAction SilentlyContinue).Source }
$version = if ($karox) { (& $karox --version 2>$null) -replace '^karox ', '' } else { "" }
if (-not $version) { Stop-Install "KaroX was installed but does not start; run: $uv tool install --force karox6" }
Done "KaroX $version"

Write-Host ""
Write-Host "  Ready. Start KaroX in your project folder:" -ForegroundColor White
Write-Host ""
Write-Host "      karox" -ForegroundColor Cyan
Write-Host ""
Write-Host "  The first start asks for a provider, a model and its API key, then you type a task." -ForegroundColor DarkGray
Write-Host "  In the chat, /bridge connects ChatGPT or Claude to this computer." -ForegroundColor DarkGray
Write-Host "  Remove KaroX:  karox uninstall" -ForegroundColor DarkGray
Write-Host ""
