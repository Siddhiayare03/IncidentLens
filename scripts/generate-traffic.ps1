<#
.SYNOPSIS
    Sends a realistic mix of requests to the three IncidentLens services on the
    local kind cluster, so Prometheus and Grafana have data to show.

.DESCRIPTION
    Opens its own temporary port-forwards (local ports 18001-18003, so it doesn't
    clash with any you already have open), sends requests, prints a summary of
    status codes, then closes the port-forwards.

    About 15% of requests are deliberately bad (404 Not Found, 422 Validation Error)
    so the error panels have something to show. This is NOT a load test (that is
    Locust, in Phase 4).

.PARAMETER Requests
    How many requests to send in total. Default 300.

.PARAMETER DelayMs
    Pause between requests, in milliseconds. Default 100 (about 10 requests/second).

.EXAMPLE
    .\scripts\generate-traffic.ps1
    .\scripts\generate-traffic.ps1 -Requests 1000 -DelayMs 50
#>
param(
    [int]$Requests = 300,
    [int]$DelayMs = 100
)

$ErrorActionPreference = 'Stop'
$context = 'kind-incidentlens'
$services = @{ orders = 18001; payments = 18002; inventory = 18003 }
$targetPorts = @{ orders = 8001; payments = 8002; inventory = 8003 }

function Send-Request {
    param([string]$Method, [string]$Url, [object]$Body)
    $params = @{ Method = $Method; Uri = $Url; UseBasicParsing = $true; TimeoutSec = 5 }
    if ($null -ne $Body) {
        $params.ContentType = 'application/json'
        $params.Body = ($Body | ConvertTo-Json -Compress)
    }
    try {
        return [int](Invoke-WebRequest @params).StatusCode
    }
    catch {
        # 4xx/5xx responses arrive as exceptions; keep their status code.
        if ($_.Exception.Response) { return [int]$_.Exception.Response.StatusCode }
        return 0   # no response at all (connection failed / timeout)
    }
}

# ---------- Open temporary port-forwards ----------
$forwards = @()
foreach ($name in $services.Keys) {
    $forwards += Start-Process kubectl -PassThru -WindowStyle Hidden -ArgumentList @(
        "--context=$context", '-n', 'incidentlens', 'port-forward',
        "svc/$name", "$($services[$name]):$($targetPorts[$name])"
    )
}

try {
    # Port-forwards take a few seconds to start: retry for up to 15 seconds.
    foreach ($name in $services.Keys) {
        $ok = $false
        for ($try = 1; $try -le 15 -and -not $ok; $try++) {
            Start-Sleep -Seconds 1
            $ok = (Send-Request GET "http://localhost:$($services[$name])/health") -eq 200
        }
        if (-not $ok) {
            throw "Cannot reach '$name'. Is the cluster running? Try: kubectl --context $context -n incidentlens get pods"
        }
    }

    $o = "http://localhost:$($services.orders)"
    $p = "http://localhost:$($services.payments)"
    $i = "http://localhost:$($services.inventory)"
    $results = @{}

    Write-Host "Sending $Requests requests..."
    for ($n = 1; $n -le $Requests; $n++) {
        $roll = Get-Random -Maximum 100
        $status = switch ($roll) {
            { $_ -lt 20 } { Send-Request POST "$o/orders" @{ customer_id = "cust-$(Get-Random -Max 50)"; item_id = 'item-001'; quantity = (Get-Random -Min 1 -Max 5) }; break }
            { $_ -lt 30 } { Send-Request GET "$o/orders"; break }
            { $_ -lt 45 } { Send-Request POST "$p/payments" @{ order_id = "ord-$n"; amount = '{0:N2}' -f (Get-Random -Min 1 -Max 500); currency = (Get-Random -InputObject 'INR', 'INR', 'USD', 'EUR') }; break }
            { $_ -lt 55 } { Send-Request GET "$p/payments"; break }
            { $_ -lt 70 } { Send-Request GET "$i/inventory"; break }
            { $_ -lt 85 } { Send-Request PUT "$i/inventory/item-00$(Get-Random -Min 1 -Max 4)" @{ name = 'Restocked item'; quantity = (Get-Random -Max 200) }; break }
            # ~15% deliberately bad requests
            { $_ -lt 90 } { Send-Request GET "$o/orders/does-not-exist"; break }               # 404
            { $_ -lt 95 } { Send-Request POST "$o/orders" @{ customer_id = 'c1'; quantity = 0 }; break }   # 422
            default       { Send-Request GET "$i/inventory/item-999"; break }                  # 404
        }
        $results[$status] = 1 + [int]$results[$status]
        if ($n % 50 -eq 0) { Write-Host "  $n / $Requests" }
        Start-Sleep -Milliseconds $DelayMs
    }

    Write-Host "`nDone. Responses by status code:"
    $results.GetEnumerator() | Sort-Object Name | ForEach-Object { Write-Host ("  {0}: {1}" -f $_.Name, $_.Value) }
}
finally {
    $forwards | Stop-Process -ErrorAction SilentlyContinue
}
