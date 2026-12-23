<#
.SYNOPSIS
    Builds and/or uploads ESP32 firmware to the Hannah OTA update server.

.DESCRIPTION
    Reads HANNAH_UPDATE_TOKEN and HANNAH_UPDATE_BASE_URL from environment or
    a .env file in the repo root. Never store credentials in this script or git.

    Required env vars:
        HANNAH_UPDATE_TOKEN       Bearer token for the update server
        HANNAH_UPDATE_BASE_URL    Base URL, e.g. https://hannah-update.example.com

.EXAMPLE
    # Build + upload to the default channel (satellite-esp-beta-rev5)
    .\scripts\upload-dev-firmware.ps1

.EXAMPLE
    # Skip build, upload existing binary to a custom channel
    .\scripts\upload-dev-firmware.ps1 -NoBuild -Channel beta

.EXAMPLE
    # Build the Rev5 config instead of the default Rev4
    .\scripts\upload-dev-firmware.ps1 -Rev rev5

.EXAMPLE
    # Build with another ESP-IDF checkout (default: the version the CI uses)
    .\scripts\upload-dev-firmware.ps1 -IdfPath C:\esp\v6.0.1\esp-idf

.EXAMPLE
    # Satellites accept only signed OTA images: build secure-padded, let Vault sign the hash with
    # the token of a logged-in Vault user (the key never leaves Vault) and upload the signed image.
    # Needs VAULT_ADDR and VAULT_TOKEN in the environment. -WakewordDebug turns the debug
    # infrastructure on for this dev build (3-channel AEC capture, ERLE log).
    .\scripts\upload-dev-firmware.ps1 -Rev rev5 -Sign -WakewordDebug

.EXAMPLE
    # -NoSendspin builds without the Sendspin music client (CONFIG_HANNAH_SENDSPIN_ENABLED=n). Sendspin loads
    # core 0 (about 30 % of the 2 s windows of the mic loop have an iteration over 10 ms with it, 3 % without)
    # and takes about 24 KB of internal RAM, so measurements are only comparable between builds that have it on
    # in both or off in both. -WakewordDebug alone leaves Sendspin on.
    .\scripts\upload-dev-firmware.ps1 -Rev rev5 -Sign -WakewordDebug -NoSendspin
#>

param(
    [string]$Channel = "satellite-esp-beta-rev5",
    [string]$Rev = "rev4",
    [string]$IdfPath = "C:\esp\v6.1\esp-idf",
    [switch]$NoBuild,
    [switch]$Sign,
    [switch]$WakewordDebug,
    [switch]$NoSendspin,
    [switch]$List,
    [string]$Delete = "",
    [string]$Version = ""
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path $PSScriptRoot -Parent
$BinPath  = Join-Path $RepoRoot "satellite-esp\build\hannah_satellite.bin"

# Load .env if present
$EnvFile = Join-Path $RepoRoot ".env"
if (Test-Path $EnvFile) {
    Get-Content $EnvFile | ForEach-Object {
        if ($_ -match '^\s*([^#=]+?)\s*=\s*(.+?)\s*$') {
            $name = $Matches[1]; $val = $Matches[2] -replace '^[''"]|[''"]$', ''
            if (-not [Environment]::GetEnvironmentVariable($name)) {
                [Environment]::SetEnvironmentVariable($name, $val, "Process")
            }
        }
    }
}

# Validate required env vars
$Token   = $env:HANNAH_UPDATE_TOKEN
$BaseUrl = $env:HANNAH_UPDATE_BASE_URL
if (-not $Token)   { Write-Error "HANNAH_UPDATE_TOKEN is not set.";    exit 1 }
if (-not $BaseUrl) { Write-Error "HANNAH_UPDATE_BASE_URL is not set."; exit 1 }

# List
if ($List) {
    $ListUrl = "${BaseUrl}/releases?channel=${Channel}"
    Write-Host "Firmware list (channel: $Channel):" -ForegroundColor Cyan
    $Response = Invoke-WebRequest -Uri $ListUrl -Headers @{ Authorization = "Bearer $Token" } -UseBasicParsing
    $Json = $Response.Content | ConvertFrom-Json
    $Versions = $Json.version
    $Hashes   = $Json.sha256
    $Sizes    = $Json.size
    for ($i = 0; $i -lt $Versions.Count; $i++) {
        Write-Host ""
        Write-Host "  v: $($Versions[$i])" -ForegroundColor White
        Write-Host "  sha256: $($Hashes[$i])"
        Write-Host "  size: $([math]::Round([int]$Sizes[$i] / 1024)) KB"
    }
    Write-Host ""
    exit 0
}

# Delete
if ($Delete) {
    $DeleteUrl = "${BaseUrl}/releases/${Delete}?channel=${Channel}"
    Write-Host "Deleting $Delete from channel '$Channel'..." -ForegroundColor Yellow
    $Response = Invoke-WebRequest -Method Delete -Uri $DeleteUrl -Headers @{ Authorization = "Bearer $Token" } -UseBasicParsing
    Write-Host "Done. Server responded: $($Response.StatusCode)" -ForegroundColor Green
    exit 0
}

# Build
if (-not $NoBuild) {
    $IdfExport = Join-Path $IdfPath "export.ps1"
    if (-not (Test-Path $IdfExport)) {
        Write-Error "ESP-IDF not found: $IdfExport (pass -IdfPath)."; exit 1
    }
    Write-Host "Activating ESP-IDF ($IdfPath)..." -ForegroundColor Cyan
    & $IdfExport

    $Sdkconfig = Join-Path $RepoRoot "satellite-esp\sdkconfig"
    if (Test-Path $Sdkconfig) {
        Remove-Item $Sdkconfig -Force
        Write-Host "sdkconfig deleted - rebuilding from defaults." -ForegroundColor Cyan
    }

    $RevSdkconfig = Join-Path $RepoRoot "satellite-esp\sdkconfig.defaults.$Rev"
    if (-not (Test-Path $RevSdkconfig)) {
        Write-Error "No sdkconfig.defaults.$Rev found under satellite-esp/."; exit 1
    }

    # Defaults list. -Sign: secure overlay (signed-OTA verification, secure-padded image), the image is
    # built unsigned and signed by Vault below, like in the CI. -WakewordDebug: debug infrastructure.
    $Defaults = "sdkconfig.defaults;sdkconfig.defaults.$Rev"
    if ($Sign) { $Defaults += ";sdkconfig.defaults.secure" }
    $Defaults += ";sdkconfig.ci"
    $Extra = @()
    if ($Sign)          { $Extra += "CONFIG_SECURE_BOOT_BUILD_SIGNED_BINARIES=n" }
    if ($WakewordDebug) { $Extra += "CONFIG_HANNAH_WAKEWORD_DEBUG=y" }
    if ($NoSendspin)    { $Extra += "CONFIG_HANNAH_SENDSPIN_ENABLED=n" }
    if ($Extra.Count -gt 0) {
        $DevOverlay = Join-Path ([IO.Path]::GetTempPath()) "hannah-dev-overlay.defaults"
        Set-Content -Path $DevOverlay -Value $Extra -Encoding ascii
        $Defaults += ";" + ($DevOverlay -replace '\\', '/')
    }

    Write-Host "Building firmware ($Rev config, defaults: $Defaults)..." -ForegroundColor Cyan
    Push-Location (Join-Path $RepoRoot "satellite-esp")
    try {
        idf.py -DSDKCONFIG_DEFAULTS="$Defaults" build
        if ($LASTEXITCODE -ne 0) { Write-Error "idf.py build failed."; exit 1 }
    } finally {
        Pop-Location
    }
}

# Sign with Vault (same signature the CI makes, key stays in Vault)
if ($Sign) {
    if ($NoBuild) { Write-Error "-Sign needs the build step (ESP-IDF environment for espsecure); drop -NoBuild."; exit 1 }
    if (-not $env:VAULT_ADDR)  { Write-Error "VAULT_ADDR is not set."; exit 1 }
    if (-not $env:VAULT_TOKEN) { Write-Error "VAULT_TOKEN is not set (log in to Vault first)."; exit 1 }
    $Unsigned = $BinPath
    $BinPath  = Join-Path $RepoRoot "satellite-esp\build\hannah_satellite.signed.bin"
    Write-Host "Signing with Vault..." -ForegroundColor Cyan
    python (Join-Path $RepoRoot "scripts\sign_firmware.py") $Unsigned $BinPath
    if ($LASTEXITCODE -ne 0) { Write-Error "Signing failed - not uploading an unsigned image."; exit 1 }
}

# Abort if working tree is dirty — dirty builds break OTA version matching
$DirtyFiles = git -C $RepoRoot status --porcelain --untracked-files=no 2>$null
if ($DirtyFiles) {
    if ($NoBuild) {
        Write-Warning "Working tree is dirty. If the binary was built before committing, it contains a -dirty version string that will cause an OTA update loop. Rebuild without -NoBuild to be safe."
    } else {
        Write-Error "Working tree has uncommitted changes - binary version will be tagged -dirty. Commit or stash first."; exit 1
    }
}

# Determine version
if (-not $Version) {
    $Version = git -C $RepoRoot describe --tags --always --dirty 2>$null
    if (-not $Version) { $Version = "dev" }
}

# Upload
if (-not (Test-Path $BinPath)) {
    Write-Error "Binary not found: $BinPath"
    exit 1
}

$UploadUrl = "${BaseUrl}/releases/${Version}?channel=${Channel}"
Write-Host "Uploading $Version to channel '$Channel'..." -ForegroundColor Cyan
Write-Host "  URL: $UploadUrl"

$Response = Invoke-WebRequest `
    -Method Post `
    -Uri $UploadUrl `
    -Headers @{ Authorization = "Bearer $Token"; "Content-Type" = "application/octet-stream" } `
    -InFile $BinPath `
    -UseBasicParsing

Write-Host "Done. Server responded: $($Response.StatusCode) $($Response.StatusDescription)" -ForegroundColor Green
