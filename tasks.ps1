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
        # Backend on :8000 and Vite on :5173 (Vite proxies /api to the backend).
        #
        # No --reload here: on Windows, uvicorn's --reload spawns a separate reloader +
        # worker process tree, and the PID Start-Process hands back is none of them (confirmed
        # directly: three distinct python.exe processes from one Start-Process call, and the
        # one actually bound to :8000 wasn't $backend.Id). That makes the Stop-Process below
        # kill the wrong process on shutdown, orphaning the real backend on :8000 -- which then
        # makes the *next* run's uvicorn fail to bind the port and crash immediately, with
        # nothing here checking for that before moving on to start the frontend regardless.
        # A single plain process keeps $backend.Id accurate, so shutdown actually works.
        $backend = Start-Process -FilePath $py -PassThru -NoNewWindow -ArgumentList @(
            '-m', 'uvicorn', 'scheduler.main:app', '--app-dir', 'backend', '--port', '8000'
        )
        $ready = $false
        for ($i = 0; $i -lt 30; $i++) {
            if ($backend.HasExited) { break }
            try {
                $response = Invoke-WebRequest -Uri 'http://127.0.0.1:8000/api/health' `
                    -TimeoutSec 1 -UseBasicParsing
                if ($response.StatusCode -eq 200) { $ready = $true; break }
            } catch {}
            Start-Sleep -Milliseconds 500
        }
        if (-not $ready) {
            Stop-Process -Id $backend.Id -Force -ErrorAction SilentlyContinue
            throw ("Backend did not respond on http://127.0.0.1:8000/api/health within 15s " +
                   "(process exited: $($backend.HasExited)). Likely another process is " +
                   "already using :8000 -- check with: netstat -ano | findstr :8000 -- or run " +
                   "it directly to see the real error: " +
                   ".venv\Scripts\python.exe -m uvicorn scheduler.main:app --app-dir backend --port 8000")
        }
        Write-Host "Backend ready on http://127.0.0.1:8000"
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
