# Checks the prerequisites for the LLM Gateway project.
# Usage:  .\check_prereqs.ps1

$ok = 0; $missing = 0

function Test-Tool($name, $cmd, $required) {
    $found = Get-Command $cmd -ErrorAction SilentlyContinue
    if ($found) {
        Write-Host "[OK]      $name" -ForegroundColor Green
        $script:ok++
    } elseif ($required) {
        Write-Host "[MISSING] $name  (required)" -ForegroundColor Red
        $script:missing++
    } else {
        Write-Host "[--]      $name  (optional / later phase)" -ForegroundColor Yellow
    }
}

Write-Host "`n== Tools ==" -ForegroundColor Cyan
Test-Tool "Python"         "python"  $true
Test-Tool "pip"            "pip"     $true
Test-Tool "Git"            "git"     $true
Test-Tool "VS Code"        "code"    $false
Test-Tool "Docker"         "docker"  $true
Test-Tool "Ollama"         "ollama"  $true
Test-Tool "k6 (Phase 5)"   "k6"      $false

Write-Host "`n== Versions ==" -ForegroundColor Cyan
$pyv = (python -c "import sys; print('%d.%d' % sys.version_info[:2])") 2>$null
if ($pyv -and [version]$pyv -ge [version]"3.11") {
    Write-Host "[OK]      Python $pyv (>= 3.11)" -ForegroundColor Green
} else {
    Write-Host "[MISSING] Python 3.11+ required (found: $pyv)" -ForegroundColor Red; $missing++
}

if (Get-Command docker -ErrorAction SilentlyContinue) {
    docker info *> $null
    if ($LASTEXITCODE -eq 0) { Write-Host "[OK]      Docker engine running" -ForegroundColor Green }
    else { Write-Host "[MISSING] Docker installed but engine not running: open Docker Desktop" -ForegroundColor Red; $missing++ }
}

Write-Host "`n== Project setup ==" -ForegroundColor Cyan
if (Test-Path ".venv")  { Write-Host "[OK]      .venv exists" -ForegroundColor Green }
else { Write-Host "[MISSING] .venv: run  python -m venv .venv" -ForegroundColor Red; $missing++ }

if (Test-Path ".env")   { Write-Host "[OK]      .env exists" -ForegroundColor Green }
else { Write-Host "[MISSING] .env: run  Copy-Item .env.example .env" -ForegroundColor Red; $missing++ }

if (Test-Path ".venv\Scripts\python.exe") {
    & .\.venv\Scripts\python.exe -c "import fastapi, httpx, redis, prometheus_client, opentelemetry" 2>$null
    if ($LASTEXITCODE -eq 0) { Write-Host "[OK]      Python packages installed" -ForegroundColor Green }
    else { Write-Host "[MISSING] Python packages: run  pip install -r requirements.txt" -ForegroundColor Red; $missing++ }
}

Write-Host ""
if ($missing -eq 0) { Write-Host "All required prerequisites are ready. Start Phase 1!" -ForegroundColor Green }
else { Write-Host "$missing required item(s) missing. See PREREQUISITES.md." -ForegroundColor Red }
