<#
.SYNOPSIS
    Proves what the remediator's ServiceAccount may and may not change on a Deployment.

.DESCRIPTION
    Sends 20 changes AS the remediator's ServiceAccount (kubectl impersonation): 3 restarts that
    must be ALLOWED and 17 other changes (image, command, env, replicas, labels, scale, delete,
    other Deployments...) that must be DENIED by the RBAC Role or the admission policy
    deploy/policies/remediator-restart-only.yaml.

    SAFE: every request uses --dry-run=server. The API server runs RBAC and admission as for a
    real request, then stores NOTHING. No pod restarts, no change in the cluster.

    A denial that comes from an error inside the policy (not from one of its rules) counts as
    a FAILURE: it would prove nothing. Exit code 0 only if all 20 behave as expected.
    Guide: docs/remediation.md ("The admission policy").

.PARAMETER As
    Who to impersonate. Default: the remediator's ServiceAccount.

.EXAMPLE
    ./scripts/remediation/test-admission-policy.ps1
#>
[CmdletBinding()]
param(
    [string]$As = 'system:serviceaccount:incidentlens:remediator',
    [string[]]$AsGroup = @()
)

$ErrorActionPreference = 'Stop'
$Context = 'kind-incidentlens'
$now = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
$impersonate = @("--as=$As") + ($AsGroup | ForEach-Object { "--as-group=$_" })
$restart = @{ spec = @{ template = @{ metadata = @{ annotations = @{ 'kubectl.kubernetes.io/restartedAt' = $now } } } } } |
    ConvertTo-Json -Depth 6 -Compress
$results = [System.Collections.Generic.List[object]]::new()

function Test-Change([ValidateSet('allow', 'deny')][string]$Want, [string]$What, [string[]]$KubectlArgs,
                     [string]$Namespace = 'incidentlens') {
    $all = @('--context', $Context, '-n', $Namespace) + $KubectlArgs + @('--dry-run=server') + $impersonate
    $out = (& kubectl @all 2>&1 | Out-String).Trim()
    $got = if ($LASTEXITCODE -eq 0) { 'allow' } else { 'deny' }
    if ($out -match 'resulted in error') { $got = 'ERROR' }
    $reason = if ($got -eq 'allow') { '(accepted, nothing stored)' }
              elseif ($out -match 'denied request: (.+)') { $Matches[1] }
              elseif ($out -match 'forbidden: (.+)') { "RBAC: $($Matches[1])" }
              else { $out }
    $ok = $got -eq $Want
    $results.Add([pscustomobject]@{ Ok = $ok; Want = $Want; Got = $got; Change = $What })
    $color = if ($ok) { 'Green' } else { 'Red' }
    Write-Host ("{0,-4} {1,-5} {2,-44} {3}" -f $(if ($ok) { 'OK' } else { 'FAIL' }), $got, $What,
        ($reason -replace '\s+', ' ').Substring(0, [Math]::Min(110, ($reason -replace '\s+', ' ').Length))) -ForegroundColor $color
}

function Patch([string]$Name, [string]$Body, [string]$Type = 'merge') { @('patch', 'deployment', $Name, '--type', $Type, '-p', $Body) }

Write-Host "Impersonating $As (every request --dry-run=server: nothing is stored)`n"
Test-Change allow 'restart annotation: inventory' (Patch inventory $restart)
Test-Change allow 'restart annotation: orders' (Patch orders $restart)
Test-Change allow 'restart annotation: payments' (Patch payments $restart)
Test-Change deny 'image change' @('set', 'image', 'deployment/inventory', 'inventory=ghcr.io/evil/image:1')
Test-Change deny 'restart + image change in one patch' (Patch inventory ('[{"op":"add","path":"/spec/template/metadata/annotations/kubectl.kubernetes.io~1restartedAt","value":"' + $now + '"},{"op":"replace","path":"/spec/template/spec/containers/0/image","value":"evil:1"}]') json)
Test-Change deny 'command change' (Patch inventory '[{"op":"add","path":"/spec/template/spec/containers/0/command","value":["sh","-c","id"]}]' json)
Test-Change deny 'env var added' @('set', 'env', 'deployment/inventory', 'CHAOS_LATENCY_MS=500')
Test-Change deny 'resources changed' @('set', 'resources', 'deployment/inventory', '--limits=cpu=2')
Test-Change deny 'replicas changed' (Patch inventory '{"spec":{"replicas":3}}')
Test-Change deny 'rollout paused' (Patch inventory '{"spec":{"paused":true}}')
Test-Change deny 'strategy changed' (Patch inventory '{"spec":{"strategy":{"type":"Recreate","rollingUpdate":null}}}')
Test-Change deny 'other pod-template annotation added' (Patch inventory '{"spec":{"template":{"metadata":{"annotations":{"evil":"1"}}}}}')
Test-Change deny 'pod-template label changed' (Patch inventory '{"spec":{"template":{"metadata":{"labels":{"evil":"1"}}}}}')
Test-Change deny 'Deployment label added' (Patch inventory '{"metadata":{"labels":{"evil":"1"}}}')
Test-Change deny 'Deployment annotation added' (Patch inventory '{"metadata":{"annotations":{"evil":"1"}}}')
Test-Change deny 'restart of a non-allowlisted Deployment' (Patch incident-manager $restart)
Test-Change deny 'scale (subresource)' @('scale', 'deployment', 'inventory', '--replicas=2')
Test-Change deny 'delete' @('delete', 'deployment', 'inventory')
Test-Change deny 'create' @('create', 'deployment', 'evil', '--image=evil:1')
Test-Change deny 'restart in another namespace (monitoring)' (Patch monitoring-grafana $restart) -Namespace monitoring

$bad = @($results | Where-Object { -not $_.Ok })
Write-Host ''
if ($bad.Count) { Write-Host "RESULT: FAIL - $($bad.Count) of $($results.Count) did not behave as expected" -ForegroundColor Red; exit 1 }
Write-Host "RESULT: PASS - $($results.Count) of $($results.Count) as expected (3 allowed, 17 denied)" -ForegroundColor Green
