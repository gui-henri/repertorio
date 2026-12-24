$runtime = Join-Path $HOME '.cache/codex-runtimes/codex-primary-runtime/dependencies/python/python.exe'
if (-not (Test-Path -LiteralPath $runtime)) { $runtime = 'python' }
& $runtime -B -X utf8 (Join-Path $PSScriptRoot 'backend/sync_client.py') @args
exit $LASTEXITCODE
