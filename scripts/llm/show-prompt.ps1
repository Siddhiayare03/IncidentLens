<#
.SYNOPSIS
    Shows the exact AI request for an incident, its size and estimated cost. Sends NOTHING.

.DESCRIPTION
    Runs `python -m app.llm.preview` inside the investigator pod on the LOCAL kind cluster.
    The pod collects the evidence (read-only GETs, as in every investigation), runs the rules,
    and builds the request the `anthropic` provider would send - after secret hiding - but
    never sends it and never stores a report. Use it to read what would leave the cluster,
    and to price a paid run before deciding. Guide: docs/investigator.md, "AI second opinion".

    With -FakeScript, the pod instead investigates with that scripted fake answer (offline,
    nothing stored) and prints what the guard made of it: a safe way to watch each path
    (claims removed, answers rejected...) without changing the deployment.

    Only talks to the context kind-incidentlens.

.EXAMPLE
    ./scripts/llm/show-prompt.ps1 -IncidentId 239878a2-...            # the whole request + cost
    ./scripts/llm/show-prompt.ps1 -IncidentId 239878a2-... -SummaryOnly
    ./scripts/llm/show-prompt.ps1 -IncidentId 239878a2-... -OutFile prompt.txt
    ./scripts/llm/show-prompt.ps1 -IncidentId 239878a2-... -FakeScript invented-evidence
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [ValidatePattern('^[0-9a-fA-F-]{36}$')]
    [string]$IncidentId,

    [switch]$SummaryOnly,

    # Try a scripted fake answer instead (see docs/investigator.md, "The fake's scripts").
    [ValidateSet('auto', 'disagree', 'invented-evidence', 'invented-number', 'overconfident',
                 'unknown-cause', 'uncited-root', 'malformed')]
    [string]$FakeScript,

    # Save the whole output here instead of printing it (it can be long).
    [string]$OutFile
)

$ErrorActionPreference = 'Stop'
$Context = 'kind-incidentlens'
$Namespace = 'incidentlens'

$arguments = @('--context', $Context, '-n', $Namespace, 'exec', 'deploy/investigator', '--',
               'python', '-m', 'app.llm.preview', $IncidentId)
if ($SummaryOnly) { $arguments += '--summary-only' }
if ($FakeScript) { $arguments += @('--fake-script', $FakeScript) }

# kubectl's output is UTF-8; make PowerShell read it as such.
$previous = [Console]::OutputEncoding
[Console]::OutputEncoding = [Text.Encoding]::UTF8
try {
    # Warnings and errors (stderr) are shown on the console, not mixed into the preview.
    $text = & kubectl @arguments
    if ($LASTEXITCODE -ne 0) {
        throw "The preview failed (kubectl exit code $LASTEXITCODE): see the messages above."
    }
} finally {
    [Console]::OutputEncoding = $previous
}

if ($OutFile) {
    $text | Set-Content -Path $OutFile -Encoding utf8
    Write-Host "Saved to $OutFile"
    $text | Select-Object -Last 9
} else {
    $text
}
