"""Discord: a short RCA summary after each automatic investigation (Milestone 5.4).

Posted to the same channel as the alerts, through a Discord webhook (a secret URL: anyone who
has it can post). Rules:

- **Never breaks an investigation.** Discord being down, slow or refusing only counts as a
  failed notification (metric, log line); the report is already stored by then.
- **Never leaks the URL.** httpx puts the request URL into its error messages, and here the
  URL *is* the secret. So only the error's type and the HTTP status are logged, never its text.
- **Can't ping anyone.** `allowed_mentions` is empty: a summary that contains "@everyone"
  (evidence text from logs could) is shown as text, not as a notification to the whole server.
- **Fits Discord's limit** (2000 characters): long text is cut.
- **Sent once.** The caller (app/auto.py) sends it only after the report was stored, and never
  again for that incident.
"""

import logging
from typing import Literal

import httpx2 as httpx
from pydantic import SecretStr

from app.metrics import DISCORD_NOTIFICATIONS
from app.report import RcaReport

logger = logging.getLogger(__name__)

DISCORD_LIMIT = 2000
SUMMARY_LIMIT = 900

NotifyResult = Literal["sent", "failed", "disabled"]


def _cut(text: str, limit: int) -> str:
    text = " ".join(text.split())   # one line: no stray line breaks or blank lines
    return text if len(text) <= limit else text[: limit - 1] + "…"


def build_message(rca: RcaReport, title: str) -> dict:
    """The Discord webhook body. Plain text plus a little Markdown; no mentions possible."""
    short_id = str(rca.incident_id)[:8]
    if rca.root_cause is not None:
        root = rca.root_cause
        headline = (f"Probable root cause: **{root.cause}** ({round(root.confidence * 100)} % confidence)"
                    f" - {_cut(root.title, 120)}")
    else:
        headline = "**Inconclusive**: the evidence does not point at one cause"
    ai = {"agree": "AI second opinion agrees", "disagree": "AI second opinion disagrees",
          "llm_only": "only the AI named a cause", "rules_only": "the AI named no cause"}
    ai_note = ai.get(rca.agreement or "", "no AI second opinion")
    lines = [
        f"🔎 **Automatic RCA** · `{rca.service}` · incident `{short_id}` · {_cut(title, 150)}",
        headline,
        _cut(rca.summary, SUMMARY_LIMIT),
        f"Method `{rca.method}` · {ai_note} · advice only: a person decides what to do.",
        f"Full report: `GET /incidents/{rca.incident_id}/rca`",
    ]
    content = "\n".join(lines)
    return {"content": _cut_keep_lines(content, DISCORD_LIMIT), "allowed_mentions": {"parse": []}}


def _cut_keep_lines(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


class DiscordNotifier:
    """Posts RCA summaries. Without a URL it does nothing (result "disabled")."""

    def __init__(self, webhook_url: SecretStr | None, http: httpx.AsyncClient) -> None:
        self._url = webhook_url
        self._http = http

    @property
    def enabled(self) -> bool:
        return self._url is not None

    async def send(self, rca: RcaReport, title: str) -> NotifyResult:
        if self._url is None:
            DISCORD_NOTIFICATIONS.labels("disabled").inc()
            return "disabled"
        try:
            response = await self._http.post(self._url.get_secret_value(), json=build_message(rca, title))
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            # Not the exception text: it contains the URL.
            self._failed(rca, f"Discord answered HTTP {exc.response.status_code}")
            return "failed"
        except httpx.HTTPError as exc:
            self._failed(rca, f"Discord could not be reached ({type(exc).__name__})")
            return "failed"
        DISCORD_NOTIFICATIONS.labels("sent").inc()
        logger.info("RCA for incident %s posted to Discord", rca.incident_id,
                    extra={"incident_id": str(rca.incident_id)})
        return "sent"

    @staticmethod
    def _failed(rca: RcaReport, why: str) -> None:
        DISCORD_NOTIFICATIONS.labels("failed").inc()
        logger.warning("Discord message for incident %s not sent: %s (the report is stored)",
                       rca.incident_id, why, extra={"incident_id": str(rca.incident_id)})
