param(
    [string]$DistDir = ''
)
$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $ProjectRoot
if (-not $DistDir) {
    $DistDir = Join-Path $ProjectRoot 'dist'
}

$VenvPy = Join-Path $ProjectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $VenvPy)) {
    Write-Host '[DeepDive] 未找到 .venv\Scripts\python.exe，请先初始化虚拟环境。' -ForegroundColor Red
    exit 1
}

# Verify PyInstaller is installed inside .venv (never mix global site-packages into PYTHONPATH,
# which overrides .venv packages and causes mismatched transitive dependencies like sniffio).
& $VenvPy -c "import PyInstaller" 2>&1 | Out-Null
if ($LASTEXITCODE -ne 0) {
    Write-Host '[DeepDive] 虚拟环境中未安装 PyInstaller，请先运行：' -ForegroundColor Red
    Write-Host '  uv pip install --python .venv\Scripts\python.exe pyinstaller' -ForegroundColor Yellow
    exit 1
}

# Isolate build strictly to .venv + local src/
$env:PYTHONPATH = (Join-Path $ProjectRoot 'src')

$IconPath = Join-Path $ProjectRoot 'assets\deepdive.ico'
$EntryPath = Join-Path $ProjectRoot 'scripts\deepdive_entry.py'

Write-Host '[DeepDive] 开始打包独立可执行文件 dist\DeepDive.exe（纯 .venv 隔离环境，不含任何 API Key 或本地配置）...' -ForegroundColor Cyan

$pyiArgs = @(
    '-m', 'PyInstaller',
    '--noconfirm',
    '--clean',
    '--onefile',
    '--windowed',
    '--name', 'DeepDive',
    '--distpath', $DistDir,
    '--icon', $IconPath,
    '--paths', (Join-Path $ProjectRoot 'src'),
    '--collect-data', 'certifi',
    '--collect-data', 'faster_whisper',
    '--collect-all', '_sounddevice_data',
    '--collect-binaries', 'ctranslate2',
    '--collect-binaries', 'onnxruntime',
    '--hidden-import', 'anyio._backends._asyncio',
    '--hidden-import', 'win32com.client',
    '--hidden-import', 'pythoncom',
    '--hidden-import', 'pywintypes',
    '--hidden-import', 'freefall.win_ui',
    '--hidden-import', 'freefall.win_runner',
    '--hidden-import', 'freefall.win_overlay',
    '--hidden-import', 'freefall.win_glow',
    '--hidden-import', 'freefall.win_pet',
    '--hidden-import', 'freefall.win_onboarding',
    '--hidden-import', 'freefall.win_theme',
    '--hidden-import', 'freefall.win_uia',
    '--hidden-import', 'freefall.win_voice',
    '--hidden-import', 'freefall.mcp.fast_win',
    '--hidden-import', 'freefall.mcp.dsh_setup',
    '--hidden-import', 'freefall.providers.deepseek',
    '--hidden-import', 'freefall.providers.openai_responses',
    '--hidden-import', 'freefall.providers.anthropic',
    '--hidden-import', 'freefall.providers.gemini',
    '--hidden-import', 'freefall.providers.openrouter',
    '--hidden-import', 'freefall.providers.openai_compatible',
    '--hidden-import', 'freefall.providers.fake',
    '--hidden-import', 'freefall.decide.local',
    '--hidden-import', 'freefall.decide.structured',
    '--hidden-import', 'freefall.decide.openai_decisions',
    '--hidden-import', 'freefall.decide.jev',
    '--hidden-import', 'freefall.decide.fake',
    '--hidden-import', 'freefall.act.windows',
    '--hidden-import', 'freefall.act.interrupt_win',
    '--hidden-import', 'freefall.capture.displays_win',
    '--exclude-module', 'pytest',
    '--exclude-module', 'tkinter',
    '--exclude-module', 'torch',
    '--exclude-module', 'scipy',
    '--exclude-module', 'matplotlib',
    '--exclude-module', 'pandas',
    '--exclude-module', 'PySide6.QtQml',
    '--exclude-module', 'PySide6.QtQuick',
    '--exclude-module', 'PySide6.QtQuickWidgets',
    '--exclude-module', 'PySide6.QtSql',
    '--exclude-module', 'PySide6.QtOpenGL',
    '--exclude-module', 'PySide6.QtOpenGLWidgets',
    '--exclude-module', 'PySide6.QtPrintSupport',
    '--exclude-module', 'PySide6.QtTest',
    '--exclude-module', 'PySide6.QtDBus',
    $EntryPath
)

& $VenvPy @pyiArgs
if ($LASTEXITCODE -ne 0) {
    Write-Host "[DeepDive] 打包失败，退出码 $LASTEXITCODE" -ForegroundColor Red
    exit $LASTEXITCODE
}

$OutExe = Join-Path $DistDir 'DeepDive.exe'
if (Test-Path -LiteralPath $OutExe) {
    $mb = [math]::Round((Get-Item -LiteralPath $OutExe).Length / 1MB, 1)
    Write-Host "[DeepDive] 打包成功：$OutExe ($mb MB)" -ForegroundColor Green
} else {
    Write-Host '[DeepDive] 未生成 dist\DeepDive.exe' -ForegroundColor Red
    exit 1
}
