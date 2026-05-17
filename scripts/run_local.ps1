# Start BreezeBuddy locally on port 8000 using uv for dependency management.
# Windows / PowerShell equivalent of scripts/run_local.sh.

$ErrorActionPreference = "Stop"

Write-Host "🌤️ Starting BreezyBuddy..."
Set-Location "$PSScriptRoot/.."

# Install uv if not present
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host "Installing uv..."
    irm https://astral.sh/uv/install.ps1 | iex
    # Pick up the freshly-installed binary in this PowerShell session.
    $env:PATH = "$env:USERPROFILE\.local\bin;$env:PATH"
}

# Create venv and install deps
uv venv
& .venv\Scripts\Activate.ps1
uv pip install -e .

Set-Location backend
Write-Host ""
Write-Host "👉 Open http://localhost:8000 in your browser"
Write-Host ""
uvicorn main:app --reload --host 0.0.0.0 --port 8000
