import json
import os
import unittest
import uuid
from datetime import timedelta, timezone
from unittest.mock import MagicMock, patch

import app
from flask import Flask
from jobs import check_sla_watchdog, generate_daily_digest, start_scheduler
from integrations import deliver_customer_reply
from services.notify import notify_team_ticket
from tests.test_app import FakeCollection, sample_form, valid_triage


class TicketAutomationTests(unittest.TestCase):
    def run_triage(self, triage, env=None, delivery_result=(["email"], None)):
        collection = FakeCollection()
        submitted_at = app.datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        ticket = {
            "id": str(uuid.uuid4()),
            **sample_form(),
            "source_channel": "web",
            "status": "NEW",
            "flagged": False,
            "triage_attempts": 0,
            "created_at": submitted_at.isoformat(),
        }
        collection.insert_one(ticket)
        settings = {"AUTO_RESOLVE_ENABLED": "false"}
        settings.update(env or {})
        with patch.dict(os.environ, settings, clear=True), \
             patch.object(app, "get_tickets_collection", return_value=collection), \
             patch.object(app, "triage_ticket", return_value=triage), \
             patch.object(app, "find_duplicate_ticket", return_value=None), \
             patch.object(app, "get_incident_clusters", return_value=[]), \
             patch.object(app, "notify_team_once"), \
             patch.object(app, "deliver_customer_reply", return_value=delivery_result) as delivery, \
             patch.object(app, "notify_agents"):
            app.run_ticket_triage(
                ticket,
                submitted_at,
                "web",
                "http://localhost/dashboard",
            )
        return collection.documents[ticket["id"]], delivery

    def test_auto_reply_requires_explicit_opt_in_and_successful_delivery(self):
        ticket, delivery = self.run_triage(
            valid_triage(),
            {"AUTO_REPLY_ENABLED": "true"},
        )

        self.assertEqual(ticket["status"], "REPLIED")
        self.assertTrue(ticket["auto_replied"])
        self.assertEqual(ticket["reply_delivery_channels"], ["email"])
        delivery.assert_called_once()

    def test_auto_reply_is_disabled_by_default(self):
        ticket, delivery = self.run_triage(valid_triage())

        self.assertEqual(ticket["status"], "TRIAGED")
        self.assertFalse(ticket["auto_replied"])
        delivery.assert_not_called()

    def test_auto_reply_requires_minimum_confidence(self):
        triage = valid_triage()
        triage["confidence"] = 0.84
        ticket, delivery = self.run_triage(triage, {"AUTO_REPLY_ENABLED": "true"})

        self.assertEqual(ticket["status"], "TRIAGED")
        delivery.assert_not_called()

    def test_auto_reply_requires_ticket_not_flagged(self):
        triage = valid_triage()
        triage["needs_human_now"] = True
        ticket, delivery = self.run_triage(triage, {"AUTO_REPLY_ENABLED": "true"})

        self.assertEqual(ticket["status"], "TRIAGED")
        self.assertTrue(ticket["flagged"])
        delivery.assert_not_called()

    def test_auto_reply_rejects_suspicious_input(self):
        triage = valid_triage()
        triage["suspicious_input"] = True
        ticket, delivery = self.run_triage(triage, {"AUTO_REPLY_ENABLED": "true"})

        self.assertEqual(ticket["status"], "TRIAGED")
        self.assertTrue(ticket["flagged"])
        delivery.assert_not_called()

    def test_auto_reply_requires_matched_knowledge_article(self):
        triage = valid_triage()
        triage["kb_article_ids"] = []
        ticket, delivery = self.run_triage(triage, {"AUTO_REPLY_ENABLED": "true"})

        self.assertEqual(ticket["status"], "TRIAGED")
        delivery.assert_not_called()

    def test_auto_reply_never_sends_for_p1_or_p2(self):
        for impact, urgency in (("high", "high"), ("high", "medium")):
            with self.subTest(impact=impact, urgency=urgency):
                triage = valid_triage()
                triage.update({
                    "impact": impact,
                    "urgency": urgency,
                    "workaround_available": False,
                    "product": "Other",
                })
                ticket, delivery = self.run_triage(
                    triage,
                    {"AUTO_REPLY_ENABLED": "true"},
                )

                self.assertIn(ticket["priority"], ("P1", "P2"))
                self.assertEqual(ticket["status"], "TRIAGED")
                delivery.assert_not_called()

    def test_auto_reply_never_sends_to_angry_customer(self):
        triage = valid_triage()
        triage["sentiment"] = "angry"
        ticket, delivery = self.run_triage(triage, {"AUTO_REPLY_ENABLED": "true"})

        self.assertEqual(ticket["status"], "TRIAGED")
        delivery.assert_not_called()

    def test_failed_auto_reply_delivery_keeps_draft_and_error(self):
        ticket, delivery = self.run_triage(
            valid_triage(),
            {"AUTO_REPLY_ENABLED": "true"},
            delivery_result=([], "Email delivery is not configured."),
        )

        self.assertEqual(ticket["status"], "TRIAGED")
        self.assertFalse(ticket["auto_replied"])
        self.assertEqual(ticket["reply_delivery_error"], "Email delivery is not configured.")
        delivery.assert_called_once()

    def test_missing_smtp_logs_without_failing_ticket_delivery(self):
        ticket = {"id": "ticket-123", "client_email": "asha@example.com"}
        with patch.dict(os.environ, {}, clear=True), patch("integrations.send_email") as send_email:
            channels, error = deliver_customer_reply(ticket, "Update", "Reply")

        self.assertEqual(channels, [])
        self.assertIn("Email delivery is not configured.", error)
        send_email.assert_not_called()

    def test_daily_digest_uses_previous_local_day_and_persists_counts(self):
        tickets = MagicMock()
        tickets.find.return_value = [
            {"status": "TRIAGED", "priority": "P1", "sla_breached": True},
            {"status": "REPLIED", "priority": "P3", "auto_replied": True},
        ]
        digests = MagicMock()
        digests.find_one.return_value = None
        now = app.datetime(2026, 6, 2, 1, 0, tzinfo=timezone.utc)

        with patch.dict(os.environ, {}, clear=True):
            digest = generate_daily_digest(tickets, digests, now=now)

        self.assertEqual(digest["day"], "2026-06-01")
        self.assertEqual(digest["summary"], {
            "tickets": 2,
            "open_tickets": 1,
            "p1_tickets": 1,
            "sla_breaches": 1,
            "auto_replies": 1,
            "auto_resolutions": 0,
        })
        query = tickets.find.call_args.args[0]["created_at"]
        self.assertEqual(query["$gte"], "2026-05-31T16:00:00+00:00")
        self.assertEqual(query["$lt"], "2026-06-01T16:00:00+00:00")
        self.assertTrue(digests.update_one.call_args.kwargs["upsert"])

    def test_team_notification_is_idempotent(self):
        ticket_id = str(uuid.uuid4())
        collection = FakeCollection()
        collection.documents[ticket_id] = {
            "id": ticket_id,
            "team": "POS Support",
            "priority": "P1",
        }
        ticket = dict(collection.documents[ticket_id])
        with patch.object(app, "notify_team_ticket", return_value=(True, None)) as notify:
            app.notify_team_once(collection, ticket, "https://example.test/dashboard")
            app.notify_team_once(collection, ticket, "https://example.test/dashboard")

        self.assertEqual(notify.call_count, 1)
        self.assertEqual(collection.documents[ticket_id]["team_notification_status"], "sent")

    def test_team_webhook_payload_contains_required_ticket_details(self):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b"ok"
        ticket = {
            "id": "ticket-123",
            "team": "POS Support",
            "priority": "P1",
            "product": "Restaurant POS",
            "sla_due_at": "2026-01-01T12:15:00+00:00",
        }
        with patch.dict(
            os.environ,
            {"TEAM_NOTIFY_WEBHOOKS": json.dumps({
                "POS Support": "https://hooks.example.test/team"
            })},
            clear=True,
        ), patch("services.notify.urllib.request.urlopen", return_value=response) as urlopen:
            sent, error = notify_team_ticket(ticket, "https://example.test/dashboard")

        payload = json.loads(urlopen.call_args.args[0].data.decode("utf-8"))
        self.assertTrue(sent)
        self.assertIsNone(error)
        self.assertIn("ticket-123", payload["text"])
        self.assertIn("Restaurant POS", payload["text"])
        self.assertIn("P1", payload["text"])
        self.assertIn("2026-01-01T12:15:00", payload["text"])
        self.assertIn("https://example.test/dashboard", payload["text"])

    def test_incident_alert_is_idempotent(self):
        collection = FakeCollection()
        collection.documents["one"] = {
            "id": "one",
            "incident_group": "INC-12345678",
        }
        cluster = {
            "incident_group": "INC-12345678",
            "anchor_ticket_id": "one",
            "product": "Restaurant POS",
            "ticket_count": 3,
            "outlet_count": 3,
            "issue_signature": "printer-stuck",
        }
        with patch.object(app, "notify_incident", return_value=(True, None)) as notify:
            app.notify_incident_once(collection, cluster, "https://example.test/dashboard")
            app.notify_incident_once(collection, cluster, "https://example.test/dashboard")

        self.assertEqual(notify.call_count, 1)
        self.assertEqual(
            collection.documents["one"]["incident_alert_status"],
            "sent",
        )

    def test_sla_warning_flags_ticket_near_deadline(self):
        now = app.datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        collection = FakeCollection()
        collection.documents["near"] = {
            "id": "near",
            "status": "TRIAGED",
            "priority": "P3",
            "sla_due_at": (now + timedelta(minutes=40)).isoformat(),
        }
        with patch("jobs.notify_sla_breach") as notify:
            check_sla_watchdog(collection, app.SLA_MINUTES, "https://example.test/dashboard", now)

        ticket = collection.documents["near"]
        self.assertTrue(ticket["sla_warning"])
        self.assertTrue(ticket["flagged"])
        self.assertNotIn("sla_breached", ticket)
        notify.assert_not_called()

    def test_sla_breach_escalates_blocking_p2_once_and_notifies(self):
        now = app.datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        collection = FakeCollection()
        collection.documents["late"] = {
            "id": "late",
            "status": "TRIAGED",
            "priority": "P2",
            "business_blocking": True,
            "sla_due_at": (now - timedelta(seconds=1)).isoformat(),
        }
        with patch("jobs.notify_sla_breach", return_value=(True, None)) as notify:
            check_sla_watchdog(collection, app.SLA_MINUTES, "https://example.test/dashboard", now)
            check_sla_watchdog(collection, app.SLA_MINUTES, "https://example.test/dashboard", now)

        ticket = collection.documents["late"]
        self.assertTrue(ticket["sla_breached"])
        self.assertTrue(ticket["sla_escalated"])
        self.assertEqual(ticket["priority"], "P1")
        self.assertEqual(ticket["sla_notification_status"], "sent")
        notify.assert_called_once()

    def test_scheduler_starts_without_running_jobs_in_test_app(self):
        test_app = Flask("scheduler-test")

        start_scheduler(test_app, lambda: None, app.SLA_MINUTES, "https://example.test/dashboard")
        scheduler = test_app.extensions["triage_scheduler"]
        try:
            self.assertTrue(scheduler.running)
        finally:
            scheduler.shutdown(wait=False)

    def test_scheduler_registers_nine_am_digest_in_configured_timezone(self):
        test_app = Flask("digest-scheduler-test")
        with patch.dict(os.environ, {"TZ_NAME": "Asia/Singapore"}, clear=True):
            start_scheduler(
                test_app,
                lambda: None,
                app.SLA_MINUTES,
                "https://example.test/dashboard",
                lambda: None,
            )
        scheduler = test_app.extensions["triage_scheduler"]
        try:
            digest_job = scheduler.get_job("daily-digest")
            self.assertIsNotNone(digest_job)
            self.assertIn("hour='9'", str(digest_job.trigger))
            self.assertIn("minute='0'", str(digest_job.trigger))
            self.assertEqual(str(digest_job.trigger.timezone), "Asia/Singapore")
        finally:
            scheduler.shutdown(wait=False)


if __name__ == "__main__":
    unittest.main()
