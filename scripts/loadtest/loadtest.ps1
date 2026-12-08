<#
.SYNOPSIS
    Runs a Locust load test inside the LOCAL kind cluster and prints a capacity table (Milestone 4.7).

.DESCRIPTION
    1. Puts loadtest/locustfile.py into the ConfigMap "locustfile".
    2. Starts the Job deploy/loadtest/locust-job.yaml with the settings below and waits for it.
    3. Prints Locust's own results (requests, failures, response-time percentiles).
    4. Asks Prometheus what the SERVICES saw during the test: requests/s, p95 and p99 latency,
       5xx share, CPU used, CPU throttling and PostgreSQL connections. With -Mode step,
       one row per stage: the stage where p95 crosses 0.5 s (the latency SLO threshold) is
       the service's capacity.
    5. Lists the IncidentLens alerts that fired during the test, and deletes the Job.

    Only ever talks to the context kind-incidentlens: every kubectl call passes it explicitly.
    The test uses real error budget and may fire alerts (and open incidents): that's expected.
    Guide: docs/load-testing.md.

.EXAMPLE
    ./scripts/loadtest/loadtest.ps1                                   # step profile: 10, 25, 50, 100 users, 3 min each
    ./scripts/loadtest/loadtest.ps1 -Mode constant -Users 30 -Duration 5m
    ./scripts/loadtest/loadtest.ps1 -StepUsers 10,20,40 -StepSeconds 120
#>
[CmdletBinding()]
param(
    [ValidateSet('step', 'constant')]
    [string]$Mode = 'step',

    # constant profile only
    [ValidateRange(1, 100)]
    [int]$Users = 20,
    [ValidateRange(1, 20)]
    [int]$SpawnRate = 5,
    [ValidatePattern('^\d+[sm]$')]
    [string]$Duration = '5m',

    # step profile only
    [ValidateRange(1, 100)]
    [int[]]$StepUsers = @(10, 25, 50, 100),
    [ValidateRange(60, 600)]
    [int]$StepSeconds = 180
)

$ErrorActionPreference = 'Stop'
$Context = 'kind-incidentlens'
$Namespace = 'incidentlens'
$JobName = 'loadtest-locust'
$Repo = (Resolve-Path "$PSScriptRoot/../..").Path
$PromApi = '/api/v1/namespaces/monitoring/services/monitoring-kube-prometheus-prometheus:9090/proxy/api/v1'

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

function ConvertTo-Seconds([string]$Text) {
    $n = [int]$Text.Substring(0, $Text.Length - 1)
    if ($Text.EndsWith('m')) { $n * 60 } else { $n }
}

function Set-JobEnv([string]$Yaml, [string]$Name, [string]$Value) {
    # Replaces the default value of one env var in the Job manifest.
    $pattern = "(- name: $Name\s+value: )`"[^`"]*`""
    if ($Yaml -notmatch $pattern) { throw "env $Name not found in the Job manifest" }
    [regex]::Replace($Yaml, $pattern, "`${1}`"$Value`"")
}

function Invoke-PromQuery([string]$Query, [datetime]$At) {
    # Instant query at a past moment. Returns @{ service = value }; "_" when there is no service label.
    $unix = [Math]::Floor(([DateTimeOffset]$At).ToUnixTimeSeconds())
    $path = "$PromApi/query?query=$([uri]::EscapeDataString($Query))&time=$unix"
    $answer = Invoke-Kubectl get --raw $path | ConvertFrom-Json
    $values = @{}
    foreach ($r in $answer.data.result) {
        $key = if ($r.metric.service) { $r.metric.service } else { '_' }
        $values[$key] = [double]$r.value[1]
    }
    $values
}

function Get-Measurements([datetime]$At, [int]$WindowSeconds, [string]$Label) {
    # What the services saw in the $WindowSeconds before $At.
    $w = "${WindowSeconds}s"
    $sel = 'namespace="incidentlens"'
    $perPod = 'on (namespace, pod) group_left (service) incidentlens:pod_service:info'
    $q = @{
        rps       = "sum by (service) (rate(http_requests_total{$sel}[$w]))"
        p95       = "histogram_quantile(0.95, sum by (service, le) (rate(http_request_duration_seconds_bucket{$sel}[$w])))"
        p99       = "histogram_quantile(0.99, sum by (service, le) (rate(http_request_duration_seconds_bucket{$sel}[$w])))"
        errors    = "sum by (service) (rate(http_requests_total{$sel, status=~`"5..`"}[$w]))"
        cpu       = "sum by (service) (sum by (namespace, pod) (rate(container_cpu_usage_seconds_total{$sel, container!=`"`"}[$w])) * $perPod)"
        throttled = "sum by (service) (sum by (namespace, pod) (rate(container_cpu_cfs_throttled_periods_total{$sel, container!=`"`"}[$w])) * $perPod) / sum by (service) (sum by (namespace, pod) (rate(container_cpu_cfs_periods_total{$sel, container!=`"`"}[$w])) * $perPod)"
        dbconn    = 'sum(pg_stat_database_numbackends)'
    }
    $r = @{}
    foreach ($k in $q.Keys) { $r[$k] = Invoke-PromQuery $q[$k] $At }

    foreach ($svc in 'orders', 'payments', 'inventory') {
        $rps = $r.rps[$svc]
        [pscustomobject]@{
            Stage        = $Label
            Service      = $svc
            'Req/s'      = if ($null -ne $rps) { '{0:N1}' -f $rps } else { '-' }
            'p95 ms'     = Format-Ms $r.p95[$svc]
            'p99 ms'     = Format-Ms $r.p99[$svc]
            '5xx %'      = if ($rps) { '{0:N2}' -f (100 * [double]$r.errors[$svc] / $rps) } else { '-' }
            'CPU m'      = if ($null -ne $r.cpu[$svc]) { '{0:N0}' -f (1000 * $r.cpu[$svc]) } else { '-' }
            'Throttled %' = if ($null -ne $r.throttled[$svc]) { '{0:N0}' -f (100 * $r.throttled[$svc]) } else { '-' }
            'DB conns'   = if ($svc -eq 'orders' -and $null -ne $r.dbconn['_']) { $r.dbconn['_'] } else { '' }
        }
    }
}

function ConvertTo-Utc($Value) {
    # Prometheus sends times like 2026-12-08T18:04:50.330248934Z: .NET reads at most 7 decimals.
    if ($Value -is [datetime]) { return $Value.ToUniversalTime() }
    [DateTimeOffset]::Parse(($Value -replace '(\.\d{7})\d+', '$1')).UtcDateTime
}

function Format-Ms($Seconds) {
    if ($null -eq $Seconds -or [double]::IsNaN($Seconds)) { return '-' }
    $ms = '{0:N0}' -f (1000 * $Seconds)
    if ($Seconds -gt 0.5) { "$ms !" } else { $ms }   # "!" = above the 0.5 s latency SLO threshold
}

# ---------------------------------------------------------------- start
Assert-LocalCluster

$existing = & kubectl --context $Context -n $Namespace get job $JobName -o jsonpath='{.status.active}' 2>$null
if ($existing -eq '1') { throw "A load test is already running (job/$JobName). Wait for it, or delete it: kubectl --context $Context -n $Namespace delete job $JobName" }
& kubectl --context $Context -n $Namespace delete job $JobName --ignore-not-found --wait=true | Out-Null

$locustfile = Join-Path $Repo 'loadtest/locustfile.py'
Invoke-Kubectl -n $Namespace create configmap locustfile "--from-file=locustfile.py=$locustfile" --dry-run=client -o yaml |
    & kubectl --context $Context -n $Namespace apply -f - | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Could not create the ConfigMap locustfile' }

$yaml = Get-Content -Raw (Join-Path $Repo 'deploy/loadtest/locust-job.yaml')
if ($Mode -eq 'step') {
    $stages = @($StepUsers)
    $totalSeconds = $stages.Count * $StepSeconds
    $yaml = Set-JobEnv $yaml 'LOAD_PROFILE' 'step'
    $yaml = Set-JobEnv $yaml 'STEP_USERS' ($stages -join ',')
    $yaml = Set-JobEnv $yaml 'STEP_SECONDS' "$StepSeconds"
    # The step shape stops the test itself; --run-time is only a safety net.
    $yaml = Set-JobEnv $yaml 'RUN_TIME' "$($totalSeconds + 60)s"
    $plan = "step: $($stages -join ' -> ') users, $StepSeconds s each ($([Math]::Round($totalSeconds / 60, 1)) min)"
} else {
    $totalSeconds = ConvertTo-Seconds $Duration
    if ($totalSeconds -lt 60) { throw '-Duration must be at least 1m: Prometheus needs a few scrapes to measure anything' }
    $yaml = Set-JobEnv $yaml 'USERS' "$Users"
    $yaml = Set-JobEnv $yaml 'SPAWN_RATE' "$SpawnRate"
    $yaml = Set-JobEnv $yaml 'RUN_TIME' $Duration
    $plan = "constant: $Users users for $Duration"
}

$t0 = (Get-Date).ToUniversalTime()
$yaml | & kubectl --context $Context -n $Namespace apply -f - | Out-Null
if ($LASTEXITCODE -ne 0) { throw "Could not create job/$JobName" }
Write-Host "Load test started at $($t0.ToString('HH:mm:ss')) UTC: $plan"
Write-Host "Watch it live: Grafana -> IncidentLens service overview (requests, latency, CPU)."

# ---------------------------------------------------------------- wait
$deadline = $t0.AddSeconds($totalSeconds + 240)
$status = ''
while ((Get-Date).ToUniversalTime() -lt $deadline) {
    Start-Sleep -Seconds 15
    $job = Invoke-Kubectl -n $Namespace get job $JobName -o json | ConvertFrom-Json
    if ($job.status.succeeded -ge 1) { $status = 'Complete'; break }
    if ($job.status.failed -ge 1) { $status = 'Failed'; break }
    $elapsed = [int]((Get-Date).ToUniversalTime() - $t0).TotalSeconds
    if ($elapsed % 60 -lt 15) { Write-Host ("  {0} min {1:D2} s of ~{2} min" -f [Math]::Floor($elapsed / 60), ($elapsed % 60), [Math]::Ceiling($totalSeconds / 60)) }
}
$t1 = (Get-Date).ToUniversalTime()
if (-not $status) { Write-Warning "job/$JobName did not finish in time; showing what it has so far." }
elseif ($status -eq 'Failed') { Write-Warning "job/$JobName failed: see the Locust output below." }

Write-Host "`n===== Locust (what the users saw) ====="
& kubectl --context $Context -n $Namespace logs "job/$JobName" --tail=80 | Out-String -Width 220 | Write-Host

# ---------------------------------------------------------------- measure
Write-Host "`n===== Prometheus (what the services saw) ====="
Write-Host 'p95/p99 marked "!" are above 0.5 s, the latency SLO threshold.'
$rows = @()
if ($Mode -eq 'step') {
    for ($i = 0; $i -lt $stages.Count; $i++) {
        # The last 2/3 of each stage: the ramp-up at its start is left out.
        $end = $t0.AddSeconds(($i + 1) * $StepSeconds)
        $window = [int]($StepSeconds * 2 / 3)
        $rows += Get-Measurements $end $window "$($stages[$i]) users"
    }
} else {
    $window = [Math]::Max(60, [Math]::Min($totalSeconds - 30, 600))
    $rows += Get-Measurements $t1 $window "$Users users"
}
$rows | Format-Table -AutoSize | Out-String -Width 200 | Write-Host

# ---------------------------------------------------------------- alerts
$alerts = (Invoke-Kubectl get --raw "$PromApi/alerts" | ConvertFrom-Json).data.alerts |
    Where-Object { $_.labels.alertname -like 'IncidentLens*' -and (ConvertTo-Utc $_.activeAt) -ge $t0.AddMinutes(-1) }
if ($alerts) {
    Write-Host 'IncidentLens alerts that started during the test:'
    $alerts | ForEach-Object {
        [pscustomobject]@{
            Alert   = $_.labels.alertname
            Service = $_.labels.service
            State   = $_.state
            Since   = (ConvertTo-Utc $_.activeAt).ToString('HH:mm:ss') + ' UTC'
        }
    } | Format-Table -AutoSize | Out-String | Write-Host
} else {
    Write-Host 'No IncidentLens alert started during the test.'
}

& kubectl --context $Context -n $Namespace delete job $JobName --ignore-not-found | Out-Null
& kubectl --context $Context -n $Namespace delete configmap locustfile --ignore-not-found | Out-Null
Write-Host "Cleaned up job/$JobName and configmap/locustfile. Started $($t0.ToString('HH:mm:ss')), ended $($t1.ToString('HH:mm:ss')) UTC."
