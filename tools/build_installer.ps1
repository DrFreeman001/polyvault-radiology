# Build dist/PolyVaultRadiology-<version>-setup.exe via PyInstaller + Inno Setup 6.
param([switch]$SkipExe)
$ErrorActionPreference = 'Stop'

$root = Split-Path $PSScriptRoot -Parent
$py = 'C:\Python314\python.exe'
if (-not (Test-Path $py)) { $py = 'python' }

$version = (& $py -c "import backend; print(backend.__version__)").Trim()
if (-not $SkipExe) {
    & "$PSScriptRoot\build_exe.ps1"
    if ($LASTEXITCODE -ne 0) { throw "build_exe.ps1 a échoué" }
}

$iscc = @(
    "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
    "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
    "$env:ProgramFiles\Inno Setup 6\ISCC.exe"
) | Where-Object { Test-Path $_ } | Select-Object -First 1

if (-not $iscc) {
    throw "Inno Setup 6 introuvable (winget install JRSoftware.InnoSetup --scope user)"
}

$outBase = "PolyVaultRadiology-$version-setup"
& $iscc /Qp "/DAppName=PolyVault Radiology" "/DAppVersion=$version" "/DOutputBaseName=$outBase" "$PSScriptRoot\installer\polyvault.iss"
if ($LASTEXITCODE -ne 0) { throw "Inno Setup a échoué (code $LASTEXITCODE)" }

Get-Item "$root\dist\$outBase.exe"
