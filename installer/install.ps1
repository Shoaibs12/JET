<#
.SYNOPSIS
  JET Python sidecar setup (Brick 7 installer support).
.DESCRIPTION
  Idempotent, per-user, no admin rights needed:
  - finds Python 3.12+ (py launcher preferred)
  - creates .venv next to the repo/install root if missing
  - installs requirements.txt into the venv
  - optionally installs OCR (pytesseract; Tesseract binary is separate) and
    UIA (pywinauto) extras
  - creates .env from .env.example only if missing (never overwrites keys)
  - creates models/ folders used by wake + speaker verification
  Keys themselves are entered afterwards in the first-run wizard:
  start JET, then open http://127.0.0.1:8765/setup
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File installer\install.ps1 -WithOcr -WithUia
#>
[CmdletBinding()]
param(
    [switch]$WithOcr,
    [switch]$WithUia,
    [string]$InstallRoot = (Split-Path -Parent $PSScriptRoot)
)

$ErrorActionPreference = "Stop"
Set-Location $InstallRoot
Write-Host "[JET] Install root: $InstallRoot"

# --- Find Python 3.12+ -------------------------------------------------------
$pythonCmd = $null
foreach ($candidate in @(@("py", "-3.12"), @("py", "-3"), @("python", $null))) {
    $exe = Get-Command $candidate[0] -ErrorAction SilentlyContinue
    if (-not $exe) { continue }
    $args = @()
    if ($candidate[1]) { $args += $candidate[1] }
    try {
        $version = & $exe.Source @args -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"
        $parts = $version.Trim().Split(".")
        if ([int]$parts[0] -eq 3 -and [int]$parts[1] -ge 12) {
            $pythonCmd = @{ Exe = $exe.Source; Args = $args }
            Write-Host "[JET] Using Python $version ($($exe.Source) $($args -join ' '))"
            break
        }
        Write-Host "[JET] Skipping Python $version (need 3.12+)"
    } catch { continue }
}
if (-not $pythonCmd) {
    throw "Python 3.12+ not found. Install it from https://www.python.org/downloads/ (tick 'Add python.exe to PATH'), then re-run."
}

# --- Virtual environment -----------------------------------------------------
$venvPython = Join-Path $InstallRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPython)) {
    Write-Host "[JET] Creating .venv ..."
    & $pythonCmd.Exe @($pythonCmd.Args) -m venv (Join-Path $InstallRoot ".venv")
    if ($LASTEXITCODE -ne 0) { throw "venv creation failed (exit $LASTEXITCODE)" }
} else {
    Write-Host "[JET] .venv already exists, reusing it."
}

# --- Dependencies -------------------------------------------------------------
Write-Host "[JET] Installing Python dependencies (requirements.txt) ..."
& $venvPython -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) { throw "pip upgrade failed (exit $LASTEXITCODE)" }
& $venvPython -m pip install -r (Join-Path $InstallRoot "requirements.txt")
if ($LASTEXITCODE -ne 0) { throw "requirements install failed (exit $LASTEXITCODE)" }

if ($WithOcr) {
    Write-Host "[JET] Installing OCR extra (pytesseract). NOTE: the Tesseract OCR"
    Write-Host "      binary must also be installed separately (UB-Mannheim build)"
    Write-Host "      and on PATH, otherwise read_screen reports OCR unavailable."
    & $venvPython -m pip install pytesseract
    if ($LASTEXITCODE -ne 0) { throw "pytesseract install failed (exit $LASTEXITCODE)" }
}
if ($WithUia) {
    Write-Host "[JET] Installing UIA extra (pywinauto) ..."
    & $venvPython -m pip install pywinauto
    if ($LASTEXITCODE -ne 0) { throw "pywinauto install failed (exit $LASTEXITCODE)" }
}

# --- Local files (never overwrite user data) ---------------------------------
$envFile = Join-Path $InstallRoot ".env"
$envExample = Join-Path $InstallRoot ".env.example"
if (-not (Test-Path $envFile) -and (Test-Path $envExample)) {
    Copy-Item $envExample $envFile
    Write-Host "[JET] Created .env from .env.example (add keys via the setup wizard)."
} elseif (Test-Path $envFile) {
    Write-Host "[JET] Existing .env kept untouched."
}
foreach ($dir in @("models", "models\speaker")) {
    $full = Join-Path $InstallRoot $dir
    if (-not (Test-Path $full)) { New-Item -ItemType Directory -Path $full | Out-Null }
}

Write-Host ""
Write-Host "[JET] Sidecar setup complete."
Write-Host "  1. Start JET:            run_jet.bat   (or: .venv\Scripts\python.exe server.py)"
Write-Host "  2. First-run wizard:     http://127.0.0.1:8765/setup"
Write-Host "  3. Main UI:              http://127.0.0.1:8765"
Write-Host "  Wake (Vosk) and speaker models are large local downloads; see docs/INSTALLER.md."
