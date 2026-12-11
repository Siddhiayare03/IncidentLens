<#
.SYNOPSIS
    Read-only health check of the whole IncidentLens demo environment. Run it before a demo.

.DESCRIPTION
    Checks, in order: the kube context, the 11 Argo CD apps, the deployed image tags, the pods,
    Prometheus (targets, rules, firing alerts), Alertmanager, Grafana, Loki, Tempo, the
    incident-manager, the investigator (LLM_PROVIDER must be fake), the remediator (must be in
    dry-run; the C4b-2 execute window is closed), drift (the hand-applied admission policy and
    Argo CD's Helm values still match Git) and the required Secrets.
    Every line ends as PASS, WARN or FAIL.

    READ-ONLY: it only uses `kubectl get` (including `get --raw` GET requests through the API
    server's service proxy, so no port-forward is needed), `kubectl apply --dry-run=server`
    (the API server checks the file and answers with the result; nothing is saved),
    `helm get values` and `git ls-remote` / `git show`.
    It never changes the cluster or your checkout, prints no Secret values (Secrets are checked
    by name only), and only ever talks to one local kind cluster: kind-incidentlens, or the
    kind-* context given with -Context.

    Exit code: 0 when nothing FAILed (WARNs allowed), 1 otherwise.
    Guide: docs/demo.md.

.PARAMETER SkipRemote
    Don't ask GitHub for the newest commit on main (offline). Argo CD revisions are then
    compared with your local HEAD instead.

.PARAMETER Context
    The kube context to check. Default kind-incidentlens. Only local kind clusters (kind-*) are
    accepted, for example kind-incidentlens-rebuild during a rebuild test (docs/rebuild.md).

.EXAMPLE
    ./scripts/demo/preflight.ps1
    ./scripts/demo/preflight.ps1 -SkipRemote
    ./scripts/demo/preflight.ps1 -Context kind-incidentlens-rebuild
#>
[CmdletBinding()]
param(
    [switch]$SkipRemote,
    [ValidatePattern('^kind-[a-z0-9-]+$')]
    [string]$Context = 'kind-incidentlens'
)

$ErrorActionPreference = 'Stop'
$Repo = (Resolve-Path "$PSScriptRoot/../..").Path

$Apps = @('incidentlens-root', 'orders', 'payments', 'inventory', 'incident-manager',
          'investigator', 'remediator', 'postgres', 'traffic', 'incidentlens-monitoring',
          'network-policies')
$Services = @('orders', 'payments', 'inventory', 'incident-manager', 'investigator', 'remediator')
# Services that always receive traffic (from the traffic generator), so they always have logs and traces.
$BusyServices = @('orders', 'payments', 'inventory')
# Optional: everything works without them, minus one feature each (name -> what is missing).
$OptionalSecrets = @{
    'incidentlens' = [ordered]@{
        'investigator-discord'       = "no automatic Discord messages (docs/investigator.md, 'Discord messages')"
        'remediator-token'           = "no remediation proposals or dry runs (docs/remediation.md, 'Setup')"
        'remediation-approval-token' = "nobody can approve a remediation (docs/remediation.md, 'Setup')"
        'remediator-argocd-token'    = "sync_app can't run in execute mode (docs/remediation.md, 'Setup')"
    }
}
# Optional Secrets that are absent ON PURPOSE right now (name -> why). Missing = PASS, present = WARN.
# The Argo CD token was revoked and its Secret deleted after the C4b-2 tests (C5, decision D4);
# a new one is created only for a future approved live test.
$AbsentOnPurpose = @{
    'remediator-argocd-token' = "revoked after the C4b-2 tests; recreate only for an approved live test (docs/remediation.md, 'The Argo CD token')"
}
$RequiredSecrets = [ordered]@{
    'incidentlens' = @('postgres-credentials', 'orders-db-credentials', 'incident-manager-webhook', 'investigator-rca-token')
    'monitoring'   = @('alertmanager-discord', 'incident-manager-webhook', 'grafana-admin')
}

$Results = [System.Collections.Generic.List[object]]::new()

function Add-Result([string]$Area, [ValidateSet('PASS', 'WARN', 'FAIL')][string]$Status, [string]$Detail) {
    $Results.Add([pscustomobject]@{ Status = $Status; Area = $Area; Detail = $Detail })
    $colour = @{ PASS = 'Green'; WARN = 'Yellow'; FAIL = 'Red' }[$Status]
    Write-Host ('{0,-5} ' -f $Status) -ForegroundColor $colour -NoNewline
    Write-Host ('{0,-17} {1}' -f $Area, $Detail)
}

function Invoke-Check([string]$Area, [scriptblock]$Body) {
    # A check that throws (cluster unreachable, API error) is a FAIL, and the next check still runs.
    try { & $Body } catch { Add-Result $Area 'FAIL' $_.Exception.Message }
}

function Get-Kube {
    # kubectl get ..., always against the local cluster, parsed from JSON.
    $out = & kubectl --context $Context get @args -o json 2>&1
    if ($LASTEXITCODE -ne 0) { throw "kubectl get $($args -join ' '): $out" }
    ($out -join "`n") | ConvertFrom-Json -Depth 100
}

function Get-ServiceApi([string]$Namespace, [string]$Service, [int]$Port, [string]$Path) {
    # A GET request to a Service, through the API server's proxy (kubectl get --raw is GET-only).
    $url = "/api/v1/namespaces/$Namespace/services/${Service}:$Port/proxy$Path"
    $out = & kubectl --context $Context get --raw $url 2>&1
    if ($LASTEXITCODE -ne 0) { throw "GET $Service$Path failed: $out" }
    $text = $out -join "`n"
    try { $text | ConvertFrom-Json -Depth 100 } catch { $text }
}

function Get-PromQuery([string]$Query) {
    $q = [uri]::EscapeDataString($Query)
    (Get-ServiceApi 'monitoring' 'monitoring-kube-prometheus-prometheus' 9090 "/api/v1/query?query=$q").data.result
}

function Get-ValuesTag([string]$Revision, [string]$Service) {
    # The image tag Git says should run: deploy/helm/values/<service>.yaml at that commit.
    $yaml = & git -C $Repo show "${Revision}:deploy/helm/values/$Service.yaml" 2>$null
    if ($LASTEXITCODE -ne 0) { return $null }
    $m = [regex]::Match(($yaml -join "`n"), '(?m)^image:\s*\n(?:\s+.*\n)*?\s+tag:\s*"?([^"\s]+)"?')
    if ($m.Success) { $m.Groups[1].Value } else { $null }
}

Write-Host "IncidentLens preflight ($(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')) - read-only, context $Context`n"

# 1. Kube context: it exists and the cluster answers.
Invoke-Check 'Context' {
    $nodes = Get-Kube nodes
    $notReady = @($nodes.items | Where-Object { ($_.status.conditions | Where-Object type -eq 'Ready').status -ne 'True' })
    if ($notReady.Count) { Add-Result 'Context' 'FAIL' "node(s) not Ready: $($notReady.metadata.name -join ', ')" }
    else { Add-Result 'Context' 'PASS' "$Context reachable, $($nodes.items.Count) node(s) Ready" }
    $current = & kubectl config current-context 2>$null
    if ($current -ne $Context) {
        Add-Result 'Context' 'WARN' "your current context is '$current'; this script still only uses $Context, but type --context $Context in manual commands"
    }
}

# 2. Git: which commit should be deployed?
$Target = $null
Invoke-Check 'Git' {
    $localHead = (& git -C $Repo rev-parse HEAD).Trim()
    if ($SkipRemote) {
        $script:Target = $localHead
        Add-Result 'Git' 'WARN' "-SkipRemote: comparing with your local HEAD $($localHead.Substring(0,7)), not GitHub"
        return
    }
    $remote = & git -C $Repo ls-remote origin refs/heads/main 2>&1
    if ($LASTEXITCODE -ne 0 -or -not $remote) { throw "git ls-remote failed (offline? try -SkipRemote): $remote" }
    $script:Target = ((-split ($remote | Select-Object -First 1))[0]).Trim()
    if ($localHead -eq $Target) { Add-Result 'Git' 'PASS' "origin/main is $($Target.Substring(0,7)); your checkout is at it" }
    else { Add-Result 'Git' 'WARN' "origin/main is $($Target.Substring(0,7)) but your checkout is at $($localHead.Substring(0,7)): run git pull (image tags are read from your checkout)" }
}

# 3. Argo CD: all 11 apps Synced, Healthy and at the target commit.
Invoke-Check 'Argo CD' {
    $live = @{}
    foreach ($a in (Get-Kube applications -n argocd).items) { $live[$a.metadata.name] = $a }
    foreach ($name in $Apps) {
        $a = $live[$name]
        if (-not $a) { Add-Result 'Argo CD' 'FAIL' "$name : application missing"; continue }
        $sync = $a.status.sync.status; $health = $a.status.health.status
        $rev = "$($a.status.sync.revision)"
        $conditions = @($a.status.conditions | ForEach-Object { "$($_.type): $($_.message)" })
        $short = if ($rev.Length -ge 7) { $rev.Substring(0, 7) } else { $rev }
        if ($health -in @('Degraded', 'Missing')) {
            Add-Result 'Argo CD' 'FAIL' "$name : $sync / $health $($conditions -join '; ')"
        } elseif ($sync -ne 'Synced' -or $health -ne 'Healthy') {
            $why = if ($conditions) { $conditions[0] } else { "see: kubectl --context $Context -n argocd describe application $name" }
            if ($why.Length -gt 160) { $why = $why.Substring(0, 160) + '...' }
            Add-Result 'Argo CD' 'WARN' "$name : $sync / $health - $why"
        } elseif ($Target -and $rev -ne $Target) {
            Add-Result 'Argo CD' 'WARN' "$name : Synced / Healthy but at $short, not $($Target.Substring(0,7)) yet (run scripts/gitops/wait-for-deploy.ps1)"
        } else {
            Add-Result 'Argo CD' 'PASS' "$name : Synced / Healthy @ $short"
        }
    }
}

# 4. Images: each Deployment runs the tag from Git, and the rollout has finished.
Invoke-Check 'Images' {
    foreach ($svc in $Services) {
        $d = Get-Kube deployment $svc -n incidentlens
        $image = $d.spec.template.spec.containers[0].image
        $tag = ($image -split ':')[-1]
        $want = Get-ValuesTag 'HEAD' $svc
        $s = $d.status
        $rolledOut = ($s.observedGeneration -ge $d.metadata.generation) -and
                     ($s.updatedReplicas -eq $d.spec.replicas) -and ($s.readyReplicas -eq $d.spec.replicas) -and
                     (-not $s.unavailableReplicas)
        if (-not $want) { Add-Result 'Images' 'WARN' "$svc : runs $tag; could not read the tag from deploy/helm/values/$svc.yaml" }
        elseif ($tag -ne $want) { Add-Result 'Images' 'WARN' "$svc : runs $tag, Git says $want (deploy still in progress?)" }
        elseif (-not $rolledOut) { Add-Result 'Images' 'WARN' "$svc : $tag, rollout not finished ($($s.readyReplicas)/$($d.spec.replicas) ready)" }
        else { Add-Result 'Images' 'PASS' "$svc : $tag ($($s.readyReplicas)/$($d.spec.replicas) ready)" }
    }
}

# 5. Pods: every pod in the three namespaces is Ready (or a finished Job).
Invoke-Check 'Pods' {
    foreach ($ns in @('incidentlens', 'monitoring', 'argocd')) {
        $pods = @((Get-Kube pods -n $ns).items)
        $bad = @($pods | Where-Object {
            $_.status.phase -ne 'Succeeded' -and
            ($_.status.phase -ne 'Running' -or @($_.status.containerStatuses | Where-Object { -not $_.ready }).Count)
        })
        if ($bad.Count) {
            $list = ($bad | ForEach-Object { "$($_.metadata.name) ($($_.status.phase))" }) -join ', '
            Add-Result 'Pods' 'FAIL' "$ns : not ready: $list"
        } else { Add-Result 'Pods' 'PASS' "$ns : $($pods.Count) pods ready" }
    }
}

# 6. Prometheus: scrape targets up, rules healthy, nothing firing except Watchdog.
Invoke-Check 'Prometheus' {
    $targets = (Get-ServiceApi 'monitoring' 'monitoring-kube-prometheus-prometheus' 9090 '/api/v1/targets?state=active').data.activeTargets
    $down = @($targets | Where-Object health -ne 'up')
    if ($down.Count) {
        $list = ($down | ForEach-Object { "$($_.labels.job)/$($_.labels.instance)" } | Select-Object -Unique) -join ', '
        Add-Result 'Prometheus' 'WARN' "$($down.Count) of $($targets.Count) targets down: $list"
    } else { Add-Result 'Prometheus' 'PASS' "$($targets.Count) scrape targets up" }

    $groups = (Get-ServiceApi 'monitoring' 'monitoring-kube-prometheus-prometheus' 9090 '/api/v1/rules').data.groups
    $rules = @($groups | ForEach-Object { $_.rules })
    $unhealthy = @($rules | Where-Object health -ne 'ok')
    if ($unhealthy.Count) { Add-Result 'Prometheus' 'WARN' "$($unhealthy.Count) of $($rules.Count) rules failing: $(($unhealthy.name | Select-Object -Unique) -join ', ')" }
    else { Add-Result 'Prometheus' 'PASS' "$($rules.Count) rules evaluated, 0 failing" }

    $alerts = (Get-ServiceApi 'monitoring' 'monitoring-kube-prometheus-prometheus' 9090 '/api/v1/alerts').data.alerts
    # severity "none" = the stack's helper alerts: Watchdog (always on, proves alerting works) and
    # InfoInhibitor (on while any info-level alert is, to mute it). Neither is a problem.
    $firing = @($alerts | Where-Object { $_.state -eq 'firing' -and $_.labels.severity -ne 'none' })
    $pending = @($alerts | Where-Object { $_.state -eq 'pending' })
    if ($firing.Count) {
        $list = ($firing | ForEach-Object { "$($_.labels.alertname)$(if ($_.labels.service) { "[$($_.labels.service)]" })" } | Select-Object -Unique) -join ', '
        Add-Result 'Prometheus' 'WARN' "alerts firing: $list (start the demo once they have resolved)"
    } elseif ($pending.Count) {
        Add-Result 'Prometheus' 'WARN' "no alerts firing, but pending: $(($pending.labels.alertname | Select-Object -Unique) -join ', ')"
    } else { Add-Result 'Prometheus' 'PASS' 'no alerts firing (apart from the Watchdog heartbeat)' }
}

# 7. Alertmanager: up, and no notification (Discord, incident webhook) failed in the last hour.
Invoke-Check 'Alertmanager' {
    $status = Get-ServiceApi 'monitoring' 'monitoring-kube-prometheus-alertmanager' 9093 '/api/v2/status'
    $failed = Get-PromQuery 'sum by (integration) (increase(alertmanager_notifications_failed_total[1h]))'
    $bad = @($failed | Where-Object { [double]$_.value[1] -gt 0 })
    if ($bad.Count) {
        $list = ($bad | ForEach-Object { "$($_.metric.integration)=$([math]::Round([double]$_.value[1]))" }) -join ', '
        Add-Result 'Alertmanager' 'WARN' "notifications failed in the last hour: $list (see docs/notifications.md)"
    } else { Add-Result 'Alertmanager' 'PASS' "up since $($status.uptime); 0 failed notifications in the last hour" }
}

# 8. Grafana.
Invoke-Check 'Grafana' {
    $h = Get-ServiceApi 'monitoring' 'monitoring-grafana' 80 '/api/health'
    if ($h.database -eq 'ok') { Add-Result 'Grafana' 'PASS' "version $($h.version), database ok" }
    else { Add-Result 'Grafana' 'FAIL' "database: $($h.database)" }
}

# 9. Loki: recent log lines for the services that receive traffic.
Invoke-Check 'Loki' {
    $q = [uri]::EscapeDataString('sum by (app) (count_over_time({namespace="incidentlens"}[10m]))')
    $r = (Get-ServiceApi 'monitoring' 'loki' 3100 "/loki/api/v1/query?query=$q").data.result
    $counts = @{}
    foreach ($x in $r) {
        # Lines from pods without an app label (e.g. a Job) are counted under their own name.
        $app = if ($x.metric.app) { $x.metric.app } else { '(no app label)' }
        $counts[$app] = [int]$x.value[1]
    }
    $missing = @($BusyServices | Where-Object { -not $counts[$_] })
    $summary = ($counts.Keys | Sort-Object | ForEach-Object { "$_=$($counts[$_])" }) -join ', '
    if ($missing.Count) { Add-Result 'Loki' 'WARN' "no logs in 10 min from: $($missing -join ', ') (is the traffic app running?). Seen: $summary" }
    else { Add-Result 'Loki' 'PASS' "log lines in the last 10 min: $summary" }
}

# 10. Tempo: recent traces from the services that receive traffic.
Invoke-Check 'Tempo' {
    $end = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds(); $start = $end - 900
    $r = Get-ServiceApi 'monitoring' 'tempo' 3200 "/api/search?limit=200&start=$start&end=$end"
    $seen = @($r.traces | ForEach-Object rootServiceName | Select-Object -Unique | Sort-Object)
    $missing = @($BusyServices | Where-Object { $_ -notin $seen })
    if ($missing.Count) { Add-Result 'Tempo' 'WARN' "no traces in 15 min from: $($missing -join ', '). Seen: $($seen -join ', ')" }
    else { Add-Result 'Tempo' 'PASS' "traces in the last 15 min from: $($seen -join ', ')" }
}

# 11. incident-manager: healthy, and no incident left open from an earlier drill.
Invoke-Check 'incident-manager' {
    $h = Get-ServiceApi 'incidentlens' 'incident-manager' 8004 '/health'
    if ($h.status -ne 'ok') { Add-Result 'incident-manager' 'FAIL' "health: $($h.status)"; return }
    $s = Get-ServiceApi 'incidentlens' 'incident-manager' 8004 '/incidents/stats?days=30'
    $open = 0
    foreach ($state in @('open', 'acknowledged')) { if ($s.by_status.$state) { $open += $s.by_status.$state } }
    $mttr = $s.mttr
    $median = if ($null -ne $mttr.median_seconds) { "median $([math]::Round($mttr.median_seconds / 60, 1)) min, " } else { '' }
    $excluded = if ($null -ne $s.excluded) { ", $(@($s.excluded).Count) excluded from stats" } else { '' }
    $detail = "v$($h.version); 30 days: $($s.total) incidents$excluded; MTTR ${median}mean $([math]::Round($mttr.mean_seconds / 60, 1)) min"
    if ($open) { Add-Result 'incident-manager' 'WARN' "$detail; $open still open/acknowledged (resolve them before the demo)" }
    else { Add-Result 'incident-manager' 'PASS' "$detail; none open" }
}

# 12. investigator: healthy and using the free fake AI (no paid API calls).
Invoke-Check 'investigator' {
    $h = Get-ServiceApi 'incidentlens' 'investigator' 8005 '/health'
    $d = Get-Kube deployment investigator -n incidentlens
    $vars = @{}
    foreach ($e in $d.spec.template.spec.containers[0].env) { $vars[$e.name] = $e.value }
    $provider = if ($vars.ContainsKey('LLM_PROVIDER')) { $vars['LLM_PROVIDER'] } else { 'none' }
    if ($h.status -ne 'ok') { Add-Result 'investigator' 'FAIL' "health: $($h.status)" }
    elseif ($provider -eq 'anthropic' -or $vars.ContainsKey('ANTHROPIC_API_KEY')) {
        Add-Result 'investigator' 'FAIL' "LLM_PROVIDER=$provider - paid AI is configured; the demo must use fake"
    } elseif ($provider -ne 'fake') { Add-Result 'investigator' 'WARN' "v$($h.version), LLM_PROVIDER=$provider (the demo expects fake)" }
    else { Add-Result 'investigator' 'PASS' "v$($h.version), LLM_PROVIDER=fake (no paid API calls)" }
    # 5.4: new incidents are investigated automatically; paid AI must stay off for those runs.
    if ($vars['AUTO_INVESTIGATION_ALLOW_PAID_AI'] -eq 'true') {
        Add-Result 'investigator' 'FAIL' 'AUTO_INVESTIGATION_ALLOW_PAID_AI=true - automatic runs could spend money'
    } elseif ($vars['AUTO_INVESTIGATION_ENABLED'] -eq 'true') {
        Add-Result 'investigator' 'PASS' 'automatic investigation on (new incidents get an RCA within ~1 min)'
    } else { Add-Result 'investigator' 'WARN' 'automatic investigation off: investigate by hand (docs/demo.md, step 5)' }
}

# 13. remediator (C4): healthy, and in dry-run until execution is approved (C4b).
Invoke-Check 'remediator' {
    $found = & kubectl --context $Context -n incidentlens get deployment remediator --ignore-not-found -o name 2>&1
    if ($LASTEXITCODE -ne 0) { throw "kubectl get deployment remediator failed: $found" }
    if (-not $found) { Add-Result 'remediator' 'WARN' 'not deployed yet (docs/remediation.md, "Setup")'; return }
    # C4b: the Role may patch the three Deployments; the admission policy is what limits that
    # to the restart annotation. Without it the permission would be unguarded.
    $policy = & kubectl --context $Context get validatingadmissionpolicybinding incidentlens-remediator-restart-only --ignore-not-found -o name 2>&1
    if (-not $policy) { Add-Result 'remediator' 'FAIL' 'admission policy incidentlens-remediator-restart-only is missing: kubectl apply -f deploy/policies/remediator-restart-only.yaml' }
    else { Add-Result 'remediator' 'PASS' 'admission policy active: the remediator may only change the restart annotation' }
    $d = Get-Kube deployment remediator -n incidentlens
    if ($d.spec.replicas -eq 0) { Add-Result 'remediator' 'WARN' 'scaled to 0 (emergency stop?): resume with remediate.ps1 -ResumeRemediator'; return }
    $h = Get-ServiceApi 'incidentlens' 'remediator' 8006 '/health'
    $mode = ($d.spec.template.spec.containers[0].env | Where-Object { $_.name -eq 'REMEDIATION_MODE' }).value
    if (-not $mode) { $mode = 'dry-run' }   # the service's default
    if ($h.status -ne 'ok') { Add-Result 'remediator' 'FAIL' "health: $($h.status)" }
    elseif ($mode -ne 'dry-run') { Add-Result 'remediator' 'FAIL' "REMEDIATION_MODE=$mode - execution is not approved (the C4b-2 window is closed); go back to dry-run" }
    else { Add-Result 'remediator' 'PASS' "v$($h.version), REMEDIATION_MODE=dry-run (approved fixes are checked and reported, never applied)" }
    # The Argo CD token: only whether it is loaded or was rejected (the value is never read here).
    # The Argo CD account: disabled except during an approved live test (a ConfigMap, no secrets).
    $enabled = & kubectl --context $Context -n argocd get configmap argocd-cm -o 'jsonpath={.data.accounts\.remediator\.enabled}' 2>&1
    if ("$enabled".Trim() -ne 'false') { Add-Result 'remediator' 'FAIL' "Argo CD account remediator is ENABLED: disable it now with scripts/remediation/argocd-account.ps1 -Disable" }
    else { Add-Result 'remediator' 'PASS' 'Argo CD account remediator disabled (its tokens are rejected until an approved live test)' }
    $a = Get-ServiceApi 'incidentlens' 'remediator' 8006 '/actions'
    if ($a.argocd_token_rejected) { Add-Result 'remediator' 'WARN' "the Secret remediator-argocd-token does not hold an Argo CD token (ignored): recreate it (docs/remediation.md, 'The Argo CD token')" }
    elseif ($a.argocd_account_configured) { Add-Result 'remediator' 'PASS' 'Argo CD token loaded (account remediator: get + sync on orders, payments, inventory)' }
}

# 14. Drift: two things are applied by hand, not by Argo CD, so nothing would notice if they
#     changed. Compare each with Git. Only names are printed, never values.
Invoke-Check 'Drift' {
    # a) The admission policy. A server-side dry-run returns what the objects WOULD look like
    #    after applying the file (with the server's defaults filled in) without saving anything;
    #    that is compared with the live objects. (`kubectl diff` does the same, but needs a
    #    `diff` program, which Windows doesn't have.)
    $file = Join-Path $Repo 'deploy/policies/remediator-restart-only.yaml'
    $out = & kubectl --context $Context apply --dry-run=server -f $file -o json 2>&1
    if ($LASTEXITCODE -ne 0) { throw "dry-run of deploy/policies/remediator-restart-only.yaml failed: $out" }
    $would = ($out -join "`n") | ConvertFrom-Json -Depth 100
    $objects = if ($would.kind -eq 'List') { $would.items } else { @($would) }
    foreach ($o in $objects) {
        $what = "$($o.kind)/$($o.metadata.name)"
        $live = & kubectl --context $Context get $o.kind $o.metadata.name --ignore-not-found -o json 2>&1
        if ($LASTEXITCODE -ne 0) { throw "kubectl get $what failed: $live" }
        if (-not $live) { Add-Result 'Drift' 'FAIL' "$what is missing: kubectl apply -f deploy/policies/remediator-restart-only.yaml"; continue }
        $liveSpec = (($live -join "`n") | ConvertFrom-Json -Depth 100).spec | ConvertTo-Json -Depth 100 -Compress
        $gitSpec = $o.spec | ConvertTo-Json -Depth 100 -Compress
        if ($liveSpec -ne $gitSpec) { Add-Result 'Drift' 'FAIL' "$what differs from Git: re-apply deploy/policies/remediator-restart-only.yaml (docs/remediation.md)" }
        else { Add-Result 'Drift' 'PASS' "$what matches Git" }
    }
    # b) Argo CD's own settings (installed with Helm by hand). Needs helm and Python with PyYAML;
    #    without them this part is a WARN, not a FAIL.
    $python = Get-Command python -ErrorAction SilentlyContinue
    if (-not (Get-Command helm -ErrorAction SilentlyContinue) -or -not $python) {
        Add-Result 'Drift' 'WARN' "Argo CD values not compared: needs helm and python on PATH"; return
    }
    $values = & helm get values argocd -n argocd --kube-context $Context -o json 2>&1
    if ($LASTEXITCODE -ne 0) { Add-Result 'Drift' 'WARN' "Argo CD values not compared: helm get values failed"; return }
    $diff = $values | & $python.Source (Join-Path $Repo 'scripts/gitops/compare-helm-values.py') (Join-Path $Repo 'deploy/argocd/argocd-values.yaml') 2>&1
    switch ($LASTEXITCODE) {
        0 { Add-Result 'Drift' 'PASS' 'Argo CD Helm values match deploy/argocd/argocd-values.yaml' }
        1 { Add-Result 'Drift' 'FAIL' "Argo CD Helm values differ from Git ($(@($diff) -join '; ')): see docs/gitops.md before any helm upgrade" }
        default { Add-Result 'Drift' 'WARN' "Argo CD values not compared: $(@($diff) -join ' ') (is PyYAML installed? pip install pyyaml)" }
    }
}

# 15. Secrets: they exist (names only - values are never read or printed).
Invoke-Check 'Secrets' {
    foreach ($ns in $RequiredSecrets.Keys) {
        $names = & kubectl --context $Context -n $ns get secrets -o 'custom-columns=NAME:.metadata.name' --no-headers 2>&1
        if ($LASTEXITCODE -ne 0) { throw "listing secrets in $ns failed: $names" }
        $missing = @($RequiredSecrets[$ns] | Where-Object { $_ -notin $names })
        if ($missing.Count) { Add-Result 'Secrets' 'FAIL' "$ns : missing $($missing -join ', ') (see docs/demo.md, 'If the preflight fails')" }
        else { Add-Result 'Secrets' 'PASS' "$ns : $($RequiredSecrets[$ns] -join ', ')" }
        $optional = $OptionalSecrets[$ns]
        if (-not $optional) { continue }
        foreach ($name in $optional.Keys) {
            $onPurpose = $AbsentOnPurpose[$name]
            if ($onPurpose -and $name -notin $names) { Add-Result 'Secrets' 'PASS' "$ns : $name absent on purpose - $onPurpose" }
            elseif ($onPurpose) { Add-Result 'Secrets' 'WARN' "$ns : $name exists, but should only exist during an approved live test - $onPurpose" }
            elseif ($name -notin $names) { Add-Result 'Secrets' 'WARN' "$ns : $name missing (optional) - $($optional[$name])" }
            else { Add-Result 'Secrets' 'PASS' "$ns : $name (optional)" }
        }
    }
}

$counts = $Results | Group-Object Status -AsHashTable -AsString
$pass = if ($counts -and $counts['PASS']) { $counts['PASS'].Count } else { 0 }
$warn = if ($counts -and $counts['WARN']) { $counts['WARN'].Count } else { 0 }
$fail = if ($counts -and $counts['FAIL']) { $counts['FAIL'].Count } else { 0 }
Write-Host ''
if ($fail) { Write-Host "RESULT: FAIL - $pass pass, $warn warn, $fail fail. Fix the FAIL lines before the demo." -ForegroundColor Red; exit 1 }
elseif ($warn) { Write-Host "RESULT: WARN - $pass pass, $warn warn. The demo can run; read the WARN lines." -ForegroundColor Yellow; exit 0 }
else { Write-Host "RESULT: PASS - all $pass checks passed. Ready for the demo." -ForegroundColor Green; exit 0 }
