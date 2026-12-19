#Requires -Version 5.1
[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$repoRoot = Split-Path -Parent $PSScriptRoot
$backend = Join-Path $repoRoot 'backend'
$frontend = Join-Path $repoRoot 'frontend'
$venvPython = Join-Path $repoRoot '.venv\Scripts\python.exe'

foreach ($file in @((Join-Path $backend 'app\main.py'), (Join-Path $frontend 'package.json'))) {
    if (-not (Test-Path -LiteralPath $file -PathType Leaf)) {
        throw "项目文件缺失：$file。请检查当前检出的前后端版本。"
    }
}
if (-not (Test-Path -LiteralPath $venvPython -PathType Leaf) -or
    -not (Test-Path -LiteralPath (Join-Path $frontend 'node_modules') -PathType Container)) {
    throw '请先运行 .\scripts\setup_env.ps1 安装依赖。'
}

$npm = (Get-Command npm.cmd -CommandType Application -TotalCount 1).Source
Push-Location -LiteralPath $frontend
try {
    Write-Host '构建前端静态文件…'
    & $npm run build
    if ($LASTEXITCODE -ne 0) {
        throw '前端构建失败。'
    }
    if (-not (Test-Path -LiteralPath (Join-Path $frontend 'dist\index.html') -PathType Leaf)) {
        throw '构建未生成 frontend\dist\index.html。'
    }
} finally {
    Pop-Location
}

Push-Location -LiteralPath $backend
try {
    Write-Host '伴学界面地址为 http://127.0.0.1:8765/，按 Ctrl+C 停止服务。'
    & $venvPython -m uvicorn app.main:app --host 127.0.0.1 --port 8765 --workers 1
    if ($LASTEXITCODE -ne 0) {
        throw "后端退出，退出码 $LASTEXITCODE。"
    }
} finally {
    Pop-Location
}
