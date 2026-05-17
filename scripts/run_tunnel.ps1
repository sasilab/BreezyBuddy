# Start BreezeBuddy AND expose it through a Cloudflare Tunnel.
# Windows / PowerShell equivalent of scripts/run_tunnel.sh.
#
# Requires `cloudflared` to be installed and on PATH:
# https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/install-and-setup/installation/

$ErrorActionPreference = "Stop"

Write-Host "🌍 Starting BreezyBuddy with public tunnel..."
Set-Location "$PSScriptRoot/.."

# Install uv if not present
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host "Installing uv..."
    irm https://astral.sh/uv/install.ps1 | iex
    $env:PATH = "$env:USERPROFILE\.local\bin;$env:PATH"
}

# Create venv and install deps
uv venv
& .venv\Scripts\Activate.ps1
uv pip install -e .

Set-Location backend

# Launch uvicorn in the background so we can run cloudflared in the foreground.
$uvicorn = Start-Process -FilePath "uvicorn" `
    -ArgumentList "main:app", "--host", "0.0.0.0", "--port", "8000" `
    -PassThru -NoNewWindow

try {
    Start-Sleep -Seconds 2
    cloudflared tunnel --url http://localhost:8000
}
finally {
    # Make sure the background uvicorn is killed when cloudflared exits
    # or when the user hits Ctrl+C.
    if ($uvicorn -and -not $uvicorn.HasExited) {
        Stop-Process -Id $uvicorn.Id -Force -ErrorAction SilentlyContinue
    }
}
