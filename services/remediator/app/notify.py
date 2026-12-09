"""Discord: a message when a fix is proposed, and one when it is done.

Same channel and Secret as the investigator's RCA summaries (`investigator-discord`). Rules,
as in the investigator (services/investigator/app/notify.py):
- never breaks a remediation: a Discord failure only counts as a failed notification;
- never logs the URL (it is the secret; httpx error texts contain it);
- can't ping anyone (`allowed_mentions` empty);
- fits Discord's 2000-character limit.

The proposal message tells the person how to approve or reject. It never contains a token.
"""

import logging
from typing import Literal

import httpx2 as httpx
from pydantic import SecretStr

from app.metrics import DISCORD_NOTIFICATIONS

logger = logging.getLogger(__name__)

DISCORD_LIMIT = 2000
NotifyResult = Literal["sent", "failed", "disabled"]
ICONS = {"succeeded": "✅", "failed": "❌", "refused": "⛔", "dry_run": "🧪"}
WORDS = {"sync_app": "sync the Argo CD app **{t}** to Git",
         "restart_deployment": "restart the Deployment **{t}** (rolling, no downtime)"}


def _one_line(text: str, limit: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _body(lines: list[str]) -> dict:
    content = "\n".join(lines)
    if len(content) > DISCORD_LIMIT:
        content = content[: DISCORD_LIMIT - 1] + "…"
    return {"content": content, "allowed_mentions": {"parse": []}}


def describe(action: str, target: str) -> str:
    return WORDS.get(action, action + " {t}").format(t=target)


def proposal_message(r: dict, incident_title: str, mode: str) -> dict:
    rid, short = r["id"], str(r["incident_id"])[:8]
    lines = [
        f"🛠️ **Suggested fix** · `{r['target']}` · incident `{short}` · {_one_line(incident_title, 150)}",
        f"Remediation **#{rid}**: {describe(r['action'], r['target'])}",
        f"Why: {_one_line(r['reason'], 400)}",
        "Nothing happens until a person approves (valid 15 min after approval):",
        f"`./scripts/remediation/remediate.ps1 -Approve {rid} -Approver <your name>`  or  `-Reject {rid}`",
    ]
    if mode == "dry-run":
        lines.append("Mode: **dry run**: even when approved, it only checks and reports; the cluster is not changed.")
    return _body(lines)


def outcome_message(r: dict, outcome: str, summary: str) -> dict:
    return _body([
        f"{ICONS.get(outcome, '•')} **Remediation #{r['id']} {outcome.replace('_', ' ')}** · "
        f"{describe(r['action'], r['target'])} · incident `{str(r['incident_id'])[:8]}`",
        _one_line(summary, 900),
        f"Audit trail: `GET /remediations/{r['id']}`",
    ])


class DiscordNotifier:
    def __init__(self, webhook_url: SecretStr | None, http: httpx.AsyncClient) -> None:
        self._url = webhook_url
        self._http = http

    async def send(self, body: dict, what: str) -> NotifyResult:
        if self._url is None:
            DISCORD_NOTIFICATIONS.labels("disabled").inc()
            return "disabled"
        try:
            response = await self._http.post(self._url.get_secret_value(), json=body)
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            return self._failed(what, f"Discord answered HTTP {exc.response.status_code}")
        except httpx.HTTPError as exc:
            return self._failed(what, f"Discord could not be reached ({type(exc).__name__})")
        DISCORD_NOTIFICATIONS.labels("sent").inc()
        logger.info("Discord message sent: %s", what)
        return "sent"

    @staticmethod
    def _failed(what: str, why: str) -> NotifyResult:
        DISCORD_NOTIFICATIONS.labels("failed").inc()
        logger.warning("Discord message not sent (%s): %s", what, why)
        return "failed"
