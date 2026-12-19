#Requires -Version 5.1
[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$repoRoot = Split-Path -Parent $PSScriptRoot
$backend = Join-Path $repoRoot 'backend'
$frontend = Join-Path $repoRoot 'frontend'
$requirements = Join-Path $backend 'requirements.txt'
$lockfile = Join-Path $frontend 'package-lock.json'
$venv = Join-Path $repoRoot '.venv'
$venvPython = Join-Path $venv 'Scripts\python.exe'

foreach ($file in @($requirements, (Join-Path $backend 'app\main.py'), (Join-Path $frontend 'package.json'), $lockfile)) {
    if (-not (Test-Path -LiteralPath $file -PathType Leaf)) {
        throw "项目文件缺失：$file。请检查当前检出的前后端版本。"
    }
}

$node = (Get-Command node.exe -CommandType Application -TotalCount 1).Source
$npm = (Get-Command npm.cmd -CommandType Application -TotalCount 1).Source
$nodeVersion = & $node --version
if ($LASTEXITCODE -ne 0 -or $nodeVersion -notmatch '^v24\.') {
    throw '安装需要 Node.js 24。'
}

$checkPython = 'import platform, struct, sys; sys.exit(not (sys.version_info[:2] == (3, 13) and struct.calcsize(''P'') == 8 and platform.machine().upper() in (''AMD64'', ''X86_64'')))'
if (-not (Test-Path -LiteralPath $venvPython -PathType Leaf)) {
    $launcher = Get-Command py.exe -CommandType Application -TotalCount 1 -ErrorAction SilentlyContinue
    if ($launcher) {
        $basePython = $launcher.Source
        $pythonArgs = @('-3.13')
    } else {
        $basePython = (Get-Command python.exe -CommandType Application -TotalCount 1).Source
        $pythonArgs = @()
    }
    & $basePython @pythonArgs -I -c $checkPython
    if ($LASTEXITCODE -ne 0) {
        throw '安装需要 Windows x64 版 Python 3.13。'
    }
    & $basePython @pythonArgs -I -m venv $venv
    if ($LASTEXITCODE -ne 0) {
        throw '创建 .venv 失败。'
    }
}

& $venvPython -I -c $checkPython
if ($LASTEXITCODE -ne 0) {
    throw '现有 .venv 需要使用 Windows x64 版 Python 3.13。'
}

Write-Host '安装后端依赖…'
& $venvPython -I -m pip install --requirement $requirements
if ($LASTEXITCODE -ne 0) {
    throw '安装后端依赖失败。'
}

Push-Location -LiteralPath $frontend
try {
    Write-Host '安装前端依赖…'
    & $npm ci --no-audit --no-fund
    if ($LASTEXITCODE -ne 0) {
        throw '安装前端依赖失败。'
    }
} finally {
    Pop-Location
}

# T5 also checks the venv and base interpreter's torch/lib as fallback locations.
$previousCudaDll = $env:MLA_CUDA_DLL_DIR
Push-Location -LiteralPath $backend
try {
    if (-not $previousCudaDll) {
        $basePrefix = & $venvPython -I -c 'import sys; print(sys.base_prefix)'
        if ($LASTEXITCODE -ne 0) {
            throw '无法读取 Python 基础环境。'
        }
        $bundledCuda = Join-Path $basePrefix 'Lib\site-packages\torch\lib'
        if ((Test-Path -LiteralPath (Join-Path $bundledCuda 'cublas64_12.dll') -PathType Leaf) -and
            (Test-Path -LiteralPath (Join-Path $bundledCuda 'cudnn64_9.dll') -PathType Leaf)) {
            $env:MLA_CUDA_DLL_DIR = $bundledCuda
        }
    }

    Write-Host '准备锁定版本的语音模型…'
    & $venvPython -m app.asr.preflight --download
    if ($LASTEXITCODE -ne 0) {
        throw '模型准备失败，请查看预检诊断。'
    }
    Write-Host '校验本地 GPU 解码…'
    & $venvPython -m app.asr.preflight
    if ($LASTEXITCODE -ne 0) {
        throw 'GPU 解码预检失败，请查看预检诊断。'
    }
} finally {
    $env:MLA_CUDA_DLL_DIR = $previousCudaDll
    Pop-Location
}

Write-Host '安装完成。运行 .\scripts\dev.ps1 启动伴学界面。'
