"""Optional webhook notification (Slack, Microsoft Teams, n8n or any endpoint accepting JSON).

A failing notification is logged and swallowed: it must never turn a good run into a failed one.
"""

from __future__ import annotations

import logging

import httpx

from saldeo_xero_bridge.config import NotifySettings
from saldeo_xero_bridge.sync import Outcome, RunReport

logger = logging.getLogger(__name__)
MAX_LISTED = 20


def should_notify(settings: NotifySettings, report: RunReport) -> bool:
    if not settings.webhook_url or settings.when == "never":
        return False
    if settings.when == "always":
        return True
    return report.has_failures or report.aborted is not None or bool(report.warnings)


def build_message(report: RunReport) -> dict[str, object]:
    lines = [report.summary()]
    problems = [
        e for e in report.entries if e.outcome in (Outcome.FAILED, Outcome.NEEDS_ATTENTION, Outcome.CHANGED_AFTER_SYNC)
    ]
    for entry in problems[:MAX_LISTED]:
        lines.append(f"- [{entry.company}] {entry.number}: {entry.outcome.value} - {entry.message[:200]}")
    if len(problems) > MAX_LISTED:
        lines.append(f"... and {len(problems) - MAX_LISTED} more (see 'saldeo-xero-bridge status').")
    lines.extend(f"! {warning[:200]}" for warning in report.warnings[:MAX_LISTED])
    text = "\n".join(lines)
    # "text" is understood by Slack, Teams incoming webhooks and most chat tools.
    return {"text": text, "summary": report.summary(), "exit_code": report.exit_code}


def send_notification(settings: NotifySettings, report: RunReport, client: httpx.Client | None = None) -> bool:
    if not should_notify(settings, report):
        return False
    if settings.webhook_url is None:  # pragma: no cover - guarded by should_notify
        return False
    http = client or httpx.Client(timeout=15)
    try:
        response = http.post(settings.webhook_url, json=build_message(report))
        response.raise_for_status()
    except httpx.HTTPError as exc:
        # Do not include the URL: webhook URLs usually contain a secret.
        logger.warning("Could not send the notification: %s", type(exc).__name__)
        return False
    finally:
        if client is None:
            http.close()
    return True
