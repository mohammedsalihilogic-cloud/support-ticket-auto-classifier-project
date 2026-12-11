"""Outbound delivery adapters for email and WhatsApp."""

import base64
import hashlib
import hmac
import json
import logging
import os
import smtplib
import ssl
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage

logger = logging.getLogger(__name__)


def email_configured():
    return bool(os.getenv("SMTP_HOST") and os.getenv("SMTP_FROM"))


def send_email(recipient, subject, body):
    host = os.getenv("SMTP_HOST")
    sender = os.getenv("SMTP_FROM")
    if not host or not sender or not recipient:
        return False
    message = EmailMessage()
    message["From"] = sender
    message["To"] = recipient
    message["Subject"] = subject
    message.set_content(body)
    port = int(os.getenv("SMTP_PORT", "587"))
    username = os.getenv("SMTP_USER")
    password = os.getenv("SMTP_PASSWORD")
    with smtplib.SMTP(host, port, timeout=12) as client:
        client.ehlo()
        if os.getenv("SMTP_USE_TLS", "true").lower() == "true":
            client.starttls(context=ssl.create_default_context())
            client.ehlo()
        if username and password:
            client.login(username, password)
        client.send_message(message)
    return True


def whatsapp_configured():
    return bool(
        os.getenv("TWILIO_ACCOUNT_SID")
        and os.getenv("TWILIO_AUTH_TOKEN")
        and os.getenv("TWILIO_WHATSAPP_FROM")
    )


def send_whatsapp(recipient, message):
    if not recipient or not whatsapp_configured():
        return False
    account_sid = os.environ["TWILIO_ACCOUNT_SID"]
    auth_token = os.environ["TWILIO_AUTH_TOKEN"]
    sender = os.environ["TWILIO_WHATSAPP_FROM"]
    to_number = recipient if recipient.startswith("whatsapp:") else f"whatsapp:{recipient}"
    from_number = sender if sender.startswith("whatsapp:") else f"whatsapp:{sender}"
    body = urllib.parse.urlencode({"To": to_number, "From": from_number, "Body": message[:1600]}).encode()
    credentials = base64.b64encode(f"{account_sid}:{auth_token}".encode()).decode()
    request = urllib.request.Request(
        f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Messages.json",
        data=body,
        headers={"Authorization": f"Basic {credentials}"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=12) as response:
        json.loads(response.read().decode("utf-8"))
    return True


def valid_twilio_signature(public_url, params, signature):
    token = os.getenv("TWILIO_AUTH_TOKEN", "")
    if not token or not signature:
        return False
    canonical = public_url + "".join(
        f"{key}{value}" for key, value in sorted(params.items())
    )
    digest = hmac.new(token.encode(), canonical.encode(), hashlib.sha1).digest()
    expected = base64.b64encode(digest).decode()
    return hmac.compare_digest(expected, signature)


def delivery_channels(ticket, subject, body):
    """Attempt configured, consented channels and return successful channel names."""
    delivered = []
    if ticket.get("client_email") and email_configured():
        try:
            if send_email(ticket["client_email"], subject, body):
                delivered.append("email")
        except (OSError, ValueError, smtplib.SMTPException, urllib.error.URLError):
            pass
    if ticket.get("client_phone") and ticket.get("whatsapp_opt_in") and whatsapp_configured():
        try:
            if send_whatsapp(ticket["client_phone"], body):
                delivered.append("whatsapp")
        except (OSError, ValueError, urllib.error.URLError):
            pass
    return delivered


def deliver_customer_reply(ticket, subject, body):
    """Deliver a customer reply and return successful channels plus a safe error summary."""
    delivered = []
    errors = []
    if ticket.get("client_email"):
        if not email_configured():
            logger.info("SMTP is not configured for ticket %s; email was not sent.", ticket.get("id"))
            errors.append("Email delivery is not configured.")
        else:
            try:
                if send_email(ticket["client_email"], subject, body):
                    delivered.append("email")
            except (OSError, ValueError, smtplib.SMTPException, urllib.error.URLError) as exc:
                logger.warning(
                    "Email delivery failed for ticket %s: %s",
                    ticket.get("id"),
                    type(exc).__name__,
                )
                errors.append("Email delivery failed.")
    if ticket.get("client_phone") and ticket.get("whatsapp_opt_in"):
        if not whatsapp_configured():
            logger.info(
                "WhatsApp is not configured for ticket %s; message was not sent.",
                ticket.get("id"),
            )
            errors.append("WhatsApp delivery is not configured.")
        else:
            try:
                if send_whatsapp(ticket["client_phone"], body):
                    delivered.append("whatsapp")
            except (OSError, ValueError, urllib.error.URLError) as exc:
                logger.warning(
                    "WhatsApp delivery failed for ticket %s: %s",
                    ticket.get("id"),
                    type(exc).__name__,
                )
                errors.append("WhatsApp delivery failed.")
    if not delivered and not errors:
        logger.info(
            "No configured and consented reply channel for ticket %s.",
            ticket.get("id"),
        )
        errors.append("No configured and consented reply channel.")
    return delivered, " ".join(errors) or None


def notify_agents(ticket, dashboard_url):
    recipient = os.getenv("AGENT_EMAIL")
    body = (
        f"A support ticket needs attention.\n\n"
        f"Reference: {ticket.get('id')}\n"
        f"Priority: {ticket.get('priority', 'pending')}\n"
        f"Team: {ticket.get('team', 'pending')}\n"
        f"Client: {ticket.get('client_name', 'Unknown')}\n"
        f"Issue: {ticket.get('message', '')}\n\n"
        f"Review: {dashboard_url}"
    )
    sent = False
    if recipient and email_configured():
        try:
            sent = send_email(recipient, f"[{ticket.get('priority', 'NEW')}] Support ticket", body)
        except (OSError, ValueError, smtplib.SMTPException, urllib.error.URLError):
            pass
    agent_phone = os.getenv("AGENT_WHATSAPP")
    if agent_phone and whatsapp_configured():
        try:
            sent = send_whatsapp(agent_phone, body) or sent
        except (OSError, ValueError, urllib.error.URLError):
            pass
    return sent
