$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $ProjectRoot
$env:PYTHONPATH = Join-Path $ProjectRoot 'src'

$PythonW = Join-Path $ProjectRoot '.venv\Scripts\pythonw.exe'
$Python = Join-Path $ProjectRoot '.venv\Scripts\python.exe'

if (-not (Test-Path -LiteralPath $PythonW)) {
    Write-Host '[Freefall] 未找到虚拟环境 (.venv\Scripts\pythonw.exe)。' -ForegroundColor Red
    Write-Host '[Freefall] 请先在项目目录执行以下命令初始化环境：' -ForegroundColor Yellow
    Write-Host '  uv venv .venv --python 3.12' -ForegroundColor Cyan
    Write-Host '  uv pip install --python .venv\Scripts\python.exe -e ".[dev,voice]"' -ForegroundColor Cyan
    exit 1
}

& $Python -c "import freefall.win_ui" 2>&1 | Out-Null
if ($LASTEXITCODE -ne 0) {
    Write-Host '[Freefall] UI 模块加载失败，详细报错如下：' -ForegroundColor Red
    & $Python -c "import freefall.win_ui"
    exit 1
}

Start-Process -FilePath $PythonW -ArgumentList @('-m', 'freefall.win_ui') -WorkingDirectory $ProjectRoot
exit 0
