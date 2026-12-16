param(
    [string]$Profile = '',
    [string]$DshHome = '',
    [switch]$IncludeGlobal,
    [switch]$DryRun,
    [switch]$Uninstall,
    [switch]$Json
)

$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $ProjectRoot '.venv\Scripts\python.exe'
$SrcDir = Join-Path $ProjectRoot 'src'

if (-not (Test-Path -LiteralPath $Python)) {
    Write-Host '[Freefall] 未找到项目虚拟环境 (.venv\Scripts\python.exe)。' -ForegroundColor Red
    exit 1
}

$env:PYTHONPATH = $SrcDir
$argsList = @('-m', 'freefall.mcp.dsh_setup')
if ($Profile) { $argsList += @('--profile', $Profile) }
if ($DshHome) { $argsList += @('--dsh-home', $DshHome) }
if ($IncludeGlobal) { $argsList += '--global' }
if ($DryRun) { $argsList += '--dry-run' }
if ($Uninstall) { $argsList += '--uninstall' }
if ($Json) { $argsList += '--json' }

& $Python @argsList
exit $LASTEXITCODE
