param([Parameter(Mandatory=$true)][ValidatePattern('^[A-Za-z0-9._-]{1,60}$')][string]$VersionSuffix)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$Root = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$Release = Join-Path $Root 'release'
if (Test-Path -LiteralPath $Release) { throw 'release already exists; use a fresh checkout, never delete data automatically' }
New-Item -ItemType Directory -Path $Release | Out-Null
New-Item -ItemType Directory -Path (Join-Path $Release 'fixtures') | Out-Null
$env:PYINSTALLER_CONFIG_DIR = Join-Path $Release 'pyinstaller-cache'
$env:PYTHONIOENCODING = 'utf-8'
$Venv = Join-Path $Release 'build-venv'
& python -m venv $Venv
$Py = Join-Path $Venv 'Scripts/python.exe'
& $Py -m pip install --require-hashes --only-binary=:all: -r (Join-Path $Root 'backend/requirements-windows-build.lock')
Push-Location (Join-Path $Root 'frontend')
try {
    & npm ci --no-fund --no-audit
    & npm run build
} finally { Pop-Location }
Push-Location (Join-Path $Root 'backend')
try {
    & $Py -m pip install --no-build-isolation --no-deps .
    & $Py -m pip check
    & $Py -m PyInstaller --noconfirm --clean --distpath (Join-Path $Release 'dist') --workpath (Join-Path $Release 'build') (Join-Path $Root 'packaging/windows/creditdss.spec')
} finally { Pop-Location }
$Zip = Join-Path $Release "CreditDSS-$VersionSuffix-windows-x64.zip"
& $Py (Join-Path $PSScriptRoot 'package_artifact.py') --bundle (Join-Path $Release 'dist/CreditDSS') --output $Zip --manifest (Join-Path $Release 'build-manifest.json')
& $Py (Join-Path $PSScriptRoot 'make_legacy_fixture.py') (Join-Path $Release 'fixtures/legacy-0005.zip')
