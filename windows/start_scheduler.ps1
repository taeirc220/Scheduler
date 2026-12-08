# Instructor's day-to-day launcher (see INSTALL.md). Run via the desktop shortcut, which
# points at start_scheduler.vbs so no terminal window ever appears -- this script still works
# if double-clicked directly, but PowerShell's own window will flash briefly in that case.
#
# What it does, in order: (1) if the server is already running, just open the browser and
# exit -- never start a second copy; (2) fetch git tags and switch to the latest release tag
# (never main) if the checkout isn't already on it -- if no v* tag exists at all, shows a
# Hebrew warning (not a silent no-op) and continues on the current checkout, since that's only
# expected on a pre-release/rehearsal install, never a real one once v1.0 is tagged; (3)
# reinstall/rebuild only when pyproject.toml or frontend/package-lock.json changed since the
# last run; (4) start uvicorn hidden, wait for /api/health, then open the browser. Any failure
# shows a Hebrew message box (CLAUDE.md: UI-facing text is Hebrew) and writes details to this
# install's own data dir (C:\SchedulerData by default, or whatever setup_scheduler.ps1
# -DataDir set, read back from the .scheduler_data_dir marker below) under logs\.
$ErrorActionPreference = 'Stop'

$repoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $repoRoot

# Read back what setup_scheduler.ps1 recorded for this install (its own data dir and port --
# both default to C:\SchedulerData / 8000, but a dress-rehearsal install can use different
# ones so it never collides with a real install on the same machine). Falls back to the
# defaults if the marker files are missing, e.g. an install made before this existed.
$dataDirMarker = Join-Path $repoRoot '.scheduler_data_dir'
$portMarker = Join-Path $repoRoot '.scheduler_port'
$dataDir = if (Test-Path $dataDirMarker) { (Get-Content $dataDirMarker -Raw).Trim() } else { 'C:\SchedulerData' }
$port = if (Test-Path $portMarker) { (Get-Content $portMarker -Raw).Trim() } else { '8000' }
$baseUrl = "http://127.0.0.1:$port"

$logDir = Join-Path $dataDir 'logs'
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$logFile = Join-Path $logDir ('launcher_{0}.log' -f (Get-Date -Format 'yyyy-MM-dd'))

function Write-Log {
    param([string]$Message)
    Add-Content -Path $logFile -Value ('{0} {1}' -f (Get-Date -Format 's'), $Message)
}

function Show-Error {
    param([string]$HebrewMessage)
    Write-Log "ERROR: $HebrewMessage"
    Add-Type -AssemblyName System.Windows.Forms
    [System.Windows.Forms.MessageBox]::Show(
        "$HebrewMessage`n`nפרטים מלאים ביומן: $logFile",
        'שגיאה בהפעלת מערכת השיעורים',
        [System.Windows.Forms.MessageBoxButtons]::OK,
        [System.Windows.Forms.MessageBoxIcon]::Error
    ) | Out-Null
}

function Show-Warning {
    param([string]$HebrewMessage)
    Write-Log "WARNING: $HebrewMessage"
    Add-Type -AssemblyName System.Windows.Forms
    [System.Windows.Forms.MessageBox]::Show(
        $HebrewMessage,
        'מערכת שיעורי נהיגה',
        [System.Windows.Forms.MessageBoxButtons]::OK,
        [System.Windows.Forms.MessageBoxIcon]::Warning
    ) | Out-Null
}

function Test-ServerHealthy {
    try {
        $resp = Invoke-WebRequest -Uri "$baseUrl/api/health" -TimeoutSec 2 -UseBasicParsing
        return $resp.StatusCode -eq 200
    } catch {
        return $false
    }
}

try {
    Write-Log '--- start_scheduler.ps1 starting ---'

    if (Test-ServerHealthy) {
        Write-Log 'already running; opening browser only'
        Start-Process "$baseUrl/"
        exit 0
    }

    $venvPython = Join-Path $repoRoot '.venv\Scripts\python.exe'
    if (-not (Test-Path $venvPython)) {
        Show-Error "ההתקנה הראשונית של המערכת לא הושלמה (לא נמצא .venv).`nיש להריץ את setup_scheduler.ps1, או לפנות למי שהתקין את המערכת."
        exit 1
    }

    # 1. Releases: fetch tags, switch to the latest release tag if it's newer than what's
    # checked out. Never touches main. A dirty working tree (local edits) is left alone --
    # that should only happen if someone's been editing files directly on this PC, and
    # auto-discarding those silently would be worse than just skipping the tag switch.
    $gitStatusOutput = & git status --porcelain 2>&1
    if ($LASTEXITCODE -ne 0) {
        Show-Error "שגיאה בגישה לריפוזיטורי של התוכנה (git status נכשל).`n$gitStatusOutput"
        exit 1
    }
    if ($gitStatusOutput) {
        Write-Log "local changes present in the checkout; skipping tag switch: $gitStatusOutput"
    } else {
        Write-Log 'fetching tags'
        & git fetch --tags --quiet 2>&1 | ForEach-Object { Write-Log $_ }
        if ($LASTEXITCODE -ne 0) {
            Show-Error "לא ניתן להתחבר לשרת העדכונים (git fetch נכשל). ייתכן שאין חיבור לאינטרנט.`nהמערכת תמשיך עם הגרסה הקיימת."
            Write-Log 'fetch failed; continuing with the current checkout'
        } else {
            $latestTag = (& git tag --list 'v*' --sort=-v:refname | Select-Object -First 1)
            if ($latestTag) {
                $currentTag = (& git describe --tags --exact-match 2>$null)
                if ($currentTag -ne $latestTag) {
                    Write-Log "switching from '$currentTag' to latest release '$latestTag'"
                    & git checkout --quiet $latestTag 2>&1 | ForEach-Object { Write-Log $_ }
                    if ($LASTEXITCODE -ne 0) {
                        Show-Error "נכשל המעבר לגרסה האחרונה ($latestTag)."
                        exit 1
                    }
                } else {
                    Write-Log "already on latest release $latestTag"
                }
            } else {
                Write-Log 'no release tags found (v*); staying on current checkout'
                Show-Warning "לא נמצאה אף תגית גרסה רשמית (v*) בריפוזיטורי.`nהמערכת תמשיך לפעול עם הגרסה הנוכחית (לא גרסה רשמית) -- מתאים לבדיקות, לא למחשב התפעולי."
            }
        }
    }

    # 2. Reinstall / rebuild only when their inputs changed since the last run.
    $hashFile = Join-Path $dataDir '.install_hash'
    $pyprojectHash = (Get-FileHash (Join-Path $repoRoot 'pyproject.toml') -Algorithm SHA256).Hash
    $lockPath = Join-Path $repoRoot 'frontend\package-lock.json'
    $frontendHash = if (Test-Path $lockPath) { (Get-FileHash $lockPath -Algorithm SHA256).Hash } else { 'none' }
    $currentHash = "$pyprojectHash|$frontendHash"
    $previousHash = if (Test-Path $hashFile) { (Get-Content $hashFile -Raw) } else { '' }
    $distIndex = Join-Path $repoRoot 'frontend\dist\index.html'
    $needsInstall = ($currentHash -ne $previousHash) -or (-not (Test-Path $distIndex))

    if ($needsInstall) {
        Write-Log 'dependencies changed (or dist missing) -- reinstalling and rebuilding'

        & $venvPython -m pip install --quiet -e $repoRoot 2>&1 | ForEach-Object { Write-Log $_ }
        if ($LASTEXITCODE -ne 0) {
            Show-Error 'נכשלה התקנת תלויות השרת (Python / pip).'
            exit 1
        }

        & npm --prefix (Join-Path $repoRoot 'frontend') install --no-fund --no-audit 2>&1 |
            ForEach-Object { Write-Log $_ }
        if ($LASTEXITCODE -ne 0) {
            Show-Error 'נכשלה התקנת תלויות הממשק (npm install).'
            exit 1
        }

        & npm --prefix (Join-Path $repoRoot 'frontend') run build 2>&1 | ForEach-Object { Write-Log $_ }
        if ($LASTEXITCODE -ne 0) {
            Show-Error 'נכשלה בנייית הממשק (npm run build).'
            exit 1
        }

        Set-Content -Path $hashFile -Value $currentHash
        Write-Log 'reinstall/rebuild finished'
    } else {
        Write-Log 'dependencies unchanged; skipping reinstall/rebuild'
    }

    # 3. Start the server hidden, wait for it, then open the browser.
    Write-Log 'starting backend'
    $backend = Start-Process -FilePath $venvPython -ArgumentList @(
        '-m', 'uvicorn', 'scheduler.main:app', '--app-dir', 'backend',
        '--host', '127.0.0.1', '--port', $port
    ) -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput (Join-Path $logDir 'backend_stdout.log') `
        -RedirectStandardError (Join-Path $logDir 'backend_stderr.log')

    $ready = $false
    for ($i = 0; $i -lt 60; $i++) {
        if ($backend.HasExited) { break }
        if (Test-ServerHealthy) { $ready = $true; break }
        Start-Sleep -Milliseconds 500
    }

    if (-not $ready) {
        Show-Error "השרת לא עלה כצפוי. יכול להיות שהפורט $port תפוס, או שיש תקלה בהגדרות (למשל קובץ .env עם מפתח Google חסר או שגוי).`nפרטים נוספים בקובצי backend_stdout.log ו-backend_stderr.log בתיקיית היומן."
        exit 1
    }

    Write-Log 'backend ready; opening browser'
    Start-Process "$baseUrl/"
    Write-Log '--- start_scheduler.ps1 finished ---'
}
catch {
    Show-Error "שגיאה לא צפויה בהפעלת המערכת: $($_.Exception.Message)"
    exit 1
}
