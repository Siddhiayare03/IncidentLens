<#
.SYNOPSIS
    Runs the IncidentLens chaos scenarios on the LOCAL kind cluster (Milestone 4.6).

.DESCRIPTION
    Start   pauses Argo CD for the affected app, injects the fault and records the start time (T0).
    Stop    removes the fault: Argo CD is resumed and puts everything back from Git.
    Report  lists the drill's incidents, sets their started_at to T0 (so MTTD is real, not 0)
            and prints time-to-detect and time-to-resolve. Run it once the alerts have resolved.

    Only ever talks to one local kind cluster (kind-incidentlens, or -Context kind-*): every kubectl call passes it explicitly,
    so another cluster in your kubeconfig (e.g. an EKS one) can never be touched.
    Guide: docs/chaos.md.

.EXAMPLE
    ./scripts/chaos/chaos.ps1 -Scenario latency -Action Start
    ./scripts/chaos/chaos.ps1 -Scenario latency -Action Stop
    ./scripts/chaos/chaos.ps1 -Action Report
#>
[CmdletBinding()]
param(
    [ValidateSet('oom', 'bad-image', 'cpu', 'db-connections', 'latency', 'bad-config', 'errors')]
    [string]$Scenario,

    [Parameter(Mandatory)]
    [ValidateSet('Start', 'Stop', 'Report')]
    [string]$Action,

    # The cluster. Default the main one; only local kind clusters (kind-*) are accepted,
    # for example kind-incidentlens-rebuild during a rebuild test (docs/rebuild.md).
    [ValidatePattern('^kind-[a-z0-9-]+$')]
    [string]$Context = 'kind-incidentlens'
)

$ErrorActionPreference = 'Stop'
$Namespace = 'incidentlens'
# Repeated in the printed hints, so a copied command targets the same cluster.
$ContextArg = if ($Context -ne 'kind-incidentlens') { " -Context $Context" } else { '' }
$Repo = (Resolve-Path "$PSScriptRoot/../..").Path
$StateFile = Join-Path ([IO.Path]::GetTempPath()) 'incidentlens-chaos.json'

# Each scenario: the Argo CD app to pause, how to inject the fault, the services whose
# incidents belong to the drill, and what we expect to see.
$Scenarios = [ordered]@{
    'oom'            = @{
        App = 'payments'; Deployment = 'payments'; Env = @{ CHAOS_MEMORY_LEAK_MB_PER_MIN = '30' }
        Services = @('payments')
        Expect = 'payments grows ~30 MB/min and is OOMKilled after ~2-3 min, again and again. IncidentLensOOMKilled, then IncidentLensContainerRestarting.'
    }
    'bad-image'      = @{
        App = 'orders'; Deployment = 'orders'; Image = 'ghcr.io/siddhiayare03/incidentlens-orders:chaos-does-not-exist'
        Services = @('orders')
        Expect = 'The new orders pod cannot pull its image; the old pod keeps serving. IncidentLensImagePullFailure after ~3 min.'
    }
    'cpu'            = @{
        App = 'payments'; Deployment = 'payments'; Env = @{ CHAOS_CPU_BURN = 'true' }
        Services = @('payments')
        Expect = 'payments uses its whole CPU limit (250m) and is throttled. IncidentLensCPUThrottling after ~11 min; requests get slower.'
    }
    'db-connections' = @{
        Job = 'deploy/chaos/db-connection-hog.yaml'
        Services = @('postgres', 'orders', 'incident-manager')
        Expect = 'A Job holds 85 of the 100 PostgreSQL connections. IncidentLensPostgresConnectionsHigh after ~6 min. Watch whether orders and incident-manager still get connections.'
    }
    'latency'        = @{
        App = 'payments'; Deployment = 'payments'; Env = @{ CHAOS_LATENCY_MS = '800' }
        Services = @('payments')
        Expect = 'Every payments request waits 800 ms. IncidentLensHighLatency after ~6 min, then the latency budget burn alerts.'
    }
    'errors'         = @{
        App = 'payments'; Deployment = 'payments'; Env = @{ CHAOS_ERROR_RATE = '0.5' }
        Services = @('payments')
        Expect = 'Half of the payments requests answer 500. IncidentLensHighErrorRate after ~6 min, IncidentLensAvailabilityBudgetFastBurn.'
    }
    'bad-config'     = @{
        App = 'orders'; Deployment = 'orders'; Env = @{ DATABASE_HOST = 'postgres-typo.incidentlens.svc' }
        Services = @('orders')
        Expect = 'The new orders pod cannot reach its database (a typo in DATABASE_HOST); the rolling update should keep the old pod serving. Which alert fires is what this drill finds out.'
    }
}

function Invoke-Kubectl {
    # Every call goes to the local cluster only.
    & kubectl --context $Context @args
    if ($LASTEXITCODE -ne 0) { throw "kubectl $($args -join ' ') failed (exit $LASTEXITCODE)" }
}

function Assert-LocalCluster {
    $contexts = & kubectl config get-contexts -o name
    if ($contexts -notcontains $Context) { throw "Context $Context not found: is the kind cluster created?" }
    $null = Invoke-Kubectl get namespace $Namespace -o name
}

function Get-Utc { (Get-Date).ToUniversalTime() }

function Suspend-ArgoApp([string]$App) {
    # Root first: otherwise it re-applies the app (and its automated sync) after the next commit.
    $patch = Join-Path $Repo 'deploy/argocd/pause-sync.yaml'
    Invoke-Kubectl -n argocd patch application incidentlens-root --type merge --patch-file $patch | Out-Null
    Invoke-Kubectl -n argocd patch application $App --type merge --patch-file $patch | Out-Null
    Write-Host "Argo CD paused: incidentlens-root and $App"
}

function Resume-Argo {
    Invoke-Kubectl apply -f (Join-Path $Repo 'deploy/argocd/root-app.yaml') | Out-Null
    Invoke-Kubectl -n argocd patch application incidentlens-root --type merge `
        --patch-file (Join-Path $Repo 'deploy/argocd/sync-now.yaml') | Out-Null
    Write-Host 'Argo CD resumed: it puts every app back as it is in Git.'
}

function Start-Scenario([string]$Name) {
    if (Test-Path $StateFile) {
        $previous = Get-Content $StateFile | ConvertFrom-Json
        if (-not $previous.stopped_at) { throw "Scenario '$($previous.scenario)' is still running: stop it first (-Scenario $($previous.scenario) -Action Stop)." }
    }
    $s = $Scenarios[$Name]
    if ($s.App) { Suspend-ArgoApp $s.App }

    $t0 = Get-Utc
    if ($s.Env) {
        # @( ) keeps it a list even with one setting; a lone string would be splatted letter by letter.
        $pairs = @($s.Env.GetEnumerator() | ForEach-Object { "$($_.Key)=$($_.Value)" })
        Invoke-Kubectl -n $Namespace set env "deployment/$($s.Deployment)" @pairs | Out-Null
        Write-Host "Fault injected: $($pairs -join ', ') on deployment/$($s.Deployment)"
    }
    elseif ($s.Image) {
        Invoke-Kubectl -n $Namespace set image "deployment/$($s.Deployment)" "$($s.Deployment)=$($s.Image)" | Out-Null
        Write-Host "Fault injected: image $($s.Image) on deployment/$($s.Deployment)"
    }
    elseif ($s.Job) {
        Invoke-Kubectl -n $Namespace apply -f (Join-Path $Repo $s.Job) | Out-Null
        Write-Host "Fault injected: Job from $($s.Job)"
    }

    @{ scenario = $Name; t0 = $t0.ToString('o'); stopped_at = $null } | ConvertTo-Json | Set-Content $StateFile
    Write-Host ''
    Write-Host "T0 = $($t0.ToString('HH:mm:ss')) UTC" -ForegroundColor Yellow
    Write-Host "Expected: $($s.Expect)"
    Write-Host ''
    Write-Host 'Watch (in another window):'
    Write-Host "  kubectl --context $Context -n $Namespace get pods -w"
    Write-Host "  kubectl --context $Context get --raw '/api/v1/namespaces/monitoring/services/monitoring-kube-prometheus-prometheus:9090/proxy/api/v1/alerts'"
    Write-Host "Stop with: ./scripts/chaos/chaos.ps1 -Scenario $Name -Action Stop$ContextArg"
}

function Wait-FaultRemoved($s) {
    # `rollout status` alone isn't enough: right after resuming, the Deployment still holds the
    # fault and its last rollout is complete, so it would report success at once.
    $deadline = (Get-Date).AddMinutes(3)
    while ($true) {
        $container = (Invoke-Kubectl -n $Namespace get "deployment/$($s.Deployment)" -o json | ConvertFrom-Json).spec.template.spec.containers[0]
        $still = @()
        if ($s.Image -and $container.image -eq $s.Image) { $still += "image $($s.Image)" }
        foreach ($entry in @(if ($s.Env) { $s.Env.GetEnumerator() })) {
            if ($container.env | Where-Object { $_.name -eq $entry.Key -and $_.value -eq $entry.Value }) { $still += "$($entry.Key)=$($entry.Value)" }
        }
        if (-not $still) { return }
        if ((Get-Date) -gt $deadline) { throw "Argo CD hasn't removed the fault after 3 minutes ($($still -join ', ')): check docs/chaos.md, Troubleshooting." }
        Start-Sleep -Seconds 5
    }
}

function Stop-Scenario([string]$Name) {
    $s = $Scenarios[$Name]
    if ($s.Job) {
        Invoke-Kubectl -n $Namespace delete -f (Join-Path $Repo $s.Job) --ignore-not-found | Out-Null
        Write-Host 'Job deleted: its connections are closed.'
    }
    if ($s.App) {
        # Argo CD's self-heal puts back fields that differ from Git (an image tag, DATABASE_HOST),
        # but it does NOT remove a field that was only ADDED by hand: its three-way diff treats
        # it as someone else's. The CHAOS_* variables are never in Git, so remove them ourselves.
        $added = @($s.Env.Keys | Where-Object { $_ -like 'CHAOS_*' } | ForEach-Object { "$_-" })
        if ($added.Count) {
            Invoke-Kubectl -n $Namespace set env "deployment/$($s.Deployment)" @added | Out-Null
            Write-Host "Removed $($added -join ', ' -replace '-$','') from deployment/$($s.Deployment)"
        }
        Resume-Argo
        Write-Host "Waiting until deployment/$($s.Deployment) matches Git again..."
        Wait-FaultRemoved $s
        Invoke-Kubectl -n $Namespace rollout status "deployment/$($s.Deployment)" --timeout=300s
    }

    $state = if (Test-Path $StateFile) { Get-Content $StateFile | ConvertFrom-Json } else { $null }
    if ($state -and $state.scenario -eq $Name) {
        $state.stopped_at = (Get-Utc).ToString('o')
        $state | ConvertTo-Json | Set-Content $StateFile
    }
    Write-Host "Stopped at $((Get-Utc).ToString('HH:mm:ss')) UTC. Once the alerts have resolved (5-10 min): ./scripts/chaos/chaos.ps1 -Action Report$ContextArg"
}

function Format-Duration($from, $to) {
    if (-not $to) { return '-' }
    $span = ([datetime]$to).ToUniversalTime() - ([datetime]$from).ToUniversalTime()
    '{0}m {1:00}s' -f [int][math]::Floor($span.TotalMinutes), $span.Seconds
}

function Show-Report {
    if (-not (Test-Path $StateFile)) { throw 'No drill recorded yet: run -Action Start first.' }
    $state = Get-Content $StateFile | ConvertFrom-Json
    $t0 = ([datetime]$state.t0).ToUniversalTime()
    $services = $Scenarios[$state.scenario].Services

    # incident-manager has no public address: a temporary port-forward, closed at the end.
    $port = 18004
    $forward = Start-Job { kubectl --context $using:Context -n $using:Namespace port-forward svc/incident-manager "$($using:port):8004" }
    try {
        $api = "http://localhost:$port/incidents"
        $deadline = (Get-Date).AddSeconds(20)
        while ($true) {
            try { $page = Invoke-RestMethod "$($api)?limit=100"; break }
            catch { if ((Get-Date) -gt $deadline) { throw "incident-manager not reachable: $_" }; Start-Sleep 1 }
        }

        # Every incident touched since T0. An alert can also join an incident that was already
        # open (same service), so look at the alerts, not only at new incidents.
        $touched = @($page.items | Where-Object {
            ([datetime]$_.updated_at).ToUniversalTime() -ge $t0 -and $services -contains $_.service
        })
        $rows = foreach ($summary in $touched) {
            $incident = Invoke-RestMethod "$api/$($summary.id)"
            $created = ([datetime]$incident.created_at).ToUniversalTime()
            if ($created -ge $t0 -and ([datetime]$incident.started_at).ToUniversalTime() -gt $t0) {
                # Opened by the drill, and the alert fired after the problem began: record the
                # real start (T0), so MTTD and MTTR are real. Older incidents are left alone.
                $body = @{ started_at = $t0.ToString('o'); actor = 'chaos-runner' } | ConvertTo-Json
                $incident = Invoke-RestMethod -Method Patch "$api/$($incident.id)" -ContentType 'application/json' -Body $body
            }
            foreach ($alert in @($incident.alerts | Where-Object { ([datetime]$_.starts_at).ToUniversalTime() -ge $t0 })) {
                # When incident-manager received it: its first "alert_firing" event.
                $received = $incident.events | Where-Object {
                    $_.kind -eq 'alert_firing' -and $_.message -like "$($alert.alertname) *" -and ([datetime]$_.at).ToUniversalTime() -ge $t0
                } | Select-Object -First 1
                [pscustomobject]@{
                    Alert      = $alert.alertname
                    Service    = $incident.service
                    'Fired'    = Format-Duration $t0 $alert.starts_at
                    'Recorded' = Format-Duration $t0 $received.at
                    'Cleared'  = Format-Duration $t0 $alert.ends_at
                    Incident   = "$($incident.severity) $($incident.status)$(if ($created -lt $t0) { ' (older incident)' })"
                    Id         = $incident.id
                }
            }
        }
        Write-Host "Drill '$($state.scenario)', T0 = $($t0.ToString('HH:mm:ss')) UTC: $(@($rows).Count) alert(s). Times are after T0."
        $rows
    }
    finally {
        Stop-Job $forward; Remove-Job $forward
    }
}

Assert-LocalCluster
switch ($Action) {
    'Start' { if (-not $Scenario) { throw '-Scenario is required' }; Start-Scenario $Scenario }
    'Stop' { if (-not $Scenario) { throw '-Scenario is required' }; Stop-Scenario $Scenario }
    'Report' { Show-Report | Format-Table -AutoSize -Wrap }
}
