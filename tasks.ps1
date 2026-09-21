# Windows equivalent of the Makefile: .\tasks.ps1 install|dev|test|lint
param(
    [Parameter(Mandatory)]
    [ValidateSet('install', 'dev', 'test', 'lint')]
    [string]$Task
)

$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

$venvPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path $venvPython)) {
    if ($Task -ne 'install') { throw 'No .venv found. Run: .\tasks.ps1 install' }
    py -3.12 -m venv .venv
}
$py = $venvPython

function Invoke-Checked {
    param([scriptblock]$Command)
    & $Command
    if ($LASTEXITCODE -ne 0) { throw "Command failed with exit code $LASTEXITCODE" }
}

switch ($Task) {
    'install' {
        Invoke-Checked { & $py -m pip install -e '.[dev]' }
        Invoke-Checked { npm --prefix frontend install }
    }
    'dev' {
        # Backend on :8000 and Vite on :5173 (Vite proxies /api to the backend)
        $backend = Start-Process -FilePath $py -PassThru -NoNewWindow -ArgumentList @(
            '-m', 'uvicorn', 'scheduler.main:app', '--app-dir', 'backend', '--reload', '--port', '8000'
        )
        try { npm --prefix frontend run dev }
        finally { Stop-Process -Id $backend.Id -Force -ErrorAction SilentlyContinue }
    }
    'test' {
        Invoke-Checked { & $py -m pytest }
    }
    'lint' {
        Invoke-Checked { & $py -m ruff check . }
        Invoke-Checked { npm --prefix frontend run lint }
        Invoke-Checked { npm --prefix frontend run build }
    }
}
