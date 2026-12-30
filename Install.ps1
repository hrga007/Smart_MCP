$ErrorActionPreference = 'Stop'
$root = Join-Path $env:LOCALAPPDATA 'SmartMCP'
$python = Join-Path $root '.venv\Scripts\python.exe'
function Invoke-CheckedProgram {
    param([string]$Program, [string[]]$Arguments)
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Program exited with code $LASTEXITCODE" }
}

if (-not (Test-Path -LiteralPath $python)) {
    $base = Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\python.exe'
    if ((Get-Command py.exe -ErrorAction SilentlyContinue) -and (& py.exe --list | Select-String -Pattern '3\.12')) {
        $candidate = & py.exe -3.12 -c "import sys; print(sys.executable)" 2>$null
        if ($LASTEXITCODE -eq 0 -and $candidate) { $base = $candidate }
    }
    if (-not (Test-Path -LiteralPath $base)) {
        Invoke-CheckedProgram 'winget.exe' @('install','--exact','--id','Python.Python.3.12','--scope','user','--source','winget')
    }
    if (-not (Test-Path -LiteralPath $base)) { throw 'Install Python 3.12 x64 for this user and retry.' }
    Invoke-CheckedProgram $base @('-m','venv',(Join-Path $root '.venv'))
}
Invoke-CheckedProgram $python @('-m','pip','install','--disable-pip-version-check','-r',(Join-Path $PSScriptRoot 'requirements.txt'))
Invoke-CheckedProgram $python @('-m','pip','check')
Invoke-CheckedProgram $python @('-X','utf8',(Join-Path $PSScriptRoot 'install.py'))
