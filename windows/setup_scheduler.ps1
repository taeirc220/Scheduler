# First-time setup -- run ONCE, by the developer, on the instructor's PC. Not something the
# instructor runs himself (see INSTALL.md). Needs internet access and the read-only deploy key
# already added to the Windows machine (see docs/deploy-key.md) before this will clone.
#
# Usage:
#   powershell -NoProfile -ExecutionPolicy Bypass -File setup_scheduler.ps1 `
#       [-InstallPath 'C:\Scheduler'] [-RepoUrl 'git@github-scheduler-deploy:taeirc220/Scheduler.git'] `
#       [-DataDir 'C:\SchedulerData'] [-Port 8000] [-ShortcutName 'מערכת שיעורי נהיגה'] `
#       [-ImportDataFrom 'D:\some\folder']   # optional: folder with places.json / lesson_type_modes.json
#
# -DataDir and -Port exist mainly for a dress-rehearsal install on a non-instructor PC (e.g.
# -InstallPath C:\SchedulerTest -DataDir C:\SchedulerTestData -Port 8010) that must not collide
# with a real install's C:\SchedulerData or its port 8000. The real instructor install should
# just use the defaults for both.
param(
    [string]$InstallPath = 'C:\Scheduler',
    [string]$RepoUrl = 'git@github-scheduler-deploy:taeirc220/Scheduler.git',
    [string]$DataDir = 'C:\SchedulerData',
    [int]$Port = 8000,
    [string]$ShortcutName = 'מערכת שיעורי נהיגה',
    [string]$ImportDataFrom = ''
)
$ErrorActionPreference = 'Stop'

function Fail {
    param([string]$Message)
    Write-Host ''
    Write-Host "שגיאה: $Message" -ForegroundColor Red
    exit 1
}

function Step {
    param([string]$Message)
    Write-Host ''
    Write-Host "== $Message ==" -ForegroundColor Cyan
}

# --- 1. Check prerequisites -------------------------------------------------
Step 'בדיקת תוכניות נדרשות (Python, Node, Git)'

function Test-Command {
    param([string]$Name, [string]$Command, [string]$DownloadUrl, [string]$MinVersionNote)
    $found = Get-Command $Command -ErrorAction SilentlyContinue
    if (-not $found) {
        Fail "$Name לא מותקן. יש להתקין מכאן: $DownloadUrl`n$MinVersionNote"
    }
    Write-Host "  [OK] $Name נמצא: $($found.Source)"
}

Test-Command -Name 'Python 3.12' -Command 'py' `
    -DownloadUrl 'https://www.python.org/downloads/' `
    -MinVersionNote 'יש לבחור בגרסה 3.12 ולסמן "Add python.exe to PATH" בזמן ההתקנה.'
$pyVersionOutput = & py -3.12 --version 2>&1
if ($LASTEXITCODE -ne 0) {
    Fail "נמצא Python, אך לא גרסה 3.12 ספציפית. יש להתקין Python 3.12 מ: https://www.python.org/downloads/"
}
Write-Host "  [OK] $pyVersionOutput"

Test-Command -Name 'Node.js' -Command 'node' `
    -DownloadUrl 'https://nodejs.org/' `
    -MinVersionNote 'יש להתקין את גרסת ה-LTS (מומלץ Node 24).'

Test-Command -Name 'Git' -Command 'git' `
    -DownloadUrl 'https://git-scm.com/download/win' `
    -MinVersionNote ''

# --- 2. Clone the repo (read-only deploy key -- docs/deploy-key.md) --------
Step "שכפול הריפוזיטורי ל-$InstallPath"
if (Test-Path $InstallPath) {
    Fail "התיקייה $InstallPath כבר קיימת. יש למחוק אותה או לבחור נתיב אחר (-InstallPath) לפני הרצה חוזרת."
}
& git clone --quiet $RepoUrl $InstallPath
if ($LASTEXITCODE -ne 0) {
    Fail ("השכפול נכשל. ודא שמפתח ה-deploy key כבר הוגדר על המחשב הזה -- ראה docs/deploy-key.md -- " +
          "ושיש חיבור לאינטרנט.")
}

Set-Location $InstallPath

Step 'מעבר לגרסה האחרונה (tag)'
& git fetch --tags --quiet
$latestTag = (& git tag --list 'v*' --sort=-v:refname | Select-Object -First 1)
if ($latestTag) {
    & git checkout --quiet $latestTag
    Write-Host "  [OK] עבר לגרסה $latestTag"
} else {
    Write-Host '  אין עדיין תגית גרסה (v*) -- נשאר על main.' -ForegroundColor Yellow
}

# --- 3. Data dir: logs + the non-personal, persisted stores ----------------
Step "יצירת תיקיית הנתונים $DataDir"
$dataDir = $DataDir
New-Item -ItemType Directory -Force -Path $dataDir | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $dataDir 'logs') | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $dataDir 'backups') | Out-Null
Write-Host "  [OK] $dataDir"

# Marker files inside the install itself (gitignored, untouched by `git checkout` when the
# launcher switches tags) so start_scheduler.ps1 knows this install's own data dir and port
# without needing them passed in every time -- it's invoked with no arguments from the desktop
# shortcut.
Set-Content -Path (Join-Path $InstallPath '.scheduler_data_dir') -Value $dataDir -NoNewline
Set-Content -Path (Join-Path $InstallPath '.scheduler_port') -Value $Port -NoNewline

# --- 4. .env : Google API key + data-file locations outside the repo ------
# Keeping these three files under C:\SchedulerData (not the repo's own data\ folder) means a
# later release's `git checkout` (see start_scheduler.ps1) never touches the instructor's own
# places / lesson-type preferences / fairness history. CLAUDE.md: home addresses are never
# persisted anywhere -- these three files hold none.
Step 'הגדרת מפתח Google Maps API'
$googleKey = Read-Host 'הדבק כאן את מפתח ה-Google Maps API'
if (-not $googleKey) {
    Fail 'לא הוזן מפתח. יש להריץ את הסקריפט מחדש עם מפתח תקין.'
}
$envPath = Join-Path $InstallPath '.env'
@(
    "GOOGLE_MAPS_API_KEY=$googleKey"
    "PLACES_FILE=$dataDir\places.json"
    "LESSON_TYPE_MODES_FILE=$dataDir\lesson_type_modes.json"
    "FAIRNESS_STATE_FILE=$dataDir\schedule_fairness_state.json"
    "PLACES_BACKUP_DIR=$dataDir\backups"
) | Set-Content -Path $envPath -Encoding utf8
Write-Host "  [OK] נכתב $envPath"

# --- 5. Install + build -----------------------------------------------------
Step 'יצירת venv והתקנת תלויות Python'
& py -3.12 -m venv (Join-Path $InstallPath '.venv')
$venvPython = Join-Path $InstallPath '.venv\Scripts\python.exe'
& $venvPython -m pip install --quiet --upgrade pip
& $venvPython -m pip install --quiet -e $InstallPath
if ($LASTEXITCODE -ne 0) { Fail 'התקנת תלויות ה-Python נכשלה.' }
Write-Host '  [OK]'

Step 'התקנת תלויות ובנייית הממשק (npm)'
& npm --prefix (Join-Path $InstallPath 'frontend') install --no-fund --no-audit
if ($LASTEXITCODE -ne 0) { Fail 'npm install נכשל.' }
& npm --prefix (Join-Path $InstallPath 'frontend') run build
if ($LASTEXITCODE -ne 0) { Fail 'npm run build נכשל.' }
Write-Host '  [OK]'

$pyprojectHash = (Get-FileHash (Join-Path $InstallPath 'pyproject.toml') -Algorithm SHA256).Hash
$lockPath = Join-Path $InstallPath 'frontend\package-lock.json'
$frontendHash = if (Test-Path $lockPath) { (Get-FileHash $lockPath -Algorithm SHA256).Hash } else { 'none' }
Set-Content -Path (Join-Path $dataDir '.install_hash') -Value "$pyprojectHash|$frontendHash"

# --- 6. Import existing places / lesson-type preferences, if given --------
if ($ImportDataFrom) {
    Step "ייבוא נתונים מ-$ImportDataFrom"
    foreach ($name in @('places.json', 'lesson_type_modes.json')) {
        $source = Join-Path $ImportDataFrom $name
        if (Test-Path $source) {
            Copy-Item -Path $source -Destination (Join-Path $dataDir $name) -Force
            Write-Host "  [OK] $name יובא"
        } else {
            Write-Host "  $name לא נמצא ב-$ImportDataFrom -- מדלג" -ForegroundColor Yellow
        }
    }
}

# --- 7. Desktop shortcut with icon -----------------------------------------
Step 'יצירת קיצור דרך בשולחן העבודה'
$shortcutPath = Join-Path ([Environment]::GetFolderPath('Desktop')) "$ShortcutName.lnk"
$wshShell = New-Object -ComObject WScript.Shell
$shortcut = $wshShell.CreateShortcut($shortcutPath)
$shortcut.TargetPath = 'wscript.exe'
$shortcut.Arguments = "`"$InstallPath\windows\start_scheduler.vbs`""
$shortcut.WorkingDirectory = $InstallPath
$shortcut.IconLocation = "$InstallPath\windows\scheduler.ico"
$shortcut.Description = $ShortcutName
$shortcut.Save()
Write-Host "  [OK] $shortcutPath"

Write-Host ''
Write-Host '=== ההתקנה הושלמה ===' -ForegroundColor Green
Write-Host 'ניתן כעת להפעיל את המערכת מהקיצור בשולחן העבודה.'
