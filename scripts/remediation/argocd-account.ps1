<#
.SYNOPSIS
    Shows, enables or disables the remediator's Argo CD account (docs/remediation.md).

.DESCRIPTION
    The Argo CD account `remediator` is DISABLED in Git (deploy/argocd/argocd-values.yaml).
    While it is disabled, Argo CD rejects every one of its tokens, including any token the
    account created for itself. It is enabled only for an approved live test, and disabled
    again right after.

    -Status            shows whether it is enabled (reads the ConfigMap argocd-cm; no secrets).
    -Disable           disables it now.
    -During { ... }    enables it, runs the script block, and ALWAYS disables it again: also
                       when the block fails or you press Ctrl+C. Use this for live tests.
    -Enable            enables it without disabling it afterwards. Avoid: prefer -During.
                       The preflight reports FAIL while the account is enabled.

    Enable and disable change one key of argocd-cm by hand. The next `helm upgrade` of Argo CD
    puts back the value in Git ("false"). No token is read or printed by this script.

.EXAMPLE
    ./scripts/remediation/argocd-account.ps1 -Status
.EXAMPLE
    ./scripts/remediation/argocd-account.ps1 -During { ./scripts/remediation/remediate.ps1 -List }
#>
[CmdletBinding(DefaultParameterSetName = 'Status')]
param(
    [Parameter(ParameterSetName = 'Status')][switch]$Status,
    [Parameter(ParameterSetName = 'Enable', Mandatory)][switch]$Enable,
    [Parameter(ParameterSetName = 'Disable', Mandatory)][switch]$Disable,
    [Parameter(ParameterSetName = 'During', Mandatory)][scriptblock]$During,
    [string]$Context = 'kind-incidentlens'
)

$ErrorActionPreference = 'Stop'
$Key = 'accounts.remediator.enabled'

function Get-AccountEnabled {
    $value = & kubectl --context $Context -n argocd get configmap argocd-cm -o "jsonpath={.data.accounts\.remediator\.enabled}" 2>&1
    if ($LASTEXITCODE -ne 0) { throw "kubectl get configmap argocd-cm failed: $value" }
    # Argo CD's default when the key is missing is "enabled".
    return ("$value".Trim() -ne 'false')
}

function Set-AccountEnabled([bool]$On) {
    $value = if ($On) { 'true' } else { 'false' }
    $patch = @{ data = @{ $Key = $value } } | ConvertTo-Json -Compress
    $out = & kubectl --context $Context -n argocd patch configmap argocd-cm --type merge -p $patch 2>&1
    if ($LASTEXITCODE -ne 0) { throw "kubectl patch configmap argocd-cm failed: $out" }
    if ((Get-AccountEnabled) -ne $On) { throw "argocd-cm still says $Key is not '$value'" }
    Write-Host "Argo CD account remediator: $(if ($On) { 'ENABLED' } else { 'disabled' })"
}

switch ($PSCmdlet.ParameterSetName) {
    'Status' {
        $on = Get-AccountEnabled
        Write-Host "Argo CD account remediator: $(if ($on) { 'ENABLED (disable it: -Disable)' } else { 'disabled (its tokens are rejected)' })"
        if ($on) { exit 1 }
    }
    'Disable' { Set-AccountEnabled $false }
    'Enable' {
        Write-Warning 'Enabling the remediator account until you run -Disable. Prefer -During { ... }.'
        Set-AccountEnabled $true
    }
    'During' {
        try {
            Set-AccountEnabled $true
            & $During
        }
        finally {
            # Runs on success, on error and on Ctrl+C. Retried, because leaving it enabled is the risk.
            $disabled = $false
            foreach ($attempt in 1..3) {
                try { Set-AccountEnabled $false; $disabled = $true; break }
                catch { Write-Warning "Disabling failed (attempt $attempt): $_"; Start-Sleep -Seconds 2 }
            }
            if (-not $disabled) {
                Write-Error 'The Argo CD account remediator could NOT be disabled. Run: ./scripts/remediation/argocd-account.ps1 -Disable'
            }
        }
    }
}
