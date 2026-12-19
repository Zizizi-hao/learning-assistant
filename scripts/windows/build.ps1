#Requires -Version 5.1
<#
.SYNOPSIS
Build the Windows installer from a clean, 64-bit CPython 3.13 environment with Tk.
.DESCRIPTION
Prepare frontend dependencies with npm ci. In a dedicated Python environment install
backend/requirements.txt, pyinstaller==6.22.3, pyinstaller-hooks-contrib==2026.11,
pystray==0.19.5 and six==1.17.0. Use the Windows x64 wheels and Inno Setup 7.1.1.
.EXAMPLE
.\scripts\windows\build.ps1 -Python C:\Build\python.exe -Iscc C:\Build\Inno\ISCC.exe
#>
[CmdletBinding()]
param(
    [ValidatePattern('^\d+\.\d+\.\d+(-[a-z]+\.\d+)?$')]
    [string]$Version = '1.0.0-beta.1',
    [string]$Python,
    [string]$Iscc
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$resources = Join-Path $PSScriptRoot 'build\resources'
$dist = Join-Path $PSScriptRoot 'dist'
$release = Join-Path $dist $Version
if (!$Python) { $Python = "$PSScriptRoot\build\runtime\python\python.exe" }
if (!$Iscc) { $Iscc = "$PSScriptRoot\build\inno\tools\ISCC.exe" }
$Python = (Resolve-Path -LiteralPath $Python).Path
$Iscc = (Resolve-Path -LiteralPath $Iscc).Path
$null = New-Item -Path $resources, $release -ItemType Directory -Force
Set-Content -LiteralPath "$resources\version.txt" -Encoding Ascii -Value $Version

Push-Location -LiteralPath "$repo\frontend"
try {
    & npm.cmd run build -- --sourcemap false --outDir "$resources\frontend" --emptyOutDir
    if ($LASTEXITCODE) { throw 'Vite build failed' }
} finally { Pop-Location }

Push-Location -LiteralPath $PSScriptRoot
try {
    & $Python -c "from desktop_ui import _icon_image; _icon_image().save('build/resources/mla.ico')"
    if ($LASTEXITCODE) { throw 'Could not generate the program icon' }
    & $Python notices.py
    if ($LASTEXITCODE) { throw 'Could not prepare third-party notices' }
    & $Python -m PyInstaller --noconfirm --log-level WARN --distpath $dist --workpath 'build\pyinstaller' mla.spec
    if ($LASTEXITCODE) { throw 'PyInstaller failed' }
    Copy-Item -LiteralPath "$resources\THIRD-PARTY-NOTICES.txt" -Destination "$dist\MLA"
    $forbidden = Get-ChildItem -LiteralPath "$dist\MLA" -Recurse -File |
        Where-Object {
            $_.FullName -ne "$dist\MLA\_internal\certifi\cacert.pem" -and
            $_.Name -match '(?i)\.(py|pyw|ts|tsx|map|sqlite3|wav|pem|key|ps1)$|^paseo\.json$|^model\.bin$'
        }
    if ($forbidden) { throw "Unexpected file in bundle: $($forbidden[0].Name)" }
    & $Iscc /Qp "/DSourceDir=$dist\MLA" "/DOutputDir=$release" "/DAppVersion=$Version" installer.iss
    if ($LASTEXITCODE) { throw 'Inno Setup failed' }
    $filename = "MLA-Setup-$Version-x64.exe"
    $digest = (Get-FileHash -LiteralPath "$release\$filename" -Algorithm SHA256).Hash.ToLowerInvariant()
    Set-Content -LiteralPath "$release\SHA256SUMS.txt" -Value "$digest  $filename" -Encoding Ascii
    Write-Output "$release\$filename"
} finally { Pop-Location }
