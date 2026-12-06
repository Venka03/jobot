$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath (Split-Path -Parent $PSScriptRoot)
if (-not (Test-Path -LiteralPath '.venv\Scripts\python.exe')) {
    python -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw 'Could not create virtual environment.' }
}
if (Get-Command uv -ErrorAction SilentlyContinue) {
    uv --system-certs pip install --python .venv\Scripts\python.exe -e '.[dev,browser]'
} else {
    .\.venv\Scripts\python.exe -m pip install -e '.[dev,browser]'
}
if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
if (-not (Test-Path -LiteralPath '.env')) { Copy-Item -LiteralPath '.env.example' -Destination '.env' }
if (-not (Test-Path -LiteralPath 'personal\profile.json')) {
    Copy-Item -LiteralPath 'personal\profile.example.json' -Destination 'personal\profile.json'
}
if (-not (Test-Path -LiteralPath 'personal\documents.json')) {
    Copy-Item -LiteralPath 'personal\documents.example.json' -Destination 'personal\documents.json'
}
if (-not (Test-Path -LiteralPath 'personal\cv\base.tex')) {
    Copy-Item -LiteralPath 'personal\cv\base.example.tex' -Destination 'personal\cv\base.tex'
}
.\.venv\Scripts\python.exe -m jobbot doctor

