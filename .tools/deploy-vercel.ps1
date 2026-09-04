$ErrorActionPreference = 'Stop'

$repoRoot = Split-Path $PSScriptRoot -Parent
$trace = Join-Path $PSScriptRoot 'vercel-deploy.trace.log'
$cliLog = Join-Path $PSScriptRoot 'vercel-deploy.cli.log'
function Log([string]$message) {
  Add-Content -Path $trace -Value ("[{0}] {1}" -f (Get-Date -Format o), $message)
}

Log "helper start"
$oidcLine = Get-Content (Join-Path $repoRoot '.env.vercel') | Where-Object { $_ -match '^VERCEL_OIDC_TOKEN=' } | Select-Object -First 1
if (-not $oidcLine) { throw 'Missing VERCEL_OIDC_TOKEN' }

$oidc = $oidcLine.Split('=', 2)[1].Trim('"')
$env:VERCEL_OIDC_TOKEN = $oidc
Remove-Item Env:VERCEL_TOKEN,Env:HTTP_PROXY,Env:HTTPS_PROXY,Env:ALL_PROXY,Env:NO_PROXY -ErrorAction SilentlyContinue

Log "starting vercel cli"
& (Join-Path $PSScriptRoot 'vercel-cli\node_modules\.bin\vercel.cmd') deploy --prod --yes --cwd $repoRoot --debug *>&1 | Tee-Object -FilePath $cliLog
$exitCode = $LASTEXITCODE
Log ("vercel cli finished exit={0}" -f $exitCode)
if ($exitCode -ne 0) { exit $exitCode }
