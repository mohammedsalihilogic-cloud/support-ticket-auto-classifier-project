"""Optional Slack webhook notifications."""

import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request

logger = logging.getLogger(__name__)


def _post_webhook(url, text):
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        return False, "Webhook URL must use HTTPS."
    payload = json.dumps({"text": text}).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            response.read()
        return True, None
    except urllib.error.HTTPError as exc:
        logger.warning("Slack webhook returned HTTP %s.", exc.code)
        return False, f"Webhook returned HTTP {exc.code}."
    except (OSError, ValueError) as exc:
        logger.warning("Slack webhook delivery failed: %s", type(exc).__name__)
        return False, "Webhook delivery failed."


def notify_team_ticket(ticket, dashboard_url):
    if ticket.get("priority") not in ("P1", "P2"):
        return False, "Ticket priority does not require team notification."
    try:
        webhooks = json.loads(os.getenv("TEAM_NOTIFY_WEBHOOKS", "{}"))
    except ValueError:
        logger.warning("TEAM_NOTIFY_WEBHOOKS is invalid JSON.")
        return False, "Team notification configuration is invalid."
    if not isinstance(webhooks, dict):
        logger.warning("TEAM_NOTIFY_WEBHOOKS must be a JSON object.")
        return False, "Team notification configuration is invalid."
    url = webhooks.get(ticket.get("team"))
    if not isinstance(url, str) or not url:
        return False, "No webhook is configured for the assigned team."
    message = (
        f"High-priority support ticket {ticket.get('id')} · "
        f"{ticket.get('product', 'Unknown product')} · {ticket.get('priority')} · "
        f"SLA due {ticket.get('sla_due_at', 'unknown')}. "
        f"Review: {dashboard_url}"
    )
    return _post_webhook(url, message)


def notify_sla_breach(ticket, dashboard_url):
    try:
        webhooks = json.loads(os.getenv("TEAM_NOTIFY_WEBHOOKS", "{}"))
    except ValueError:
        logger.warning("TEAM_NOTIFY_WEBHOOKS is invalid JSON.")
        return False, "Team notification configuration is invalid."
    if not isinstance(webhooks, dict):
        logger.warning("TEAM_NOTIFY_WEBHOOKS must be a JSON object.")
        return False, "Team notification configuration is invalid."
    url = webhooks.get(ticket.get("team"))
    if not isinstance(url, str) or not url:
        return False, "No webhook is configured for the assigned team."
    message = (
        f"SLA breached for ticket {ticket.get('id')} · "
        f"{ticket.get('product', 'Unknown product')} · {ticket.get('priority')} · "
        f"Assigned team: {ticket.get('team')}. Review: {dashboard_url}"
    )
    return _post_webhook(url, message)


def notify_incident(cluster, dashboard_url):
    url = os.getenv("INCIDENT_NOTIFY_WEBHOOK", "")
    if not url:
        return False, "Incident webhook is not configured."
    message = (
        f"Incident Radar detected {cluster['incident_group']} · "
        f"{cluster['product']} · {cluster['ticket_count']} tickets across "
        f"{cluster['outlet_count']} outlets · {cluster['issue_signature']}. "
        f"Review: {dashboard_url}"
    )
    return _post_webhook(url, message)
