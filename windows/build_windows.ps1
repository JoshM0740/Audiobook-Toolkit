<#
.SYNOPSIS
    Builds the Windows Audiobook Toolkit application and Inno Setup installer.

.DESCRIPTION
    Self-contained Windows x64 build script. Downloads and stages Windows builds
    of ffmpeg, ffprobe, AtomicParsley, MP4Box, and whisper-cli, freezes
    aax_converter_app.py with PyInstaller, verifies every bundled binary and the
    GUI in a stripped environment, and packages "Audiobook Toolkit Setup.exe"
    with Inno Setup 6.
#>
param(
    [string]$Theme = "Violet",
    [string]$Python = "python"
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$SrcDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$BuildDir = Join-Path $SrcDir ".build"
$ToolsStage = Join-Path $BuildDir "win_tools"
$ToolsBin = Join-Path $ToolsStage "bin"
$DlDir = Join-Path $BuildDir "win_downloads"
$DistRoot = Join-Path $BuildDir "win_dist"
$WorkDir = Join-Path $BuildDir "win_work"
$IconPath = Join-Path $BuildDir "AppIcon.ico"

New-Item -ItemType Directory -Force -Path $BuildDir, $ToolsBin, $DlDir | Out-Null

function Get-GitHubReleaseAssetUrl {
    param(
        [string]$Repo,
        [string]$AssetPattern
    )
    $headers = @{ "User-Agent" = "AudiobookToolkit-WinBuild" }
    if ($env:GITHUB_TOKEN) {
        $headers["Authorization"] = "Bearer $($env:GITHUB_TOKEN)"
    }
    # Some repos (such as whisper.cpp) alternate source-only version tags with
    # binary build tags, so scan recent releases for the newest matching asset.
    $releases = Invoke-RestMethod -Uri "https://api.github.com/repos/$Repo/releases?per_page=20" -Headers $headers
    foreach ($release in $releases) {
        $asset = $release.assets | Where-Object { $_.name -like $AssetPattern } | Select-Object -First 1
        if ($asset) {
            return $asset.browser_download_url
        }
    }
    throw "Could not find asset matching '$AssetPattern' in recent $Repo releases."
}

function Download-File {
    param([string]$Url, [string]$OutFile)
    Write-Host "   downloading $Url"
    Invoke-WebRequest -Uri $Url -OutFile $OutFile -UseBasicParsing
}

# --- 1. Fetch and stage the five Windows CLI tools -------------------------
Write-Host "==> Staging Windows CLI tools into $ToolsBin"
Get-ChildItem -Path $ToolsBin -Force -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force

# 1a. ffmpeg + ffprobe (Gyan.dev static essentials build)
$ffmpegZip = Join-Path $DlDir "ffmpeg.zip"
if (-not (Test-Path $ffmpegZip)) {
    Download-File -Url "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip" -OutFile $ffmpegZip
}
$ffmpegExtract = Join-Path $DlDir "ffmpeg_extracted"
if (Test-Path $ffmpegExtract) { Remove-Item -Recurse -Force $ffmpegExtract }
Expand-Archive -Path $ffmpegZip -DestinationPath $ffmpegExtract -Force
$ffExe = Get-ChildItem -Path $ffmpegExtract -Recurse -Filter "ffmpeg.exe" | Select-Object -First 1
$ffpExe = Get-ChildItem -Path $ffmpegExtract -Recurse -Filter "ffprobe.exe" | Select-Object -First 1
if (-not $ffExe -or -not $ffpExe) { throw "ffmpeg.exe or ffprobe.exe missing in downloaded archive" }
Copy-Item $ffExe.FullName (Join-Path $ToolsBin "ffmpeg.exe") -Force
Copy-Item $ffpExe.FullName (Join-Path $ToolsBin "ffprobe.exe") -Force
Write-Host "   staged ffmpeg.exe and ffprobe.exe"

# 1b. AtomicParsley (wez/atomicparsley latest Windows x64 zip)
$apZip = Join-Path $DlDir "atomicparsley.zip"
if (-not (Test-Path $apZip)) {
    $apUrl = Get-GitHubReleaseAssetUrl -Repo "wez/atomicparsley" -AssetPattern "AtomicParsleyWindows.zip"
    Download-File -Url $apUrl -OutFile $apZip
}
$apExtract = Join-Path $DlDir "ap_extracted"
if (Test-Path $apExtract) { Remove-Item -Recurse -Force $apExtract }
Expand-Archive -Path $apZip -DestinationPath $apExtract -Force
$apExe = Get-ChildItem -Path $apExtract -Recurse -Filter "AtomicParsley.exe" | Select-Object -First 1
if (-not $apExe) { throw "AtomicParsley.exe missing in downloaded archive" }
Copy-Item $apExe.FullName (Join-Path $ToolsBin "AtomicParsley.exe") -Force
Write-Host "   staged AtomicParsley.exe"

# 1c. whisper-cli (ggml-org/whisper.cpp latest Windows x64 zip + DLLs)
$whisperZip = Join-Path $DlDir "whisper.zip"
if (-not (Test-Path $whisperZip)) {
    $whisperUrl = Get-GitHubReleaseAssetUrl -Repo "ggml-org/whisper.cpp" -AssetPattern "whisper-bin-x64.zip"
    Download-File -Url $whisperUrl -OutFile $whisperZip
}
$whisperExtract = Join-Path $DlDir "whisper_extracted"
if (Test-Path $whisperExtract) { Remove-Item -Recurse -Force $whisperExtract }
Expand-Archive -Path $whisperZip -DestinationPath $whisperExtract -Force
$wExe = Get-ChildItem -Path $whisperExtract -Recurse -Filter "whisper-cli.exe" | Select-Object -First 1
if (-not $wExe) { throw "whisper-cli.exe missing in downloaded archive" }
Copy-Item $wExe.FullName (Join-Path $ToolsBin "whisper-cli.exe") -Force
# Copy whisper/ggml compute backend DLLs beside whisper-cli.exe so ggml finds them
Get-ChildItem -Path $wExe.DirectoryName -Filter "*.dll" | ForEach-Object {
    Copy-Item $_.FullName (Join-Path $ToolsBin $_.Name) -Force
}
Write-Host "   staged whisper-cli.exe + DLLs"

# 1d. MP4Box (GPAC)
$gpacDir = $null
foreach ($candidate in @(
    "C:\Program Files\GPAC",
    "C:\Program Files (x86)\GPAC",
    (Join-Path $env:LOCALAPPDATA "Programs\GPAC")
)) {
    if (Test-Path (Join-Path $candidate "MP4Box.exe")) {
        $gpacDir = $candidate
        break
    }
}
if (-not $gpacDir) {
    Write-Host "   installing GPAC via Chocolatey..."
    choco install gpac -y --no-progress
    foreach ($candidate in @("C:\Program Files\GPAC", "C:\Program Files (x86)\GPAC")) {
        if (Test-Path (Join-Path $candidate "MP4Box.exe")) {
            $gpacDir = $candidate
            break
        }
    }
}
if (-not $gpacDir) {
    $foundMp4 = Get-Command MP4Box.exe -ErrorAction SilentlyContinue
    if ($foundMp4) { $gpacDir = Split-Path $foundMp4.Source -Parent }
}
if (-not $gpacDir) { throw "MP4Box.exe not found after installing GPAC" }
Copy-Item (Join-Path $gpacDir "MP4Box.exe") (Join-Path $ToolsBin "MP4Box.exe") -Force
# Copy libgpac and all runtime DLLs shipped with GPAC so MP4Box runs standalone
Get-ChildItem -Path $gpacDir -Filter "*.dll" | ForEach-Object {
    Copy-Item $_.FullName (Join-Path $ToolsBin $_.Name) -Force
}
Write-Host "   staged MP4Box.exe + DLLs from $gpacDir"

# --- 2. Render Windows .ico ------------------------------------------------
Write-Host "==> Rendering Windows icon ($Theme)"
& $Python (Join-Path $SrcDir "make_icon.py") $Theme $IconPath
if ($LASTEXITCODE -ne 0 -or -not (Test-Path $IconPath)) {
    throw "Failed to render $IconPath"
}

# --- 3. Freeze with PyInstaller --------------------------------------------
Write-Host "==> Freezing Audiobook Toolkit with PyInstaller"
if (Test-Path $DistRoot) { Remove-Item -Recurse -Force $DistRoot }
if (Test-Path $WorkDir) { Remove-Item -Recurse -Force $WorkDir }

& $Python -m PyInstaller `
    --noconfirm --clean --windowed --onedir `
    --name "Audiobook Toolkit" `
    --icon $IconPath `
    --collect-all customtkinter `
    --collect-all tkinterdnd2 `
    --hidden-import audio_analysis `
    --hidden-import advanced_editor `
    --paths $SrcDir `
    --distpath $DistRoot `
    --workpath $WorkDir `
    --specpath $BuildDir `
    (Join-Path $SrcDir "aax_converter_app.py")
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed with exit code $LASTEXITCODE" }

$FrozenApp = Join-Path $DistRoot "Audiobook Toolkit"
if (-not (Test-Path (Join-Path $FrozenApp "Audiobook Toolkit.exe"))) {
    throw "PyInstaller did not produce Audiobook Toolkit.exe"
}

# Copy bundled CLI tools + READ ME FIRST into the frozen app folder
$AppToolsBin = Join-Path $FrozenApp "tools\bin"
New-Item -ItemType Directory -Force -Path $AppToolsBin | Out-Null
Copy-Item -Path (Join-Path $ToolsBin "*") -Destination $AppToolsBin -Recurse -Force
Copy-Item -Path (Join-Path $SrcDir "windows\README_WINDOWS.txt") -Destination (Join-Path $FrozenApp "READ ME FIRST.txt") -Force

# --- 4. Verify the frozen Windows build before packaging installer ---------
Write-Host "==> Verifying frozen Windows build"
& $Python (Join-Path $SrcDir "windows\verify_windows.py") $FrozenApp
if ($LASTEXITCODE -ne 0) { throw "Windows verification failed with exit code $LASTEXITCODE" }

# --- 5. Compile Inno Setup installer ---------------------------------------
Write-Host "==> Building Windows installer (Audiobook Toolkit Setup.exe)"
$iscc = @(
    "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
    "C:\Program Files\Inno Setup 6\ISCC.exe"
) | Where-Object { Test-Path $_ } | Select-Object -First 1

if (-not $iscc) {
    $cmd = Get-Command ISCC.exe -ErrorAction SilentlyContinue
    if ($cmd) { $iscc = $cmd.Source }
}
if (-not $iscc) {
    Write-Host "   installing Inno Setup 6 via Chocolatey..."
    choco install innosetup -y --no-progress
    $iscc = "C:\Program Files (x86)\Inno Setup 6\ISCC.exe"
}
if (-not (Test-Path $iscc)) { throw "Inno Setup ISCC.exe not found" }

$issFile = Join-Path $SrcDir "windows\AudiobookToolkit.iss"
$appSrc = Get-Content -Path (Join-Path $SrcDir "aax_converter_app.py") -Raw -Encoding UTF8
$verMatch = [regex]::Match($appSrc, 'APP_VERSION\s*=\s*"([^"]+)"')
$AppVersion = if ($verMatch.Success) { $verMatch.Groups[1].Value } else { "1.0.0" }
Write-Host "   installer version: $AppVersion"
& $iscc `
    "/DSourceDistDir=$FrozenApp" `
    "/DIconFile=$IconPath" `
    "/DOutputDir=$SrcDir" `
    "/DAppVersion=$AppVersion" `
    $issFile
if ($LASTEXITCODE -ne 0) { throw "ISCC.exe failed with exit code $LASTEXITCODE" }

$setupExe = Join-Path $SrcDir "Audiobook Toolkit Setup.exe"
if (-not (Test-Path $setupExe)) { throw "Installer not produced at $setupExe" }
$sizeMB = [math]::Round((Get-Item $setupExe).Length / 1MB, 1)
Write-Host "==> Done: $setupExe ($sizeMB MB)"
