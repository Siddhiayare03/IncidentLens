# Notifications: Discord

This guide covers how IncidentLens alerts reach people: **Alertmanager** posts every IncidentLens alert to a **Discord** channel, once when it starts (🔴 FIRING) and once when it clears (✅ RESOLVED).

Alerts themselves (what each one means, how to test them) are in [alerts.md](alerts.md).

Since Milestone 5.4 a second sender posts to the same channel: the **investigator**, a 🔎
*Automatic RCA* message under each new incident's alert, with the probable cause. It uses its
own copy of the webhook URL (Secret `investigator-discord` in the `incidentlens` namespace):
[investigator.md, Discord messages](investigator.md#discord-messages). If the Discord webhook is
replaced, update both Secrets.

## Concepts in plain English

| Term | Meaning |
|---|---|
| **Notification** | A message to a person, sent because an alert fires. Detection without notification helps nobody at 3 a.m. |
| **Receiver** | An Alertmanager target: where notifications for a group of alerts go. Ours: `incidentlens` (Discord) and `null` (sent nowhere) |
| **Route** | Rules that pick the receiver for each alert, e.g. "alerts named `IncidentLens…` go to `incidentlens`" |
| **Group** | Alerts that are sent together in one message. Ours: one group per alert name and service, e.g. *ImagePullFailure · orders* |
| **Discord webhook** | A secret URL that lets a program post into one Discord channel, with no bot and no login |
| **Kubernetes Secret** | An object that stores sensitive values (passwords, tokens, our webhook URL) inside the cluster, apart from the configuration |
| **Silence** | A rule in Alertmanager that stops notifications for matching alerts for a while (planned work, tests) |

## How it works

```
 Prometheus: rule IncidentLensImagePullFailure firing
        │
        ▼
 Alertmanager
   route: alertname =~ "IncidentLens.+" ──► receiver "incidentlens"     (everything else ──► "null")
   group by alertname + service, wait 30 s for related alerts
   template discord.tmpl ──► title + message
   URL read from /etc/alertmanager/secrets/alertmanager-discord/webhook-url   (the Secret, mounted as a file)
        │ HTTPS                                    │ continue: true (same alerts, second route)
        ▼                                          ▼
 Discord channel #incidentlens-alerts        receiver "incident-manager": webhook, every 1 min
                                             POST http://incident-manager.incidentlens.svc:8004/webhooks/alertmanager
                                             Authorization: Bearer <token from incident-manager-webhook Secret>
```

Since Milestone 4.3 the same alerts also go to **incident-manager**, which records them as incidents ([incident-manager.md](incident-manager.md#alertmanager-webhook)). A route normally stops at the first match; `continue: true` on the Discord route lets the next route match too. CI checks this with `amtool config routes test`: an IncidentLens alert must reach both receivers, a built-in one neither.

- **Only our own 14 alerts** (names starting with `IncidentLens`) are sent. The ~100 built-in Kubernetes alerts (`KubePodNotReady`, `CPUThrottlingHigh`, `Watchdog`...) go to `null`: they would flood the channel, and too many alerts is the main reason people stop reading them.
- **The URL never appears in Git, in Helm values or in Alertmanager's configuration**: only the file path does. Alertmanager reads the file each time it sends.
- Discord colours the message red while firing and green when resolved.

### What a message looks like

```
🔴 FIRING · IncidentLensImagePullFailure · orders
orders: container image cannot be pulled
Severity: critical · Pod: orders-5d9c7b6f4-x2k8p
Started: 2026-12-05 14:24:45 IST
Runbook: https://github.com/Siddhiayare03/IncidentLens/blob/main/docs/runbooks/incidentlens-image-pull-failure.md
```

The runbook link opens the alert's runbook in [docs/runbooks/](runbooks/README.md): what it means and what to do, step by step. When several pods of one service hit the same alert, they share one message and the title shows the count, e.g. `(2)`.

### Timing

| Setting | Value | Effect |
|---|---|---|
| `group_wait` | 30 s | First message of a new group: 30 s after the alert fires (related alerts can join) |
| `group_interval` | 5 min | Changes to a group (another pod, or **resolved**) are sent at most every 5 minutes, so the ✅ message comes up to 5 minutes after the fix |
| `repeat_interval` | 4 h | A still-firing alert is posted again every 4 hours |

## Files

| File | Purpose |
|---|---|
| `deploy/monitoring/kube-prometheus-stack-values.yaml` (section `alertmanager`) | Route, Discord receiver, message template (`templateFiles: discord.tmpl`), Secret mount (`alertmanagerSpec.secrets`) |
| `deploy/monitoring/alertmanager-tests/{firing,resolved}.json` | Sample alerts, to preview the message (locally and in CI) |
| `.github/workflows/ci.yaml` (job `alertmanager`) | Checks the configuration and renders both messages with `amtool` on every pull request |
| Secret `alertmanager-discord` (cluster only, **never in Git**) | Key `webhook-url`: the Discord webhook URL |

## Setup (once per cluster)

### 1. Create the Discord webhook and the Secret

**In Discord** (a private server of your own is best):

1. **+** (Add a Server, bottom of the left bar) → **Create My Own** → **For me and my friends** → name it `IncidentLens`.
2. **+** next to **TEXT CHANNELS** → name `incidentlens-alerts` → **Create Channel**.
3. Hover over the channel → ⚙️ **Edit Channel** → **Integrations** → **Webhooks** → **New Webhook**. Click it, rename it `Alertmanager`.

The URL looks like `https://discord.com/api/webhooks/<number>/<token>`. **It is a password**: anyone who has it can post in your channel. Don't paste it into a chat, a file or Git.

**In PowerShell**, from the `IncidentLens` folder. The URL is read from the clipboard, so it is never typed, shown or stored in your command history.

a) Paste and run this. It only defines a command called `New-DiscordSecret`; nothing happens yet:

```powershell
function New-DiscordSecret {
    $url = (Get-Clipboard -Raw).Trim()
    if ($url -match '^https://(discord|discordapp)\.com/api/webhooks/\d+/[\w-]+$') {
        kubectl --context kind-incidentlens -n monitoring create secret generic alertmanager-discord --from-literal=webhook-url=$url
        Set-Clipboard -Value ' '
    } else {
        Write-Host "Clipboard does not hold a Discord webhook URL (length $($url.Length)). Copy it in Discord and try again." -ForegroundColor Red
    }
}
```

b) In Discord, click **Copy Webhook URL**.

c) Back in the terminal, **type** (don't paste) `New-DiscordSecret` and press Enter. Typing keeps the URL on the clipboard; pasting would replace it.

Expected: `secret/alertmanager-discord created`. The command creates the Secret only if the clipboard really holds a webhook URL, then clears the clipboard.

Check it, without showing the URL:

```powershell
kubectl --context kind-incidentlens -n monitoring describe secret alertmanager-discord
```

Expected last line: `webhook-url:  121 bytes` (about 120). `describe` shows sizes, never values.

> Why not `Read-Host -AsSecureString`? In that hidden-input mode **Ctrl+V doesn't paste**: it stores one invisible control character (length 1). Reading the clipboard avoids that.

### 2. Install or upgrade the monitoring stack

Both Secrets must exist **before** this step: `alertmanager-discord` (above) and `incident-manager-webhook` ([incident-manager.md](incident-manager.md#create-the-webhook-token-once-per-cluster)). Alertmanager mounts them, and without them its pod waits in `ContainerCreating`.

```powershell
helm upgrade --install monitoring oci://ghcr.io/prometheus-community/charts/kube-prometheus-stack --version 94.4.1 -n monitoring -f deploy/monitoring/kube-prometheus-stack-values.yaml --kube-context kind-incidentlens --wait --timeout 10m
kubectl --context kind-incidentlens -n monitoring rollout status statefulset/alertmanager-monitoring-kube-prometheus-alertmanager
```

Expected: `statefulset rolling update complete`. Alertmanager restarts once, because a new Secret is mounted.

### 3. Check it

```powershell
kubectl --context kind-incidentlens -n monitoring exec alertmanager-monitoring-kube-prometheus-alertmanager-0 -c alertmanager -- sh -c "wc -c < /etc/alertmanager/secrets/alertmanager-discord/webhook-url; ls /etc/alertmanager/config/"
```

Expected: `121` (the URL's size), and `discord.tmpl` among the files. Then [send a test notification](#send-a-test-notification).

## Send a test notification

Alertmanager's own tool, `amtool`, is inside its pod. This sends a made-up alert, `IncidentLensDiscordTest`, that ends by itself after 15 minutes:

```powershell
$start = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
$end = (Get-Date).ToUniversalTime().AddMinutes(15).ToString("yyyy-MM-ddTHH:mm:ssZ")
kubectl --context kind-incidentlens -n monitoring exec alertmanager-monitoring-kube-prometheus-alertmanager-0 -c alertmanager -- amtool alert add --alertmanager.url=http://localhost:9093 alertname=IncidentLensDiscordTest namespace=incidentlens service=test severity=test '--annotation=summary="Test notification: no action needed"' "--start=$start" "--end=$end"
```

- `$start` / `$end`: the alert's start (now) and end (in 15 minutes), in the UTC format Alertmanager expects. Without `--start`, amtool would show the end time as the start.
- The words after `amtool alert add` are the alert's labels; `--annotation` adds the text shown in the message.

About 30 seconds later, `🔴 FIRING · IncidentLensDiscordTest · test` appears in Discord. To resolve it now (✅ follows within 5 minutes), set the end to the current time and run the `amtool alert add` line again:

```powershell
$end = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
```

Did Alertmanager send it? Its own counters say so (Discord's answer, not just the attempt):

```powershell
kubectl --context kind-incidentlens get --raw '/api/v1/namespaces/monitoring/services/monitoring-kube-prometheus-alertmanager:9093/proxy/metrics' | Select-String 'alertmanager_notifications(_failed)?_total\{integration="discord"'
```

`alertmanager_notifications_total` counts messages delivered; every `..._failed_total` line should be `0`. The `reason` label of a non-zero one says what went wrong (see [Troubleshooting](#troubleshooting)).

For a test with a real alert, see [alerts.md, Try it](alerts.md#try-it-two-safe-live-tests).

## Change the message

Edit `templateFiles: discord.tmpl` in `deploy/monitoring/kube-prometheus-stack-values.yaml`, then preview it with the sample alerts before installing. In PowerShell, from the `IncidentLens` folder:

```powershell
$d = "$env:TEMP\am-check"; New-Item -ItemType Directory -Force $d | Out-Null
docker run --rm -v "${PWD}:/workdir" -v "${d}:/out" --entrypoint sh mikefarah/yq:4.54.3 -c "yq '.alertmanager.config' deploy/monitoring/kube-prometheus-stack-values.yaml > /out/alertmanager.yaml && yq '.alertmanager.templateFiles[]' deploy/monitoring/kube-prometheus-stack-values.yaml > /out/discord.tmpl"
Copy-Item deploy/monitoring/alertmanager-tests/*.json $d
docker run --rm -v "${d}:/etc/alertmanager/config" --entrypoint amtool quay.io/prometheus/alertmanager:v0.35.1 check-config /etc/alertmanager/config/alertmanager.yaml
docker run --rm -v "${d}:/t" --entrypoint amtool quay.io/prometheus/alertmanager:v0.35.1 template render --template.glob=/t/discord.tmpl --template.data=/t/firing.json --template.text='{{ template `incidentlens.discord.title` . }} {{ template `incidentlens.discord.message` . }}'
```

- `yq` takes the Alertmanager part out of the Helm values file and writes it to a temporary folder (inside its container, so the files stay UTF-8 in every PowerShell version); `amtool check-config` checks it (expected: `SUCCESS`); `amtool template render` prints the message for the sample alert (use `resolved.json` for the ✅ version).
- CI runs the same checks on every pull request and shows both messages on the run's **Summary** page.
- Then install with [step 2](#2-install-or-upgrade-the-monitoring-stack). Times are shown in IST (`Asia/Kolkata`); change `tz "..."` in the template for another time zone.

## Silence alerts during planned work

A silence stops the Discord messages for matching alerts (they still show in Prometheus and Grafana): Alertmanager http://localhost:9093 → **New Silence** → matchers, e.g. `service="payments"` → duration → **Create**. Or from PowerShell:

```powershell
kubectl --context kind-incidentlens -n monitoring exec alertmanager-monitoring-kube-prometheus-alertmanager-0 -c alertmanager -- amtool silence add --alertmanager.url=http://localhost:9093 service=payments --duration=1h --comment="Planned work" --author=me
```

Silences expire by themselves; `amtool silence query` lists them and `amtool silence expire <id>` ends one early (same `kubectl exec ... --` prefix).

## Replace the webhook URL (if it leaked)

Anyone with the URL can post in the channel, so replace it if it was ever shared:

1. Discord → **Edit Channel** → **Integrations** → **Webhooks** → the webhook → **Delete Webhook**. The old URL stops working immediately.
2. Create a new webhook ([step 1](#1-create-the-discord-webhook-and-the-secret)), then replace the Secret: delete it and run `New-DiscordSecret` again:

```powershell
kubectl --context kind-incidentlens -n monitoring delete secret alertmanager-discord
New-DiscordSecret
```

No restart needed: Kubernetes updates the mounted file within about a minute, and Alertmanager reads it at each send. [Send a test notification](#send-a-test-notification) to check.

## Security

- **The webhook URL only exists in Discord and in the Secret.** It is not in Git, not in the Helm values and not in Alertmanager's configuration or status page (they only contain the file path). It never needs to be pasted anywhere.
- Kubernetes Secrets are only base64-encoded, not encrypted, inside the cluster: anyone who can read Secrets in `monitoring` can read the URL. On the local cluster that is only you. A shared or cloud cluster would add encryption at rest and stricter RBAC.
- If Discord rejects the URL (deleted, mistyped), nothing crashes: Alertmanager logs the error, counts it in `alertmanager_notifications_failed_total`, and the built-in `AlertmanagerFailedToSendAlerts` alert fires.
- A webhook can only post into its own channel: it can't read messages or change the server.

## Troubleshooting

| Problem | Cause | Fix |
|---|---|---|
| Alertmanager pod stuck in `ContainerCreating` | The Secret `alertmanager-discord` is missing | `kubectl ... -n monitoring describe pod alertmanager-monitoring-kube-prometheus-alertmanager-0` shows `secret "alertmanager-discord" not found`: create it ([step 1](#1-create-the-discord-webhook-and-the-secret)) |
| `describe secret` shows `webhook-url: 0 bytes` (or 1 byte) | The URL didn't reach the command (empty variable, or Ctrl+V in a hidden prompt) | Delete the Secret and use `New-DiscordSecret` |
| `New-DiscordSecret`: *length 400+* | The clipboard held the code you had just pasted | Copy the URL in Discord again, then **type** `New-DiscordSecret` |
| No message, `failed_total{reason="clientError"}` > 0 | Discord rejected the URL (deleted or wrong webhook) | [Replace the URL](#replace-the-webhook-url-if-it-leaked) |
| No message, `failed_total{reason="fileReadError"}` > 0 | The file isn't mounted or the key isn't called `webhook-url` | Check the Secret's key name; re-create it |
| No message, `failed_total{reason="templateError"}` > 0 | A mistake in `discord.tmpl` | Preview it ([Change the message](#change-the-message)); CI's `amtool` job should have caught it |
| No message, all counters 0 | Not sent yet (30 s `group_wait`), the alert is silenced, or it isn't one of ours (only `IncidentLens…` alerts are sent) | Wait; check **Silences** at http://localhost:9093; check the alert name |
| ✅ RESOLVED comes minutes after the fix | `group_interval` 5 min: changes to a group are sent at most every 5 minutes | Expected |
| `amtool alert add` prints a `WARN ... new parser` line | Values with spaces must be in double quotes inside the argument (`'--annotation=summary="..."'`) | Harmless; quote as shown above |
| `kubectl create --raw ... /api/v2/alerts` → `UnsupportedMediaType` | The Kubernetes API proxy doesn't forward JSON posts that way | Use `amtool` inside the pod, as above |

## Measured

On 2026-12-05, local kind cluster:

| What | Result |
|---|---|
| Test alert → Discord | Delivered ~32 s after sending (`group_wait` 30 s) |
| Test alert resolved → ✅ in Discord | 4 min 49 s (`group_interval`) |
| Real incident: bad image tag on `orders` → 🔴 in Discord | **3 min 28 s** (pending after 62 s, firing after 180 s with `for: 2m`, sent 28 s later) |
| Fix (resume Argo CD) → pod repaired / ✅ in Discord | 3 s / ~5 min |
| Failed sends | 0 |
| Found by the drill | `IncidentLensServiceDown` fired falsely for a pod that never started, while the old pod was serving. Fixed: it now fires only when **no** pod of the service answers ([runbook](runbooks/incidentlens-service-down.md)) |
