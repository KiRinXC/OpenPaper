$projectRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $projectRoot

python -m openpaper retry-missing-abstracts `
  --from-year 2020 `
  --to-year (Get-Date).Year `
  --min-retry-days 7

exit $LASTEXITCODE
