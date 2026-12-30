$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $projectRoot
foreach ($tool in @('git', 'uv', 'cargo')) {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) { throw "Install $tool first." }
}
$pins = Get-Content -LiteralPath upstreams.lock.json -Raw | ConvertFrom-Json
New-Item -ItemType Directory -Path .upstream -Force | Out-Null
foreach ($name in @('freefall', 'noca')) {
    $pin = $pins.$name
    $target = Join-Path '.upstream' $name
    if (-not (Test-Path -LiteralPath $target)) {
        git clone --no-checkout $pin.url $target
        if ($LASTEXITCODE -ne 0) { throw "Clone failed: $name" }
        git -C $target checkout --detach $pin.revision
        if ($LASTEXITCODE -ne 0) { throw "Checkout failed: $name" }
    }
    $actual = git -C $target rev-parse HEAD
    if ($LASTEXITCODE -ne 0 -or $actual -ne $pin.revision) { throw "Upstream revision differs: $name. Preserve your edits and review the pin." }
    if (git -C $target status --porcelain --untracked-files=no) { throw "Upstream source has local edits: $name" }
}
if (-not (Test-Path -LiteralPath .venv/Scripts/python.exe)) {
    uv venv --python 3.13
    if ($LASTEXITCODE -ne 0) { throw 'Python environment creation failed.' }
}
uv pip install --python .venv/Scripts/python.exe -e . -e .upstream/freefall
if ($LASTEXITCODE -ne 0) { throw 'Python installation failed.' }
$previousTarget = $env:CARGO_TARGET_DIR
try {
    $env:CARGO_TARGET_DIR = Join-Path $projectRoot '.local/native'
    cargo build --manifest-path .upstream/freefall/clients/Cargo.toml --package freefall-windows --release --locked
    if ($LASTEXITCODE -ne 0) { throw 'Native client build failed. Check MSVC build tools.' }
} finally { $env:CARGO_TARGET_DIR = $previousTarget }
Write-Output 'Setup complete. Configure local credentials, then run python -m noca_assistant doctor using .venv.'
