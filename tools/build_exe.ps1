# Build standalone dist/PolyVaultRadiology/PolyVaultRadiology.exe (+ CLI).
$ErrorActionPreference = 'Stop'

$root = Split-Path $PSScriptRoot -Parent
$py = 'C:\Python314\python.exe'
if (-not (Test-Path $py)) { $py = 'python' }

& $py "$PSScriptRoot\ui_assets.py"
if ($LASTEXITCODE -ne 0) { throw "Échec génération icône" }

& $py -c "from pathlib import Path; from tools.extract_vendor import extract_three_vendor; extract_three_vendor(Path(r'$root'))"
if ($LASTEXITCODE -ne 0) { throw "Échec extraction vendor Three.js" }

& $py -m PyInstaller --noconfirm --distpath "$root\dist" --workpath "$root\build\pyinstaller" "$PSScriptRoot\polyvault.spec"
if ($LASTEXITCODE -ne 0) { throw "PyInstaller a échoué (code $LASTEXITCODE)" }

Get-Item "$root\dist\PolyVaultRadiology\PolyVaultRadiology.exe"
