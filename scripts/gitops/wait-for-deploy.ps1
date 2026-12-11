<#
.SYNOPSIS
    Waits until Argo CD has deployed a Git commit everywhere, then says so (or times out and says what lags).

.DESCRIPTION
    "Deployed" means, for the target commit (default: the newest commit on GitHub's main):
      1. all 11 Argo CD apps report that commit as their revision, and are Synced and Healthy;
      2. each service Deployment runs the image tag that deploy/helm/values/<service>.yaml has at
         that commit, and its rollout has finished (all replicas updated and ready).
    Checking the image as well matters: an app can show Synced/Healthy for a moment while the
    new pod is still starting.

    Read-only by default: it only uses `kubectl get` and git. With -Refresh it also asks Argo CD
    to look at Git now instead of at its next 2-minute check, by adding the annotation
    argocd.argoproj.io/refresh=normal to the apps that are behind. That annotation is the same
    thing the Refresh button in the UI does; Argo CD removes it once done. Nothing else is changed.

    Only ever talks to one local kind cluster: kind-incidentlens, or the kind-* context given
    with -Context. Guide: docs/gitops.md ("Verify a deployment").

.PARAMETER Revision
    The commit to wait for (full or short SHA). Default: the newest commit on origin/main.
    The commit must exist in your checkout (run git pull first).

.PARAMETER TimeoutMinutes
    Give up after this long. Default 10.

.PARAMETER Refresh
    Ask Argo CD to check Git now for the apps that are behind (at most once every 2 minutes per app).

.PARAMETER Context
    The kube context. Default kind-incidentlens. Only local kind clusters (kind-*) are accepted.

.EXAMPLE
    git pull; ./scripts/gitops/wait-for-deploy.ps1
    ./scripts/gitops/wait-for-deploy.ps1 -Refresh -TimeoutMinutes 15
#>
[CmdletBinding()]
param(
    [string]$Revision,
    [ValidateRange(1, 60)]
    [int]$TimeoutMinutes = 10,
    [switch]$Refresh,
    [ValidatePattern('^kind-[a-z0-9-]+$')]
    [string]$Context = 'kind-incidentlens'
)

$ErrorActionPreference = 'Stop'
$Repo = (Resolve-Path "$PSScriptRoot/../..").Path
$Apps = @('incidentlens-root', 'orders', 'payments', 'inventory', 'incident-manager',
          'investigator', 'remediator', 'postgres', 'traffic', 'incidentlens-monitoring',
          'network-policies')
$Services = @('orders', 'payments', 'inventory', 'incident-manager', 'investigator', 'remediator')
$PollSeconds = 15

function Get-Kube {
    $out = & kubectl --context $Context get @args -o json 2>&1
    if ($LASTEXITCODE -ne 0) { throw "kubectl get $($args -join ' '): $out" }
    ($out -join "`n") | ConvertFrom-Json -Depth 100
}

# 1. Which commit, and which image tags belong to it?
if (-not $Revision) {
    $remote = & git -C $Repo ls-remote origin refs/heads/main 2>&1
    if ($LASTEXITCODE -ne 0 -or -not $remote) { throw "git ls-remote failed (offline? pass -Revision): $remote" }
    $Revision = (-split ($remote | Select-Object -First 1))[0]
}
$full = & git -C $Repo rev-parse --verify --quiet "$Revision^{commit}"
if ($LASTEXITCODE -ne 0 -or -not $full) {
    throw "Commit $Revision is not in your checkout. Run 'git pull' first, then run this again."
}
$Revision = "$full".Trim()
$short = $Revision.Substring(0, 7)

$WantTags = @{}
foreach ($svc in $Services) {
    $yaml = (& git -C $Repo show "${Revision}:deploy/helm/values/$svc.yaml") -join "`n"
    $m = [regex]::Match($yaml, '(?m)^image:\s*\n(?:\s+.*\n)*?\s+tag:\s*"?([^"\s]+)"?')
    if (-not $m.Success) { throw "Could not read the image tag from deploy/helm/values/$svc.yaml at $short" }
    $WantTags[$svc] = $m.Groups[1].Value
}

Write-Host "Waiting for $short ($(& git -C $Repo log -1 --format=%s $Revision)) - timeout $TimeoutMinutes min$(if ($Refresh) { ', with refresh' })"
Write-Host "Expected images: $(($Services | ForEach-Object { "$_=$($WantTags[$_])" }) -join ', ')`n"

# 2. Poll until everything matches.
$start = Get-Date
$deadline = $start.AddMinutes($TimeoutMinutes)
$lastRefresh = @{}
while ($true) {
    $lagging = [System.Collections.Generic.List[string]]::new()

    $live = @{}
    foreach ($a in (Get-Kube applications -n argocd).items) { $live[$a.metadata.name] = $a }
    foreach ($name in $Apps) {
        $a = $live[$name]
        if (-not $a) { $lagging.Add("${name}: missing"); continue }
        $rev = "$($a.status.sync.revision)"
        $sync = $a.status.sync.status; $health = $a.status.health.status
        if ($rev -ne $Revision) {
            $at = if ($rev.Length -ge 7) { $rev.Substring(0, 7) } else { $rev }
            $lagging.Add("$name@$at")
            $due = -not $lastRefresh[$name] -or ((Get-Date) - $lastRefresh[$name]).TotalSeconds -ge 120
            if ($Refresh -and $due) {
                & kubectl --context $Context -n argocd annotate application $name argocd.argoproj.io/refresh=normal --overwrite | Out-Null
                $lastRefresh[$name] = Get-Date
            }
        } elseif ($sync -ne 'Synced' -or $health -ne 'Healthy') {
            $lagging.Add("$name ($sync/$health)")
        }
    }

    foreach ($svc in $Services) {
        # On a new cluster the Deployment appears only once Argo CD has synced its app: wait for it.
        $found = & kubectl --context $Context -n incidentlens get deployment $svc --ignore-not-found -o name 2>&1
        if ($LASTEXITCODE -ne 0) { throw "kubectl get deployment $svc failed: $found" }
        if (-not $found) { $lagging.Add("$svc not created yet"); continue }
        $d = Get-Kube deployment $svc -n incidentlens
        $tag = ($d.spec.template.spec.containers[0].image -split ':')[-1]
        $s = $d.status
        $done = ($s.observedGeneration -ge $d.metadata.generation) -and ($s.updatedReplicas -eq $d.spec.replicas) -and
                ($s.readyReplicas -eq $d.spec.replicas) -and (-not $s.unavailableReplicas)
        if ($tag -ne $WantTags[$svc]) { $lagging.Add("$svc image $tag") }
        elseif (-not $done) { $lagging.Add("$svc rolling out") }
    }

    $elapsed = [int]((Get-Date) - $start).TotalSeconds
    if ($lagging.Count -eq 0) {
        Write-Host ("[{0,4}s] DEPLOYED: all {2} apps Synced/Healthy at {1}; all {3} services run their Git image." -f $elapsed, $short, $Apps.Count, $Services.Count) -ForegroundColor Green
        exit 0
    }
    Write-Host ("[{0,4}s] waiting for: {1}" -f $elapsed, ($lagging -join ', '))
    if ((Get-Date) -ge $deadline) {
        Write-Host "TIMEOUT after $TimeoutMinutes min. Still behind: $($lagging -join ', ')" -ForegroundColor Red
        Write-Host 'Next steps: docs/gitops.md, "Verify a deployment" (try -Refresh; a stuck app may need a hard refresh).'
        exit 1
    }
    Start-Sleep -Seconds $PollSeconds
}
