"""Scheduled SLA monitoring and related notifications."""

import logging
import os
import smtplib
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from apscheduler.schedulers.background import BackgroundScheduler
from pymongo.errors import PyMongoError

from integrations import email_configured, send_email
from services.notify import notify_sla_breach

logger = logging.getLogger(__name__)
_scheduler_lock = threading.Lock()


def _parse_datetime(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


def check_sla_watchdog(collection, sla_minutes, dashboard_url, now=None):
    now = now or datetime.now(timezone.utc)
    latest_warning_deadline = now + timedelta(
        minutes=max(sla_minutes.values()) * 0.2
    )
    tickets = collection.find(
        {
            "status": {"$nin": ["REPLIED", "RESOLVED"]},
            "sla_due_at": {
                "$exists": True,
                "$ne": None,
                "$lte": latest_warning_deadline.isoformat(),
            },
        },
        {"_id": 0},
    )
    for ticket in tickets:
        priority = ticket.get("priority")
        due_at = ticket.get("sla_due_at")
        if priority not in sla_minutes or not isinstance(due_at, str):
            continue
        try:
            due = _parse_datetime(due_at)
        except ValueError:
            logger.warning("Ignoring invalid SLA timestamp for ticket %s.", ticket.get("id"))
            continue

        remaining = due - now
        warning_window = timedelta(minutes=sla_minutes[priority] * 0.2)
        if remaining > warning_window and remaining.total_seconds() > 0:
            continue
        breached = remaining.total_seconds() <= 0
        if breached and ticket.get("sla_breached"):
            continue
        if not breached and ticket.get("sla_warning"):
            continue

        updates = {
            "flagged": True,
            "sla_warning": True,
            "sla_warning_at": now.isoformat(),
        }
        query = {
            "id": ticket["id"],
            "status": {"$nin": ["REPLIED", "RESOLVED"]},
        }
        if breached:
            updates.update({
                "sla_breached": True,
                "sla_breached_at": now.isoformat(),
            })
            query["sla_breached"] = {"$ne": True}
            if priority == "P2" and ticket.get("business_blocking") and not ticket.get("sla_escalated"):
                updates.update({"priority": "P1", "sla_escalated": True})
        else:
            query["sla_warning"] = {"$ne": True}

        try:
            result = collection.update_one(query, {"$set": updates})
        except PyMongoError as exc:
            logger.error("Could not update SLA state for ticket %s: %s", ticket["id"], exc)
            continue
        if result.matched_count == 0:
            continue

        ticket.update(updates)
        if breached:
            try:
                claim = collection.update_one(
                    {
                        "id": ticket["id"],
                        "sla_notification_attempted": {"$ne": True},
                    },
                    {"$set": {"sla_notification_attempted": True}},
                )
                if claim.matched_count:
                    sent, error = notify_sla_breach(ticket, dashboard_url)
                    delivery_status = {
                        "sla_notification_status": "sent" if sent else "failed",
                    }
                    if error:
                        delivery_status["sla_notification_error"] = error
                    collection.update_one(
                        {"id": ticket["id"]}, {"$set": delivery_status}
                    )
            except PyMongoError as exc:
                logger.error("Could not save SLA notification state for %s: %s", ticket["id"], exc)


def _run_sla_watchdog(collection_factory, sla_minutes, dashboard_url):
    try:
        collection = collection_factory()
        check_sla_watchdog(collection, sla_minutes, dashboard_url)
    except (PyMongoError, RuntimeError) as exc:
        logger.error("SLA watchdog could not access tickets: %s", exc)


def generate_daily_digest(
    tickets_collection,
    digest_collection,
    timezone_name="Asia/Singapore",
    now=None,
):
    try:
        local_now = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo(timezone_name))
    except ZoneInfoNotFoundError as exc:
        raise RuntimeError(f"Unknown TZ_NAME: {timezone_name}") from exc
    day = (local_now.date() - timedelta(days=1)).isoformat()
    local_start = datetime.combine(local_now.date() - timedelta(days=1), datetime.min.time())
    local_end = datetime.combine(local_now.date(), datetime.min.time())
    start = local_start.replace(tzinfo=local_now.tzinfo).astimezone(timezone.utc)
    end = local_end.replace(tzinfo=local_now.tzinfo).astimezone(timezone.utc)
    tickets = list(tickets_collection.find(
        {"created_at": {"$gte": start.isoformat(), "$lt": end.isoformat()}},
        {"_id": 0},
    ))
    digest = {
        "day": day,
        "generated_at": (now or datetime.now(timezone.utc)).isoformat(),
        "summary": {
            "tickets": len(tickets),
            "open_tickets": sum(
                ticket.get("status") not in ("REPLIED", "RESOLVED") for ticket in tickets
            ),
            "p1_tickets": sum(ticket.get("priority") == "P1" for ticket in tickets),
            "sla_breaches": sum(bool(ticket.get("sla_breached")) for ticket in tickets),
            "auto_replies": sum(bool(ticket.get("auto_replied")) for ticket in tickets),
            "auto_resolutions": sum(bool(ticket.get("auto_resolved")) for ticket in tickets),
        },
    }
    digest_collection.update_one(
        {"day": day},
        {"$setOnInsert": digest},
        upsert=True,
    )
    saved = digest_collection.find_one({"day": day}, {"_id": 0}) or digest

    recipient = os.getenv("DIGEST_EMAIL")
    if recipient and email_configured():
        try:
            claim = digest_collection.update_one(
                {"day": day, "email_attempted": {"$ne": True}},
                {"$set": {
                    "email_attempted": True,
                    "email_attempted_at": datetime.now(timezone.utc).isoformat(),
                }},
            )
            if claim.matched_count:
                summary = saved["summary"]
                body = "\n".join(
                    f"{label.replace('_', ' ').title()}: {value}"
                    for label, value in summary.items()
                )
                try:
                    sent = send_email(recipient, f"TriageIQ daily digest — {day}", body)
                    delivery = {"email_status": "sent" if sent else "failed"}
                except (OSError, ValueError, smtplib.SMTPException) as exc:
                    logger.warning("Daily digest email failed: %s", type(exc).__name__)
                    delivery = {"email_status": "failed"}
                digest_collection.update_one({"day": day}, {"$set": delivery})
                saved.update(delivery)
        except PyMongoError as exc:
            logger.error("Could not save daily digest email state: %s", exc)
    return saved


def _run_daily_digest(
    tickets_collection_factory,
    digest_collection_factory,
    timezone_name,
):
    try:
        generate_daily_digest(
            tickets_collection_factory(),
            digest_collection_factory(),
            timezone_name,
        )
    except (PyMongoError, RuntimeError) as exc:
        logger.error("Daily digest could not be generated: %s", exc)


def start_scheduler(
    app,
    collection_factory,
    sla_minutes,
    dashboard_url,
    digest_collection_factory=None,
):
    if app.config.get("TESTING"):
        return
    with _scheduler_lock:
        if app.extensions.get("triage_scheduler"):
            return
        timezone_name = os.getenv("TZ_NAME", "Asia/Singapore")
        try:
            scheduler_timezone = ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError as exc:
            raise RuntimeError(f"Unknown TZ_NAME: {timezone_name}") from exc
        scheduler = BackgroundScheduler(timezone=scheduler_timezone)
        scheduler.add_job(
            _run_sla_watchdog,
            "interval",
            minutes=1,
            args=[collection_factory, sla_minutes, dashboard_url],
            id="sla-watchdog",
            replace_existing=True,
            max_instances=1,
        )
        if digest_collection_factory:
            scheduler.add_job(
                _run_daily_digest,
                "cron",
                hour=9,
                minute=0,
                timezone=scheduler_timezone,
                args=[collection_factory, digest_collection_factory, timezone_name],
                id="daily-digest",
                replace_existing=True,
                max_instances=1,
            )
        scheduler.start()
        app.extensions["triage_scheduler"] = scheduler
