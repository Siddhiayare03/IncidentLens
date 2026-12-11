<#
.SYNOPSIS
    Creates every Secret a NEW IncidentLens cluster needs, in one go. Values are never shown.

.DESCRIPTION
    The same Secrets the guides create one by one (docs/rebuild.md lists them), for a new local
    kind cluster:

      monitoring    grafana-admin, alertmanager-discord, incident-manager-webhook
      incidentlens  postgres-credentials, orders-db-credentials, incident-manager-webhook,
                    investigator-rca-token, investigator-discord,
                    remediator-token, remediation-approval-token

    - Passwords and tokens are random (32 characters from the .NET secure random generator) and
      go straight into the Secret: they are never printed, written to a file or put on the
      command line (the Secret is sent to kubectl on standard input).
    - incident-manager-webhook gets the SAME token in both namespaces (Alertmanager sends it,
      incident-manager checks it). remediator-token and remediation-approval-token always get
      DIFFERENT tokens (the remediator must not be able to approve).
    - The Discord webhook URL is read from the CLIPBOARD (copy it in Discord first, then TYPE
      the command; pasting would replace the clipboard). It is used for both Discord Secrets,
      must look like https://discord.com/api/webhooks/<id>/<token>, and the clipboard is
      cleared afterwards. (Not a hidden prompt: in some terminals, VS Code's included, Ctrl+V
      doesn't paste into hidden input; found in the C5-5 rebuild test.)
    - A Secret that already exists is KEPT, never overwritten (Postgres only reads its
      passwords on first start, so replacing them later would lock the services out).
    - Not created: remediator-argocd-token. It exists only during an approved live test
      (docs/remediation.md, "The Argo CD token").

    Only talks to a local kind cluster (a context named kind-*).

.PARAMETER Context
    The kube context of the new cluster, for example kind-incidentlens-rebuild. Required, so a
    Secret is never created in the wrong cluster by accident.

.EXAMPLE
    # 1. In Discord: Edit Channel -> Integrations -> Webhooks -> your webhook -> Copy Webhook URL
    # 2. TYPE (don't paste) this line:
    ./scripts/setup/new-cluster-secrets.ps1 -Context kind-incidentlens-rebuild
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [ValidatePattern('^kind-[a-z0-9-]+$')]
    [string]$Context
)

$ErrorActionPreference = 'Stop'

function New-RandomToken {
    # 24 secure random bytes -> 32 base64 characters; + and / swapped for letters (URL-safe).
    $bytes = [byte[]]::new(24)
    [System.Security.Cryptography.RandomNumberGenerator]::Fill($bytes)
    [Convert]::ToBase64String($bytes).Replace('+', 'x').Replace('/', 'y')
}

function Test-SecretExists([string]$Namespace, [string]$Name) {
    $found = & kubectl --context $Context -n $Namespace get secret $Name --ignore-not-found -o name 2>&1
    if ($LASTEXITCODE -ne 0) { throw "kubectl get secret $Namespace/$Name failed: $found" }
    [bool]$found
}

function New-ClusterSecret([string]$Namespace, [string]$Name, [hashtable]$Data) {
    if (Test-SecretExists $Namespace $Name) {
        Write-Host "  kept     $Namespace/$Name (already exists)" -ForegroundColor Yellow
        return
    }
    # The values travel to kubectl on standard input, never on the command line.
    # `create`, not `apply`: apply would also store the values in an annotation.
    $manifest = @{
        apiVersion = 'v1'; kind = 'Secret'; type = 'Opaque'
        metadata   = @{ name = $Name; namespace = $Namespace }
        stringData = $Data
    } | ConvertTo-Json -Depth 5 -Compress
    $out = $manifest | & kubectl --context $Context create -f - 2>&1
    if ($LASTEXITCODE -ne 0) {
        # kubectl's error can't contain the values (they were not on the command line), but keep it short.
        throw "creating $Namespace/$Name failed: $(("$out" -split "`n")[0])"
    }
    $sizes = ($Data.Keys | Sort-Object | ForEach-Object { "$_ $($Data[$_].Length) chars" }) -join ', '
    Write-Host "  created  $Namespace/$Name ($sizes)" -ForegroundColor Green
}

# 0. The cluster must answer, and both namespaces must exist.
$nodes = & kubectl --context $Context get nodes -o name 2>&1
if ($LASTEXITCODE -ne 0) { throw "context $Context does not answer: $nodes" }
foreach ($ns in 'monitoring', 'incidentlens') {
    $found = & kubectl --context $Context get namespace $ns --ignore-not-found -o name 2>&1
    if (-not $found) {
        & kubectl --context $Context create namespace $ns | Out-Null
        Write-Host "  created  namespace $ns" -ForegroundColor Green
    }
}

# 1. The Discord webhook URL, from the clipboard. Only needed if a Discord Secret is still missing.
$needDiscord = -not (Test-SecretExists 'monitoring' 'alertmanager-discord') -or
               -not (Test-SecretExists 'incidentlens' 'investigator-discord')
$discordUrl = $null
if ($needDiscord) {
    $discordUrl = "$(Get-Clipboard -Raw)".Trim()
    if ($discordUrl -notmatch '^https://(discord|discordapp)\.com/api/webhooks/\d+/[\w-]+$') {
        $length = $discordUrl.Length
        $discordUrl = $null
        throw "the clipboard does not hold a Discord webhook URL (length $length). Nothing was created. Copy the URL in Discord, then TYPE the command again (pasting it would replace the clipboard)."
    }
    Set-Clipboard -Value ' '   # the URL is a password: don't leave it on the clipboard
}

Write-Host "Secrets for $Context (values are never shown):"

# 2. monitoring
New-ClusterSecret 'monitoring' 'grafana-admin' @{ 'admin-user' = 'admin'; 'admin-password' = (New-RandomToken) }
if ($discordUrl) { New-ClusterSecret 'monitoring' 'alertmanager-discord' @{ 'webhook-url' = $discordUrl } }
else { New-ClusterSecret 'monitoring' 'alertmanager-discord' @{} }   # exists: reported as kept

# 3. The webhook token: the same value in both namespaces, so create both or neither.
$hasMon = Test-SecretExists 'monitoring' 'incident-manager-webhook'
$hasApp = Test-SecretExists 'incidentlens' 'incident-manager-webhook'
if ($hasMon -ne $hasApp) {
    throw "incident-manager-webhook exists in only one namespace. Both must hold the same token: delete the one that exists and run again (docs/incident-manager.md, 'Rotate')."
}
$webhook = New-RandomToken
New-ClusterSecret 'monitoring' 'incident-manager-webhook' @{ token = $webhook }
New-ClusterSecret 'incidentlens' 'incident-manager-webhook' @{ token = $webhook }
Remove-Variable webhook

# 4. incidentlens
New-ClusterSecret 'incidentlens' 'postgres-credentials' @{ 'postgres-password' = (New-RandomToken); 'app-password' = (New-RandomToken) }
New-ClusterSecret 'incidentlens' 'orders-db-credentials' @{ password = (New-RandomToken) }
New-ClusterSecret 'incidentlens' 'investigator-rca-token' @{ token = (New-RandomToken) }
if ($discordUrl) { New-ClusterSecret 'incidentlens' 'investigator-discord' @{ 'webhook-url' = $discordUrl } }
else { New-ClusterSecret 'incidentlens' 'investigator-discord' @{} }
New-ClusterSecret 'incidentlens' 'remediator-token' @{ token = (New-RandomToken) }
New-ClusterSecret 'incidentlens' 'remediation-approval-token' @{ token = (New-RandomToken) }   # a new, different token
$discordUrl = $null

Write-Host "`nDone. Next step: docs/rebuild.md, step 4 (the monitoring stack)."
