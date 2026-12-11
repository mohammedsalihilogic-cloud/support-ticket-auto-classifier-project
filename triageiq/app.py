import hashlib
import hmac
import json
import os
import re
import secrets
import time
import unicodedata
import uuid
from concurrent.futures import ThreadPoolExecutor
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr
from functools import wraps
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv
from flask import Flask, jsonify, redirect, render_template, request, session, url_for
from pymongo import DESCENDING, MongoClient, ReturnDocument
from pymongo.errors import DuplicateKeyError, PyMongoError

from ai.providers import get_ai_provider
from integrations import (
    deliver_customer_reply,
    delivery_channels,
    notify_agents,
    valid_twilio_signature,
)
from jobs import start_scheduler
from services.notify import notify_incident, notify_team_ticket

load_dotenv(Path(__file__).parent / ".env.local")
load_dotenv(Path(__file__).parent / ".env")

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY") or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.getenv("FLASK_ENV") == "production",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
)


@app.before_request
def ensure_background_scheduler():
    base_url = os.getenv("PUBLIC_BASE_URL", request.url_root.rstrip("/"))
    start_scheduler(
        app,
        get_tickets_collection,
        SLA_MINUTES,
        f"{base_url}/dashboard",
        get_daily_digests_collection,
    )

PRODUCTS = [
    "Restaurant POS",
    "AI POS / Retail POS",
    "ERP / CRM / CMS",
    "Mobile or Web App",
    "Networking",
    "CCTV",
    "Other",
]
CATEGORIES = [
    "Software Bug",
    "Hardware Fault",
    "Connectivity",
    "Payments",
    "How-to",
    "Billing",
    "Feature Request",
    "Access and Licence",
    "Other",
]
TEAMS = [
    "POS Support",
    "Hardware and Field",
    "Network and Security",
    "App Development",
    "Accounts",
    "Sales and Product",
]
PRIORITIES = ["P1", "P2", "P3", "P4"]
STATUSES = ["NEW", "TRIAGED", "REPLIED", "RESOLVED"]
IMPACTS = ["high", "medium", "low"]
SCOPES = ["single_user", "single_outlet", "multiple_outlets"]
PRIORITY_MATRIX = {
    "high": {"high": "P1", "medium": "P2", "low": "P3"},
    "medium": {"high": "P2", "medium": "P3", "low": "P4"},
    "low": {"high": "P3", "medium": "P4", "low": "P4"},
}
SLA_MINUTES = {"P1": 15, "P2": 60, "P3": 240, "P4": 480}
RATE_LIMIT = 10
RATE_WINDOW_SECONDS = 60
RATE_LIMITS = {}
triage_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="ticket-triage")
_mongo_client = None
_mongo_indexes_ready = False


def ensure_mongo_indexes(database):
    global _mongo_indexes_ready
    if _mongo_indexes_ready:
        return
    database["tickets"].create_index("id", unique=True)
    database["tickets"].create_index([("created_at", DESCENDING)])
    database["tickets"].create_index([("status", 1), ("priority", 1), ("created_at", DESCENDING)])
    database["tickets"].create_index([("status", 1), ("sla_due_at", 1)])
    database["tickets"].create_index(
        [("outlet", 1), ("issue_signature", 1), ("created_at", DESCENDING), ("status", 1)]
    )
    database["tickets"].create_index("incident_group")
    database["tickets"].create_index("agent_reviewed_at")
    database["rate_limits"].create_index("expires_at", expireAfterSeconds=0)
    database["daily_digests"].create_index("day", unique=True)
    _mongo_indexes_ready = True


def get_mongodb_database():
    global _mongo_client
    mongo_uri = os.getenv("MONGODB_URI")
    if not mongo_uri:
        raise RuntimeError("MONGODB_URI is not configured.")
    if _mongo_client is None:
        _mongo_client = MongoClient(mongo_uri, serverSelectionTimeoutMS=5000)
        _mongo_client.admin.command("ping")
    database = os.getenv("MONGODB_DATABASE", "triageiq")
    database = _mongo_client[database]
    ensure_mongo_indexes(database)
    return database


def get_tickets_collection():
    return get_mongodb_database()["tickets"]


def get_daily_digests_collection():
    return get_mongodb_database()["daily_digests"]


def rate_limit_exceeded(ip_address, now=None):
    now = now or datetime.now(timezone.utc)
    timestamp = now.timestamp()
    if os.getenv("MONGODB_RATE_LIMIT_ENABLED", "false").lower() == "true":
        bucket = int(timestamp // RATE_WINDOW_SECONDS)
        key = hashlib.sha256(ip_address.encode("utf-8")).hexdigest() + f":{bucket}"
        expires_at = datetime.fromtimestamp(
            (bucket + 1) * RATE_WINDOW_SECONDS, timezone.utc
        ) + timedelta(seconds=RATE_WINDOW_SECONDS)
        collection = get_mongodb_database()["rate_limits"]
        try:
            result = collection.find_one_and_update(
                {"_id": key},
                {
                    "$inc": {"count": 1},
                    "$setOnInsert": {"expires_at": expires_at},
                },
                upsert=True,
                return_document=ReturnDocument.AFTER,
            )
        except DuplicateKeyError:
            result = collection.find_one_and_update(
                {"_id": key},
                {"$inc": {"count": 1}},
                return_document=ReturnDocument.AFTER,
            )
        return result["count"] > RATE_LIMIT

    count, started_at = RATE_LIMITS.get(ip_address, (0, timestamp))
    if timestamp - started_at >= RATE_WINDOW_SECONDS:
        count, started_at = 0, timestamp
    count += 1
    RATE_LIMITS[ip_address] = (count, started_at)
    return count > RATE_LIMIT


def sanitize_text(value):
    value = unicodedata.normalize("NFC", value)
    value = "".join(char for char in value if char in "\t\n\r" or unicodedata.category(char) != "Cc")
    return " ".join(value.split())


def validate_ticket_form(body):
    errors = {}
    if not isinstance(body, dict):
        return None, {"form": ["A JSON object is required."]}

    name = body.get("client_name", "")
    email = body.get("client_email", "")
    phone = body.get("client_phone", "")
    whatsapp_opt_in = body.get("whatsapp_opt_in", False)
    outlet = body.get("outlet", "")
    message = body.get("message", "")
    honeypot = body.get("_hp", "")
    fields = {
        "client_name": name,
        "client_email": email,
        "client_phone": phone,
        "outlet": outlet,
        "message": message,
        "_hp": honeypot,
    }
    for key, value in fields.items():
        if not isinstance(value, str):
            errors[key] = ["Must be text."]
    if not isinstance(whatsapp_opt_in, bool):
        errors["whatsapp_opt_in"] = ["Must be true or false."]
    if errors:
        return None, errors

    name = sanitize_text(name)
    email = sanitize_text(email).lower()
    phone = sanitize_text(phone).replace(" ", "")
    outlet = sanitize_text(outlet)
    message = sanitize_text(message)
    if not name:
        errors["client_name"] = ["Name is required."]
    elif len(name) > 120:
        errors["client_name"] = ["Name must be 120 characters or fewer."]
    parsed_email = parseaddr(email)[1]
    if (
        len(email) > 254
        or parsed_email != email
        or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email)
    ):
        errors["client_email"] = ["Enter a valid email address."]
    if phone and not re.fullmatch(r"\+[1-9]\d{7,14}", phone):
        errors["client_phone"] = ["Enter a phone number in international format, such as +14155550123."]
    if whatsapp_opt_in and not phone:
        errors["client_phone"] = ["Add a phone number to receive WhatsApp updates."]
    if len(outlet) > 200:
        errors["outlet"] = ["Outlet must be 200 characters or fewer."]
    if len(message) < 5:
        errors["message"] = ["Describe your issue in at least 5 characters."]
    elif len(message) > 2000:
        errors["message"] = ["Message must be 2000 characters or fewer."]
    if len(honeypot) > 0:
        return {"honeypot": True}, {}
    if errors:
        return None, errors
    return {
        "client_name": name,
        "client_email": email,
        "client_phone": phone,
        "whatsapp_opt_in": whatsapp_opt_in,
        "outlet": outlet,
        "message": message,
    }, {}


def fallback_triage():
    return {
        "language": "en",
        "product": "Other",
        "category": "Other",
        "impact": "medium",
        "urgency": "medium",
        "scope": "single_outlet",
        "business_blocking": False,
        "workaround_available": False,
        "issue_signature": "unclassified",
        "team": "POS Support",
        "confidence": 0,
        "suspicious_input": False,
        "kb_article_ids": [],
        "sentiment": "neutral",
        "needs_human_now": True,
        "reason": "AI triage unavailable; sent for manual review.",
        "suggested_reply": (
            "Thank you for contacting support. We have received your "
            "request and a support agent will review it shortly."
        ),
    }


def valid_triage(data):
    if not isinstance(data, dict):
        return False
    required_strings = {
        "language": 2,
        "issue_signature": 80,
        "reason": 400,
        "suggested_reply": 2000,
    }
    for key, limit in required_strings.items():
        if not isinstance(data.get(key), str) or not data[key] or len(data[key]) > limit:
            return False
    article_ids = data.get("kb_article_ids")
    if (
        not isinstance(article_ids, list)
        or len(article_ids) > 3
        or not all(isinstance(article_id, str) for article_id in article_ids)
        or len(article_ids) != len(set(article_ids))
    ):
        return False
    return (
        data["product"] in PRODUCTS
        and data["category"] in CATEGORIES
        and data["team"] in TEAMS
        and data["impact"] in IMPACTS
        and data["urgency"] in IMPACTS
        and data["scope"] in SCOPES
        and all(
            isinstance(data.get(key), bool)
            for key in (
                "business_blocking",
                "workaround_available",
                "suspicious_input",
                "needs_human_now",
            )
        )
        and data["sentiment"] in ("angry", "neutral", "positive")
        and isinstance(data.get("confidence"), (int, float))
        and 0 <= data["confidence"] <= 1
        and re.fullmatch(r"[a-z0-9-]{3,80}", data["issue_signature"]) is not None
    )


def load_knowledge_base():
    kb_path = Path(__file__).parent / "data" / "kb.json"
    return json.loads(kb_path.read_text(encoding="utf-8"))


def retrieve_kb_articles(message, knowledge_base, limit=3):
    stopwords = {
        "a", "an", "and", "are", "as", "at", "for", "from", "how", "i", "in",
        "is", "it", "my", "of", "on", "or", "the", "to", "we", "with", "you",
    }

    def tokens(value):
        return {
            token for token in re.findall(r"[^\W_]+", value.casefold(), flags=re.UNICODE)
            if token not in stopwords and len(token) > 1
        }

    message_tokens = tokens(message)
    scored_articles = []
    for index, article in enumerate(knowledge_base):
        title_score = len(message_tokens & tokens(article.get("title", "")))
        product_terms = " ".join(article.get("product", []))
        product_score = len(message_tokens & tokens(product_terms))
        category_score = len(message_tokens & tokens(article.get("category", "")))
        steps_score = len(message_tokens & tokens(article.get("steps", "")))
        score = title_score * 4 + product_score * 3 + category_score * 3 + steps_score
        scored_articles.append((score, index, article))

    ranked = sorted(scored_articles, key=lambda item: (-item[0], item[1]))
    if ranked and ranked[0][0] == 0:
        return knowledge_base[:limit]
    return [article for _, _, article in ranked[:limit]]


def triage_ticket(message):
    knowledge_base = load_knowledge_base()
    selected_articles = retrieve_kb_articles(message, knowledge_base)
    result = get_ai_provider(PRODUCTS, CATEGORIES, TEAMS).triage(message, selected_articles)
    if not valid_triage(result):
        raise ValueError("AI response did not match the ticket triage fields.")
    selected_ids = {article["id"] for article in selected_articles}
    if any(article_id not in selected_ids for article_id in result["kb_article_ids"]):
        raise ValueError("AI response referenced a knowledge article outside the supplied context.")
    article_by_id = {article["id"]: article for article in selected_articles}
    result["matched_kb_articles"] = [
        {
            "id": article_id,
            "title": article_by_id[article_id]["title"],
            "steps": article_by_id[article_id]["steps"],
        }
        for article_id in result["kb_article_ids"]
    ]
    return result


def in_meal_rush(submitted_at):
    windows = os.getenv("MEAL_RUSH_WINDOWS", "11:30-14:00,17:30-21:30")
    timezone_name = os.getenv("TZ_NAME", "Asia/Singapore")
    try:
        local_time = submitted_at.astimezone(ZoneInfo(timezone_name)).time()
    except ZoneInfoNotFoundError as exc:
        raise RuntimeError(f"Unknown TZ_NAME: {timezone_name}") from exc
    for window in windows.split(","):
        try:
            start_text, end_text = window.strip().split("-", 1)
            start = datetime.strptime(start_text, "%H:%M").time()
            end = datetime.strptime(end_text, "%H:%M").time()
        except ValueError:
            app.logger.warning("Ignoring invalid meal-rush window: %s", window)
            continue
        if start <= local_time <= end:
            return True
    return False


def compute_priority(triage, submitted_at):
    priority = PRIORITY_MATRIX[triage["impact"]][triage["urgency"]]
    rank = {"P1": 1, "P2": 2, "P3": 3, "P4": 4}
    if triage["scope"] == "multiple_outlets" and triage["business_blocking"]:
        priority = f"P{max(1, rank[priority] - 1)}"
    if (
        triage["product"] in ("Restaurant POS", "AI POS / Retail POS")
        and triage["business_blocking"]
        and in_meal_rush(submitted_at)
    ):
        priority = f"P{max(1, rank[priority] - 1)}"
    if triage["workaround_available"]:
        priority = f"P{min(4, rank[priority] + 1)}"
    return priority


def require_agent(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("agent_authenticated"):
            return jsonify({"error": "Agent sign-in required."}), 401
        return view(*args, **kwargs)
    return wrapped


def serialize_ticket(ticket):
    ticket.pop("_id", None)
    created_at = ticket.get("created_at")
    if isinstance(created_at, datetime):
        ticket["created_at"] = created_at.isoformat()
    return ticket


REVIEW_FIELDS = ("reply", "team", "priority", "product", "category")


def build_agent_review(ticket, fields, reviewed_at):
    predictions = ticket.get("ai_predictions", {})
    values = {
        "reply": ticket.get("final_reply") or ticket.get("suggested_reply"),
        "team": ticket.get("team"),
        "priority": ticket.get("priority"),
        "product": ticket.get("product"),
        "category": ticket.get("category"),
    }
    reviews = {}
    overrides = []
    for field in fields:
        if field not in predictions:
            continue
        original = predictions[field]
        current = values[field]
        changed = original != current
        reviews[f"agent_review.{field}"] = {
            "value": current,
            "was_overridden": changed,
            "reviewed_at": reviewed_at,
        }
        if changed:
            overrides.append({
                "field": field,
                "original": original,
                "value": current,
                "changed_at": reviewed_at,
            })
    return reviews, overrides


def get_incident_clusters(collection):
    since = datetime.now(timezone.utc) - timedelta(hours=2)
    tickets = collection.find(
        {
            "created_at": {"$gte": since.isoformat()},
            "status": {"$in": ["TRIAGED", "REPLIED", "RESOLVED"]},
            "issue_signature": {"$exists": True, "$ne": None},
            "duplicate_of": {"$exists": False},
        },
        {"_id": 0},
    )
    groups = defaultdict(list)
    for ticket in tickets:
        if (
            ticket.get("product")
            and ticket.get("issue_signature")
            and not ticket.get("duplicate_of")
        ):
            groups[(ticket["product"], ticket["issue_signature"])].append(ticket)

    clusters = []
    for (product, signature), entries in groups.items():
        outlets = {entry.get("outlet") or entry.get("client_email") or entry["id"] for entry in entries}
        if len(entries) < 3 or len(outlets) < 3:
            continue
        incident_group = "INC-" + hashlib.sha256(
            f"{product}::{signature}".encode("utf-8")
        ).hexdigest()[:8].upper()
        collection.update_many(
            {"id": {"$in": [entry["id"] for entry in entries]}, "incident_group": None},
            {"$set": {"incident_group": incident_group}},
        )
        clusters.append({
            "product": product if product in PRODUCTS else "Other",
            "issue_signature": signature,
            "ticket_count": len(entries),
            "outlet_count": len(outlets),
            "incident_group": incident_group,
            "anchor_ticket_id": min(entry["id"] for entry in entries),
            "latest_at": max(entry["created_at"] for entry in entries),
        })
    return clusters


def find_duplicate_ticket(collection, ticket, triage, submitted_at):
    outlet = ticket.get("outlet", "").strip()
    if not outlet or outlet.casefold() == "whatsapp":
        return None
    existing = collection.find_one(
        {
            "id": {"$ne": ticket["id"]},
            "outlet": outlet,
            "issue_signature": triage["issue_signature"],
            "created_at": {
                "$gte": (submitted_at - timedelta(hours=24)).isoformat()
            },
            "status": {"$in": ["NEW", "TRIAGED", "REPLIED"]},
            "duplicate_of": {"$exists": False},
        },
        {"_id": 0, "id": 1},
    )
    return existing.get("id") if existing else None


@app.get("/")
def home():
    return render_template("index.html")


@app.get("/dashboard/login")
def login_page():
    if session.get("agent_authenticated"):
        return redirect(url_for("dashboard"))
    return render_template("login.html")


@app.get("/dashboard")
def dashboard():
    if not session.get("agent_authenticated"):
        return redirect(url_for("login_page"))
    return render_template("dashboard.html")


@app.post("/api/auth/login")
def login():
    body = request.get_json(silent=True) or {}
    passcode = body.get("passcode")
    expected = os.getenv("DASHBOARD_PASSCODE", "demo1234")
    if not isinstance(passcode, str) or not hmac.compare_digest(passcode, expected):
        return jsonify({"error": "Incorrect passcode."}), 401
    session.clear()
    session["agent_authenticated"] = True
    session.permanent = True
    return jsonify({"ok": True})


@app.delete("/api/auth/login")
def logout():
    session.clear()
    return jsonify({"ok": True})


@app.post("/api/tickets")
def create_ticket():
    ip_address = request.remote_addr or "unknown"
    try:
        is_rate_limited = rate_limit_exceeded(ip_address)
    except (PyMongoError, RuntimeError) as exc:
        app.logger.error("Could not check the ticket rate limit: %s", exc)
        return jsonify({"error": "Ticket intake is temporarily unavailable."}), 503
    if is_rate_limited:
        return jsonify({"error": "Too many requests. Try again in a minute."}), 429

    body = request.get_json(silent=True)
    form, errors = validate_ticket_form(body)
    if errors:
        return jsonify({"error": "Please check the form.", "issues": errors}), 422
    if form.get("honeypot"):
        return jsonify({"id": "bot-detected"}), 200

    base_url = os.getenv("PUBLIC_BASE_URL", request.url_root.rstrip("/"))
    ticket, status = process_ticket(form, "web", f"{base_url}/dashboard")
    if status != 201:
        return jsonify(ticket), status
    return jsonify({key: ticket.get(key) for key in (
        "id", "status", "priority", "product", "category", "team",
        "sla_due_at", "confidence", "flagged", "auto_resolved",
        "auto_replied", "ai_triage_available", "triage_attempts",
    )}), 201


def process_ticket(form, source_channel, dashboard_url):
    submitted_at = datetime.now(timezone.utc)
    ticket = {
        "id": str(uuid.uuid4()),
        **form,
        "source_channel": source_channel,
        "status": "NEW",
        "flagged": False,
        "priority": None,
        "product": None,
        "category": None,
        "team": None,
        "sla_due_at": None,
        "confidence": None,
        "auto_resolved": False,
        "auto_replied": False,
        "ai_triage_available": None,
        "triage_attempts": 0,
        "created_at": submitted_at.isoformat(),
    }
    try:
        collection = get_tickets_collection()
        collection.insert_one(ticket.copy())
    except (PyMongoError, RuntimeError) as exc:
        app.logger.error("Could not save ticket: %s", exc)
        return {"error": "Could not save the ticket. Check the MongoDB Atlas connection."}, 503

    try:
        triage_executor.submit(
            run_ticket_triage,
            ticket.copy(),
            submitted_at,
            source_channel,
            dashboard_url,
        )
    except RuntimeError as exc:
        app.logger.error("Could not schedule ticket triage for %s: %s", ticket["id"], exc)
        triage = fallback_triage()
        priority = compute_priority(triage, submitted_at)
        ticket.update({
            **triage,
            "priority": priority,
            "flagged": True,
            "status": "TRIAGED",
            "sla_due_at": (submitted_at + timedelta(minutes=SLA_MINUTES[priority])).isoformat(),
            "ai_triage_available": False,
        })
        try:
            collection.update_one({"id": ticket["id"]}, {"$set": ticket})
        except PyMongoError as update_error:
            app.logger.error(
                "Could not save fallback triage for %s: %s", ticket["id"], update_error
            )
    return ticket, 201


def notify_team_once(collection, ticket, dashboard_url):
    if ticket.get("priority") not in ("P1", "P2"):
        return
    try:
        claim = collection.update_one(
            {
                "id": ticket["id"],
                "team_notification_attempted": {"$ne": True},
            },
            {"$set": {
                "team_notification_attempted": True,
                "team_notification_attempted_at": datetime.now(timezone.utc).isoformat(),
            }},
        )
        if not claim.matched_count:
            return
        sent, error = notify_team_ticket(ticket, dashboard_url)
        status = {"team_notification_status": "sent" if sent else "failed"}
        if sent:
            status["team_notification_sent_at"] = datetime.now(timezone.utc).isoformat()
        if error:
            status["team_notification_error"] = error
        collection.update_one({"id": ticket["id"]}, {"$set": status})
    except PyMongoError as exc:
        app.logger.error("Could not save team notification state for %s: %s", ticket["id"], exc)


def notify_incident_once(collection, cluster, dashboard_url):
    try:
        claim = collection.update_one(
            {
                "id": cluster["anchor_ticket_id"],
                "incident_group": cluster["incident_group"],
                "incident_alerted": {"$ne": True},
            },
            {"$set": {
                "incident_alerted": True,
                "incident_alert_attempted_at": datetime.now(timezone.utc).isoformat(),
            }},
        )
        if not claim.matched_count:
            return
        sent, error = notify_incident(cluster, dashboard_url)
        status = {"incident_alert_status": "sent" if sent else "failed"}
        if sent:
            status["incident_alert_sent_at"] = datetime.now(timezone.utc).isoformat()
        if error:
            status["incident_alert_error"] = error
        collection.update_one(
            {
                "id": cluster["anchor_ticket_id"],
                "incident_group": cluster["incident_group"],
                "incident_alerted": True,
            },
            {"$set": status},
        )
    except PyMongoError as exc:
        app.logger.error(
            "Could not save incident alert state for %s: %s",
            cluster["incident_group"],
            exc,
        )


def run_ticket_triage(ticket, submitted_at, source_channel, dashboard_url):
    ticket_id = ticket["id"]
    try:
        collection = get_tickets_collection()
    except (PyMongoError, RuntimeError) as exc:
        app.logger.error("Could not start triage for %s: %s", ticket_id, exc)
        return

    triage = None
    used_fallback = False
    attempts = 0
    for attempts in range(1, 4):
        try:
            collection.update_one(
                {"id": ticket_id}, {"$set": {"triage_attempts": attempts}}
            )
        except PyMongoError as exc:
            app.logger.warning(
                "Could not update triage attempt count for %s: %s", ticket_id, exc
            )
        try:
            triage = triage_ticket(ticket["message"])
            if not valid_triage(triage):
                raise ValueError("AI response did not match the ticket triage fields.")
            break
        except (OSError, KeyError, RuntimeError, TypeError, ValueError) as exc:
            app.logger.warning(
                "AI triage attempt %d/3 failed for ticket %s: %s",
                attempts,
                ticket_id,
                exc,
            )
            if attempts == 3:
                triage = fallback_triage()
                used_fallback = True
            else:
                time.sleep(2 ** (attempts - 1))

    if triage is None:
        triage = fallback_triage()
        used_fallback = True
    if not used_fallback:
        try:
            duplicate_id = find_duplicate_ticket(collection, ticket, triage, submitted_at)
            if duplicate_id:
                ticket["duplicate_of"] = duplicate_id
        except PyMongoError as exc:
            app.logger.warning("Duplicate check failed for %s: %s", ticket_id, exc)
    priority = compute_priority(triage, submitted_at)
    ticket.update({
        **triage,
        "priority": priority,
        "flagged": triage["suspicious_input"] or triage["needs_human_now"] or used_fallback,
        "status": "TRIAGED",
        "sla_due_at": (submitted_at + timedelta(minutes=SLA_MINUTES[priority])).isoformat(),
        "auto_resolved": False,
        "auto_replied": False,
        "ai_triage_available": not used_fallback,
        "triage_attempts": attempts,
        "ai_predictions": {
            "reply": triage["suggested_reply"],
            "team": triage["team"],
            "priority": priority,
            "product": triage["product"],
            "category": triage["category"],
        },
    })

    try:
        auto_reply_threshold = float(os.getenv("AUTO_REPLY_MIN_CONFIDENCE", "0.85"))
    except ValueError:
        auto_reply_threshold = 0.85
    auto_reply_threshold = max(0.0, min(1.0, auto_reply_threshold))
    auto_reply_enabled = os.getenv("AUTO_REPLY_ENABLED", "false").lower() == "true"
    can_auto_reply = (
        auto_reply_enabled
        and not ticket["flagged"]
        and not triage["suspicious_input"]
        and bool(triage["kb_article_ids"])
        and triage["confidence"] >= auto_reply_threshold
        and priority in ("P3", "P4")
        and triage["sentiment"] != "angry"
        and bool(triage["suggested_reply"].strip())
    )
    if can_auto_reply:
        channels, delivery_error = deliver_customer_reply(
            ticket,
            f"Support ticket {ticket['id']} update",
            triage["suggested_reply"],
        )
        ticket["reply_delivery_channels"] = channels
        ticket["reply_delivery_error"] = delivery_error
        if channels:
            ticket.update({
                "status": "REPLIED",
                "auto_replied": True,
                "final_reply": triage["suggested_reply"],
                "reply_sent_at": datetime.now(timezone.utc).isoformat(),
            })

    auto_categories = {
        value.strip() for value in os.getenv(
            "AUTO_RESOLVE_CATEGORIES", "How-to,Access and Licence"
        ).split(",") if value.strip()
    }
    try:
        threshold = float(os.getenv("AUTO_RESOLVE_CONFIDENCE", "0.92"))
    except ValueError:
        threshold = 0.92
    can_auto_resolve = (
        not auto_reply_enabled
        and os.getenv("AUTO_RESOLVE_ENABLED", "false").lower() == "true"
        and not used_fallback
        and not triage["suspicious_input"]
        and triage["confidence"] >= max(0.0, min(1.0, threshold))
        and triage["category"] in auto_categories
        and triage["scope"] == "single_user"
        and not triage["business_blocking"]
        and triage["workaround_available"]
        and bool(triage["suggested_reply"].strip())
    )
    if can_auto_resolve:
        delivered, delivery_error = deliver_customer_reply(
            ticket,
            f"Support ticket {ticket['id']} update",
            triage["suggested_reply"],
        )
        if delivered:
            ticket.update({
                "status": "RESOLVED",
                "auto_resolved": True,
                "final_reply": triage["suggested_reply"],
                "reply_delivery_channels": delivered,
                "reply_sent_at": datetime.now(timezone.utc).isoformat(),
            })
        if delivery_error:
            ticket["reply_delivery_error"] = delivery_error

    try:
        collection.update_one({"id": ticket["id"]}, {"$set": ticket})
    except PyMongoError as exc:
        app.logger.error("Could not save ticket triage for %s: %s", ticket_id, exc)
        return

    notify_team_once(collection, ticket, dashboard_url)
    try:
        clusters = get_incident_clusters(collection)
        for cluster in clusters:
            notify_incident_once(collection, cluster, dashboard_url)
    except PyMongoError as exc:
        app.logger.warning("Incident Radar could not be updated: %s", exc)

    if source_channel == "whatsapp" and not ticket["auto_resolved"] and not ticket["auto_replied"]:
        delivery_channels(
            ticket,
            f"Support ticket {ticket['id']} received",
            f"Thanks, we received your support request. Reference: {ticket['id']}. "
            f"Priority: {ticket['priority']}. A support agent will review it.",
        )
    if not ticket["auto_resolved"] and not ticket["auto_replied"]:
        notify_agents(ticket, dashboard_url)


@app.post("/webhooks/whatsapp")
def whatsapp_webhook():
    public_url = os.getenv("PUBLIC_BASE_URL", request.url_root.rstrip("/")) + "/webhooks/whatsapp"
    if not valid_twilio_signature(
        public_url, request.form.to_dict(), request.headers.get("X-Twilio-Signature", "")
    ):
        return "Invalid signature", 403
    sender = request.form.get("From", "")
    message = sanitize_text(request.form.get("Body", ""))
    if (
        not sender.startswith("whatsapp:+")
        or len(message) < 5
        or message.casefold() in {"stop", "unsubscribe", "cancel", "end", "quit", "stopall"}
    ):
        return "<Response></Response>", 200, {"Content-Type": "application/xml"}
    profile = sanitize_text(request.form.get("ProfileName", "WhatsApp customer"))[:120]
    form = {
        "client_name": profile or "WhatsApp customer",
        "client_email": "",
        "client_phone": sender.removeprefix("whatsapp:"),
        "whatsapp_opt_in": True,
        "outlet": "WhatsApp",
        "message": message[:2000],
    }
    base_url = os.getenv("PUBLIC_BASE_URL", request.url_root.rstrip("/"))
    ticket, status = process_ticket(form, "whatsapp", f"{base_url}/dashboard")
    if status >= 400:
        return "Could not create ticket", status
    return "<Response></Response>", 200, {"Content-Type": "application/xml"}


@app.get("/api/tickets/<ticket_id>/status")
def ticket_status(ticket_id):
    try:
        uuid.UUID(ticket_id)
    except (ValueError, AttributeError):
        return jsonify({"error": "Invalid ticket ID."}), 400
    try:
        ticket = get_tickets_collection().find_one(
            {"id": ticket_id}, {"_id": 0, "status": 1, "priority": 1}
        )
    except (PyMongoError, RuntimeError) as exc:
        app.logger.error("Could not read ticket status: %s", exc)
        return jsonify({"error": "Could not load ticket status."}), 503
    if ticket is None:
        return jsonify({"error": "Ticket not found."}), 404
    return jsonify({"status": ticket.get("status"), "priority": ticket.get("priority")})


@app.get("/api/tickets")
@require_agent
def list_tickets():
    try:
        page = max(1, min(int(request.args.get("page", "1")), 100000))
        limit = max(1, min(int(request.args.get("limit", "25")), 100))
    except ValueError:
        return jsonify({"error": "Page and limit must be numbers."}), 400
    filters = {}
    for key, allowed in (
        ("status", STATUSES),
        ("priority", PRIORITIES),
        ("team", TEAMS),
        ("product", PRODUCTS),
    ):
        value = request.args.get(key)
        if value:
            if value not in allowed:
                return jsonify({"error": f"Invalid {key} filter."}), 400
            filters[key] = value
    try:
        collection = get_tickets_collection()
        total = collection.count_documents(filters)
        tickets = [
            serialize_ticket(ticket)
            for ticket in collection.find(filters, {"_id": 0})
            .sort("created_at", DESCENDING)
            .skip((page - 1) * limit)
            .limit(limit)
        ]
    except (PyMongoError, RuntimeError) as exc:
        app.logger.error("Could not list tickets: %s", exc)
        return jsonify({"error": "Could not load tickets. Check the MongoDB Atlas connection."}), 503
    return jsonify({"tickets": tickets, "total": total, "page": page, "limit": limit})


@app.patch("/api/tickets/<ticket_id>")
@require_agent
def update_ticket(ticket_id):
    try:
        uuid.UUID(ticket_id)
    except (ValueError, AttributeError):
        return jsonify({"error": "Invalid ticket ID."}), 400
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "A JSON object is required."}), 400
    patch = {}
    for key, value in body.items():
        if key == "final_reply":
            if not isinstance(value, str) or not value.strip() or len(value) > 2000:
                return jsonify({"error": "Reply must contain 1–2000 characters."}), 422
            patch[key] = sanitize_text(value)
        elif key == "status" and value in STATUSES:
            patch[key] = value
        elif key == "priority" and value in PRIORITIES:
            patch[key] = value
        elif key == "team" and value in TEAMS:
            patch[key] = value
        elif key == "product" and value in PRODUCTS:
            patch[key] = value
        elif key == "category" and value in CATEGORIES:
            patch[key] = value
        elif key == "flagged" and isinstance(value, bool):
            patch[key] = value
        else:
            return jsonify({"error": f"Invalid value for {key}."}), 422
    if not patch:
        return jsonify({"error": "At least one field is required."}), 422
    if "final_reply" in patch and "status" not in patch:
        patch["status"] = "REPLIED"
    try:
        collection = get_tickets_collection()
        existing = collection.find_one({"id": ticket_id}, {"_id": 0})
        if existing is None:
            return jsonify({"error": "Ticket not found."}), 404
        review_fields = {
            "final_reply": "reply",
            "team": "team",
            "priority": "priority",
            "product": "product",
            "category": "category",
        }
        review_at = datetime.now(timezone.utc).isoformat()
        reviewed, overrides = build_agent_review(
            {**existing, **patch},
            [review_fields[key] for key in patch if key in review_fields],
            review_at,
        )
        update_fields = {**patch, **reviewed}
        if reviewed:
            update_fields["agent_reviewed_at"] = review_at
        update = {"$set": update_fields}
        if overrides:
            update["$push"] = {"agent_overrides": {"$each": overrides}}
        result = collection.update_one({"id": ticket_id}, update)
        if result.matched_count == 0:
            return jsonify({"error": "Ticket not found."}), 404
        ticket = collection.find_one({"id": ticket_id}, {"_id": 0})
        if "final_reply" in patch and not ticket.get("reply_sent_at"):
            channels, delivery_error = deliver_customer_reply(
                ticket,
                f"Support ticket {ticket_id} update",
                ticket["final_reply"],
            )
            delivery_update = {
                "reply_delivery_channels": channels,
                "reply_delivery_status": "sent" if channels else "pending_configuration_or_consent",
                "reply_delivery_error": delivery_error,
            }
            if channels:
                delivery_update["reply_sent_at"] = datetime.now(timezone.utc).isoformat()
            collection.update_one({"id": ticket_id}, {"$set": delivery_update})
            ticket.update(delivery_update)
    except (PyMongoError, RuntimeError) as exc:
        app.logger.error("Could not update ticket: %s", exc)
        return jsonify({"error": "Could not update ticket. Check the MongoDB Atlas connection."}), 503
    return jsonify({"ticket": serialize_ticket(ticket)})


@app.post("/api/tickets/<ticket_id>/review")
@require_agent
def review_ticket(ticket_id):
    try:
        uuid.UUID(ticket_id)
    except (ValueError, AttributeError):
        return jsonify({"error": "Invalid ticket ID."}), 400
    try:
        collection = get_tickets_collection()
        ticket = collection.find_one({"id": ticket_id}, {"_id": 0})
        if ticket is None:
            return jsonify({"error": "Ticket not found."}), 404
        reviewed_at = datetime.now(timezone.utc).isoformat()
        reviews, _ = build_agent_review(ticket, REVIEW_FIELDS, reviewed_at)
        if not reviews:
            return jsonify({"error": "Ticket has no AI predictions to review."}), 409
        collection.update_one(
            {"id": ticket_id},
            {"$set": {**reviews, "agent_reviewed_at": reviewed_at}},
        )
    except (PyMongoError, RuntimeError) as exc:
        app.logger.error("Could not save agent review: %s", exc)
        return jsonify({"error": "Could not save the review."}), 503
    ticket.update({
        field.removeprefix("agent_review."): review
        for field, review in reviews.items()
    })
    ticket["agent_reviewed_at"] = reviewed_at
    return jsonify({"ticket": serialize_ticket(ticket)})


@app.get("/api/metrics/accuracy")
@require_agent
def accuracy_metrics():
    try:
        tickets = get_tickets_collection().find(
            {"agent_review": {"$exists": True}},
            {"_id": 0, "agent_review": 1, "agent_overrides": 1},
        )
        field_metrics = {
            field: {"reviewed": 0, "overridden": 0, "agreement_rate": None}
            for field in REVIEW_FIELDS
        }
        tickets_reviewed = 0
        for ticket in tickets:
            reviews = ticket.get("agent_review", {})
            if reviews:
                tickets_reviewed += 1
            for field in REVIEW_FIELDS:
                review = reviews.get(field)
                if not isinstance(review, dict):
                    continue
                metric = field_metrics[field]
                metric["reviewed"] += 1
                metric["overridden"] += bool(review.get("was_overridden"))
        reviewed_count = sum(metric["reviewed"] for metric in field_metrics.values())
        overridden_count = sum(metric["overridden"] for metric in field_metrics.values())
        for metric in field_metrics.values():
            if metric["reviewed"]:
                metric["agreement_rate"] = round(
                    (metric["reviewed"] - metric["overridden"]) / metric["reviewed"], 4
                )
    except (PyMongoError, RuntimeError) as exc:
        app.logger.error("Could not calculate accuracy metrics: %s", exc)
        return jsonify({"error": "Accuracy metrics are unavailable."}), 503
    return jsonify({
        "tickets_reviewed": tickets_reviewed,
        "reviewed_decisions": reviewed_count,
        "overridden_decisions": overridden_count,
        "agreement_rate": round(
            (reviewed_count - overridden_count) / reviewed_count, 4
        ) if reviewed_count else None,
        "fields": field_metrics,
        "definition": "Agreement with AI predictions among fields explicitly reviewed by an agent.",
    })


@app.get("/api/digest")
@require_agent
def daily_digest():
    try:
        digest = get_daily_digests_collection().find_one(
            {}, {"_id": 0}, sort=[("day", DESCENDING)]
        )
    except (PyMongoError, RuntimeError) as exc:
        app.logger.error("Could not load daily digest: %s", exc)
        return jsonify({"error": "Daily digest is unavailable."}), 503
    return jsonify({"digest": digest})


@app.get("/api/radar")
@require_agent
def radar():
    try:
        clusters = get_incident_clusters(get_tickets_collection())
    except (PyMongoError, RuntimeError) as exc:
        app.logger.error("Incident Radar failed: %s", exc)
        return jsonify({"error": "Incident Radar is unavailable."}), 503
    return jsonify({"clusters": clusters})


if __name__ == "__main__":
    app.run(debug=os.getenv("FLASK_DEBUG", "0") == "1")
