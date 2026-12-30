$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $projectRoot '.venv/Scripts/pythonw.exe'
if (-not (Test-Path -LiteralPath $python)) { throw 'Run scripts/setup.ps1 first.' }
Start-Process -FilePath $python -ArgumentList @('-m', 'noca_assistant', 'ui') -WorkingDirectory $projectRoot -WindowStyle Hidden
