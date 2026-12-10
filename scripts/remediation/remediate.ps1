<#
.SYNOPSIS
    The human side of remediation: list, show, propose, approve or reject a fix.

.DESCRIPTION
    IncidentLens never fixes anything on its own. The remediator (or a person, with -Propose)
    PROPOSES an allowlisted action; a PERSON approves it here; only then does the remediator
    carry it out (in C4a: a dry run that checks and reports, without changing anything).
    Guide: docs/remediation.md.

    -List and -Show only read. -Approve, -Reject and -Propose send the approval token, which
    the script reads from the Secret remediation-approval-token at the moment it is needed:
    it is kept as a SecureString, never printed, and never written to disk.

    The script opens a temporary port-forward to incident-manager on the LOCAL kind cluster
    (context kind-incidentlens) and closes it at the end.

    -Reject also withdraws an APPROVED remediation that the remediator hasn't started yet.

    -Wait <id> [-TimeoutMinutes 30] waits until the remediation ends (also while it still waits
    for an approval), then prints the result. Exit code 0 only for `succeeded`. Used inside
    argocd-account.ps1 -During { ... } so the Argo CD account is enabled only for that one run.

    EMERGENCY STOP (docs/remediation.md, "Emergency stop"):
      -EmergencyStop     pauses Argo CD (root app + remediator app, so self-heal can't undo it),
                         scales the remediator to 0 pods, disables its Argo CD account, and lists
                         approvals still waiting: withdraw each with -Reject. Nothing can be
                         claimed or executed. -ResumeRemediator does NOT re-enable the account.
      -ResumeRemediator  resumes Argo CD (it restores the remediator from Git). Refuses while an
                         approval is still waiting, unless -Force.

.EXAMPLE
    ./scripts/remediation/remediate.ps1 -List
    ./scripts/remediation/remediate.ps1 -Show 3
    ./scripts/remediation/remediate.ps1 -Approve 3 -Approver "Siddhi" -Comment "RCA matches the dashboard"
    ./scripts/remediation/remediate.ps1 -Reject 3 -Approver "Siddhi" -Comment "Fix Git instead"
    ./scripts/remediation/remediate.ps1 -Propose -IncidentId <uuid> -Action restart_deployment `
        -Target inventory -Reason "Pod stuck after the database came back" -Actor "Siddhi"
    ./scripts/remediation/remediate.ps1 -EmergencyStop
    ./scripts/remediation/remediate.ps1 -ResumeRemediator
#>
[CmdletBinding(SupportsShouldProcess, ConfirmImpact = 'High', DefaultParameterSetName = 'List')]
param(
    [Parameter(ParameterSetName = 'List')][switch]$List,
    [Parameter(ParameterSetName = 'List')][switch]$All,
    [Parameter(ParameterSetName = 'Show', Mandatory)][int]$Show,
    [Parameter(ParameterSetName = 'Approve', Mandatory)][int]$Approve,
    [Parameter(ParameterSetName = 'Reject', Mandatory)][int]$Reject,
    [Parameter(ParameterSetName = 'Approve', Mandatory)]
    [Parameter(ParameterSetName = 'Reject', Mandatory)]
    [ValidatePattern('^[A-Za-z0-9._\- ]+$')][string]$Approver,
    [Parameter(ParameterSetName = 'Approve')]
    [Parameter(ParameterSetName = 'Reject')][string]$Comment,
    [Parameter(ParameterSetName = 'Propose', Mandatory)][switch]$Propose,
    [Parameter(ParameterSetName = 'Propose', Mandatory)][guid]$IncidentId,
    [Parameter(ParameterSetName = 'Propose', Mandatory)]
    [ValidateSet('sync_app', 'restart_deployment')][string]$Action,
    [Parameter(ParameterSetName = 'Propose', Mandatory)]
    [ValidateSet('orders', 'payments', 'inventory')][string]$Target,
    [Parameter(ParameterSetName = 'Propose', Mandatory)][ValidateLength(5, 2000)][string]$Reason,
    [Parameter(ParameterSetName = 'Propose', Mandatory)]
    [ValidatePattern('^[A-Za-z0-9._\- ]+$')][string]$Actor,
    [Parameter(ParameterSetName = 'EmergencyStop', Mandatory)][switch]$EmergencyStop,
    [Parameter(ParameterSetName = 'Resume', Mandatory)][switch]$ResumeRemediator,
    [Parameter(ParameterSetName = 'Resume')][switch]$Force,
    [Parameter(ParameterSetName = 'Wait', Mandatory)][int]$Wait,
    [Parameter(ParameterSetName = 'Wait')][ValidateRange(1, 120)][int]$TimeoutMinutes = 30,
    [int]$LocalPort = 18004
)

$ErrorActionPreference = 'Stop'
$Context = 'kind-incidentlens'
$Namespace = 'incidentlens'
$Url = "http://localhost:$LocalPort"

function Get-ApprovalToken {
    # Read at the moment of use; the plain value only exists inside this function.
    $encoded = & kubectl --context $Context -n $Namespace get secret remediation-approval-token `
        -o 'jsonpath={.data.token}' 2>$null
    if ($LASTEXITCODE -ne 0 -or -not $encoded) {
        throw "Secret remediation-approval-token not found. Create it first (docs/remediation.md, 'Setup')."
    }
    $plain = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($encoded))
    $secure = ConvertTo-SecureString $plain -AsPlainText -Force
    Remove-Variable plain, encoded
    return $secure
}

function Invoke-Api([string]$Method, [string]$Path, [object]$Body, [switch]$WithToken) {
    $request = @{ Method = $Method; Uri = "$Url$Path"; TimeoutSec = 15 }
    if ($null -ne $Body) {
        $request.Body = ($Body | ConvertTo-Json -Depth 5)
        $request.ContentType = 'application/json'
    }
    if ($WithToken) {
        # http://localhost is the kubectl port-forward: the hop to the cluster runs inside kubectl's
        # encrypted connection to the API server, so plain HTTP here never leaves this PC.
        $request.Authentication = 'Bearer'; $request.Token = Get-ApprovalToken
        $request.AllowUnencryptedAuthentication = $true
    }
    try { return Invoke-RestMethod @request }
    catch {
        if (-not $_.Exception.Response) { throw "Request to $Path failed: $($_.Exception.Message)" }
        $detail = $_.ErrorDetails.Message
        try { $detail = ($detail | ConvertFrom-Json).detail } catch { }
        $code = $_.Exception.Response.StatusCode.value__
        throw "incident-manager answered $code : $detail"
    }
}

function Format-Remediation($r) {
    $decided = if ($r.decided_by) { "  decided by $($r.decided_by) at $($r.decided_at)" } else { '' }
    Write-Host ("#{0}  {1,-10} {2} {3}  (incident {4}, {5}, proposed by {6} at {7})" -f
        $r.id, $r.status, $r.action, $r.target, $r.incident_id, $r.source, $r.proposed_by, $r.proposed_at)
    Write-Host "     reason: $($r.reason)"
    if ($decided) { Write-Host "    $decided$(if ($r.decision_comment) { " - $($r.decision_comment)" })" }
    if ($r.outcome_summary) { Write-Host "     outcome: $($r.outcome_summary)" }
}

$Repo = (Resolve-Path "$PSScriptRoot/../..").Path

function Invoke-Kube {
    $out = & kubectl --context $Context @args 2>&1
    if ($LASTEXITCODE -ne 0) { throw "kubectl $($args -join ' ') failed: $out" }
    $out
}

function Get-Waiting {
    @(Invoke-Api GET '/remediations?status=approved' | ForEach-Object { $_ })
}

$forward = $null
try {
    if ($PSCmdlet.ParameterSetName -eq 'EmergencyStop') {
        # Order matters: pause Argo CD FIRST, or self-heal would scale the remediator back up.
        $pause = Join-Path $Repo 'deploy/argocd/pause-sync.yaml'
        Invoke-Kube -n argocd patch application incidentlens-root --type merge --patch-file $pause | Out-Null
        Invoke-Kube -n argocd patch application remediator --type merge --patch-file $pause | Out-Null
        Invoke-Kube -n $Namespace scale deployment remediator --replicas=0 | Out-Null
        foreach ($i in 1..60) {        # wait until the pod is really gone (at most ~60 s)
            $left = @(& kubectl --context $Context -n $Namespace get pods -l app.kubernetes.io/name=remediator -o name 2>$null)
            if (-not $left.Count) { break }
            Start-Sleep -Seconds 1
        }
        if ($left.Count) { throw "remediator pod(s) still running after 60 s: $($left -join ', ')" }
        # Also disable the Argo CD account: every remediator token stops working at once.
        & (Join-Path $PSScriptRoot 'argocd-account.ps1') -Disable -Context $Context
        Write-Host 'EMERGENCY STOP: Argo CD paused (incidentlens-root, remediator); remediator scaled to 0 pods; Argo CD account remediator disabled.' -ForegroundColor Yellow
        Write-Host 'Nothing can claim or execute a remediation now. A running one may still finish its single request.'
    }
    $forward = Start-Process kubectl -PassThru -WindowStyle Hidden -ArgumentList @(
        '--context', $Context, '-n', $Namespace, 'port-forward', 'svc/incident-manager', "${LocalPort}:8004")
    $ready = $false
    foreach ($i in 1..20) {
        Start-Sleep -Milliseconds 500
        try { Invoke-RestMethod "$Url/health" -TimeoutSec 2 | Out-Null; $ready = $true; break } catch { }
    }
    if (-not $ready) { throw "incident-manager did not answer on $Url. Is the kind cluster running?" }

    switch ($PSCmdlet.ParameterSetName) {
        'EmergencyStop' {
            $waiting = Get-Waiting
            if ($waiting.Count) {
                Write-Host "`nApproved and not started - withdraw each so it can't run after a resume:" -ForegroundColor Yellow
                foreach ($r in $waiting) {
                    Format-Remediation $r
                    Write-Host "     ./scripts/remediation/remediate.ps1 -Reject $($r.id) -Approver <your name> -Comment 'emergency stop'"
                }
            } else { Write-Host 'No approved remediation is waiting.' }
            Write-Host "`nTo resume later: ./scripts/remediation/remediate.ps1 -ResumeRemediator"
        }
        'Resume' {
            $waiting = Get-Waiting
            if ($waiting.Count -and -not $Force) {
                $waiting | ForEach-Object { Format-Remediation $_ }
                throw "$($waiting.Count) approved remediation(s) would run as soon as the remediator is back. Withdraw them with -Reject first (or use -Force)."
            }
            if ($PSCmdlet.ShouldProcess('Argo CD (all apps follow Git again) and the remediator', 'Resume')) {
                Invoke-Kube apply -f (Join-Path $Repo 'deploy/argocd/root-app.yaml') | Out-Null
                Invoke-Kube -n argocd patch application incidentlens-root --type merge `
                    --patch-file (Join-Path $Repo 'deploy/argocd/sync-now.yaml') | Out-Null
                Write-Host 'Argo CD resumed: it restores the remediator (and every app) from Git within ~1 min.' -ForegroundColor Green
                Write-Host 'Note: this also resumes any app paused for a drill.'
            }
        }
        'List' {
            $query = if ($All) { '?limit=50' } else { '?status=proposed&status=approved&status=running' }
            # Invoke-RestMethod returns a JSON array as ONE object: unroll it into its items.
            $items = @(Invoke-Api GET "/remediations$query" | ForEach-Object { $_ })
            if (-not $items.Count) {
                Write-Host $(if ($All) { 'No remediations yet.' } else { 'Nothing waiting (use -All for the history).' })
            }
            foreach ($r in $items) { Format-Remediation $r }
        }
        'Show' {
            $r = Invoke-Api GET "/remediations/$Show"
            Format-Remediation $r
            Write-Host ''
            Write-Host 'Audit trail:'
            foreach ($a in $r.audit) { Write-Host ("  {0}  {1,-10} {2}: {3}" -f $a.at, $a.step, $a.actor, $a.message) }
            if ($r.outcome) {
                Write-Host ''
                Write-Host 'Outcome details:'
                $r.outcome | ConvertTo-Json -Depth 6
            }
        }
        'Approve' {
            $r = Invoke-Api GET "/remediations/$Approve"
            Format-Remediation $r
            if ($r.status -ne 'proposed') { throw "#$Approve is $($r.status), not proposed: nothing to approve." }
            if ($PSCmdlet.ShouldProcess("#$Approve $($r.action) $($r.target)", 'Approve remediation')) {
                $done = Invoke-Api POST "/remediations/$Approve/approve" @{ approver = $Approver; comment = $Comment } -WithToken
                Write-Host "Approved #$($done.id). The remediator picks it up within ~15 s; follow it with -Show $($done.id)." -ForegroundColor Green
            }
        }
        'Reject' {
            $done = Invoke-Api POST "/remediations/$Reject/reject" @{ approver = $Approver; comment = $Comment } -WithToken
            $what = if ($done.audit[-1].message -like 'approval withdrawn*') { 'Approval withdrawn for' } else { 'Rejected' }
            Write-Host "$what #$($done.id)." -ForegroundColor Yellow
        }
        'Wait' {
            # Waits until the remediation ends (also while it still waits for an approval) and
            # prints the result. Exit code 0 only for `succeeded`.
            $final = 'succeeded', 'failed', 'refused', 'dry_run', 'rejected', 'expired'
            $deadline = (Get-Date).AddMinutes($TimeoutMinutes)
            $last = ''
            while ($true) {
                $r = Invoke-Api GET "/remediations/$Wait"
                if ($r.status -ne $last) { Write-Host ("{0:HH:mm:ss}  #{1} is {2}" -f (Get-Date), $Wait, $r.status); $last = $r.status }
                if ($r.status -in $final) { break }
                if ((Get-Date) -gt $deadline) { throw "#$Wait is still $($r.status) after $TimeoutMinutes min (it keeps going; follow it with -Show $Wait)" }
                Start-Sleep -Seconds 5
            }
            Format-Remediation $r
            if ($r.status -ne 'succeeded') { exit 1 }
        }
        'Propose' {
            $body = @{ action = $Action; target = $Target; reason = $Reason; actor = $Actor }
            $done = Invoke-Api POST "/incidents/$IncidentId/remediations" $body -WithToken
            Format-Remediation $done
            Write-Host "Proposed #$($done.id). It still needs an approval: -Approve $($done.id) -Approver <name>." -ForegroundColor Green
        }
    }
} finally {
    if ($forward -and -not $forward.HasExited) { Stop-Process -Id $forward.Id -Force }
}
