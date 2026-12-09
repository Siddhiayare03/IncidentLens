<#
.SYNOPSIS
    Scores the investigator against the ground-truth labels and writes eval/results.md.

.DESCRIPTION
    Runs `python -m app.evaluate run` from the investigator's virtual environment, on this PC.
    Guide: docs/evaluation.md.

    Offline parts (always): the rules replayed on the frozen evidence (eval/snapshots/), the
    synthetic cases (eval/synthetic/) and the AI guard against the fake LLM's bad answers.
    No network, no paid API call.

    Unless -Offline is given, it also scores the reports stored in incident-manager at the time.
    For that it opens a temporary port-forward to incident-manager on the LOCAL kind cluster
    (context kind-incidentlens), reads with GET only, and closes the port-forward at the end.
    Nothing in the cluster is changed: no report is stored, no incident is touched.

    -Export first freezes the evidence of every labelled incident that has a stored report
    (eval/snapshots/). Run it after a new drill has been investigated and labelled.

.EXAMPLE
    ./scripts/eval/run-eval.ps1                # everything, results in eval/results.md
    ./scripts/eval/run-eval.ps1 -Offline       # no cluster needed (what CI checks)
    ./scripts/eval/run-eval.ps1 -Export        # freeze new snapshots, then score
#>
[CmdletBinding()]
param(
    [switch]$Offline,
    [switch]$Export,
    [int]$LocalPort = 18004
)

$ErrorActionPreference = 'Stop'
$Context = 'kind-incidentlens'
$Namespace = 'incidentlens'
$Root = Resolve-Path (Join-Path $PSScriptRoot '..\..')
$ServiceDir = Join-Path $Root 'services\investigator'
$Python = Join-Path $ServiceDir '.venv\Scripts\python.exe'
$Results = Join-Path $Root 'eval\results.md'

if (-not (Test-Path $Python)) {
    throw "No virtual environment at $Python. Create it first (docs/investigator.md, 'Run locally')."
}
if ($Offline -and $Export) { throw '-Export needs the cluster: leave out -Offline.' }

$forward = $null
$previousEncoding = [Console]::OutputEncoding
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Push-Location $ServiceDir
try {
    $evalArgs = @('-m', 'app.evaluate')
    $url = $null
    if (-not $Offline) {
        Write-Host "Port-forward to incident-manager on localhost:$LocalPort (closed at the end)..."
        $forward = Start-Process kubectl -PassThru -WindowStyle Hidden -ArgumentList @(
            '--context', $Context, '-n', $Namespace, 'port-forward', 'svc/incident-manager', "${LocalPort}:8004")
        $url = "http://localhost:$LocalPort"
        $ready = $false
        foreach ($i in 1..20) {
            Start-Sleep -Milliseconds 500
            try { Invoke-RestMethod "$url/health" -TimeoutSec 2 | Out-Null; $ready = $true; break } catch { }
        }
        if (-not $ready) { throw "incident-manager did not answer on $url. Is the kind cluster running?" }
    }

    if ($Export) {
        & $Python @evalArgs export --url $url
        if ($LASTEXITCODE -ne 0) { throw "Export failed (exit code $LASTEXITCODE)." }
    }

    $runArgs = @('run', '--out', $Results)
    if ($url) { $runArgs += @('--url', $url) }
    & $Python @evalArgs @runArgs | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "The evaluation failed (exit code $LASTEXITCODE)." }

    # The summary table, so the console shows the headline numbers.
    $lines = Get-Content $Results -Encoding utf8
    $start = [array]::IndexOf($lines, '## Summary')
    $lines[$start..($start + 8)]
    Write-Host ""
    Write-Host "Full results: $Results"
} finally {
    Pop-Location
    [Console]::OutputEncoding = $previousEncoding
    if ($forward -and -not $forward.HasExited) { Stop-Process -Id $forward.Id -Force }
}
