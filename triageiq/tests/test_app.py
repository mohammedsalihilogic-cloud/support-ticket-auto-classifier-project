import json
import os
import uuid
import unittest
from datetime import timedelta
from unittest.mock import MagicMock, patch

import app
from ai.providers import GrokProvider, OpenAIProvider


class FakeCollection:
    def __init__(self):
        self.documents = {}

    def insert_one(self, ticket):
        self.documents[ticket["id"]] = dict(ticket)

    def update_one(self, query, update):
        ticket = next(
            (document for document in self.documents.values() if self._matches(document, query)),
            None,
        )
        if ticket is None:
            return type("UpdateResult", (), {"matched_count": 0})()
        for key, value in update.get("$set", {}).items():
            target = ticket
            parts = key.split(".")
            for part in parts[:-1]:
                target = target.setdefault(part, {})
            target[parts[-1]] = value
        for key, value in update.get("$push", {}).items():
            items = value.get("$each", []) if isinstance(value, dict) else [value]
            ticket.setdefault(key, []).extend(items)
        return type("UpdateResult", (), {"matched_count": 1})()

    def find_one(self, query, projection=None):
        ticket = next(
            (document for document in self.documents.values() if self._matches(document, query)),
            None,
        )
        if ticket is None:
            return None
        if projection:
            included = {key for key, value in projection.items() if value and key != "_id"}
            excluded = {key for key, value in projection.items() if not value}
            if included:
                return {key: ticket[key] for key in included if key in ticket}
            return {key: value for key, value in ticket.items() if key not in excluded}
        return dict(ticket)

    def find(self, query, projection=None):
        return list(self.documents.values())

    @staticmethod
    def _matches(ticket, query):
        for key, expected in query.items():
            actual = ticket.get(key)
            if not isinstance(expected, dict):
                if actual != expected:
                    return False
                continue
            if "$ne" in expected and actual == expected["$ne"]:
                return False
            if "$gte" in expected and (actual is None or actual < expected["$gte"]):
                return False
            if "$in" in expected and actual not in expected["$in"]:
                return False
            if "$nin" in expected and actual in expected["$nin"]:
                return False
            if "$exists" in expected and ((key in ticket) != expected["$exists"]):
                return False
        return True


class DeferredExecutor:
    def __init__(self):
        self.jobs = []

    def submit(self, function, *args):
        self.jobs.append((function, args))


def valid_triage(category="How-to"):
    result = app.fallback_triage()
    result.update({
        "product": "Restaurant POS",
        "category": category,
        "scope": "single_user",
        "workaround_available": True,
        "confidence": 0.99,
        "kb_article_ids": ["KB-01"],
        "sentiment": "neutral",
        "needs_human_now": False,
    })
    return result


def sample_form():
    return {
        "client_name": "Asha",
        "client_email": "asha@example.com",
        "client_phone": "",
        "whatsapp_opt_in": False,
        "outlet": "Store 1",
        "message": "The system is not working today.",
    }


class TicketAppTests(unittest.TestCase):
    def setUp(self):
        app.app.config.update(TESTING=True)
        app.RATE_LIMITS.clear()
        self.client = app.app.test_client()

    def test_ticket_validation_normalizes_and_preserves_unicode(self):
        form, errors = app.validate_ticket_form({
            "client_name": "  Asha  ",
            "client_email": "ASHA@example.com",
            "outlet": "",
            "message": "தமிழ் server issue",
            "_hp": "",
        })

        self.assertEqual(errors, {})
        self.assertEqual(form["client_name"], "Asha")
        self.assertEqual(form["client_email"], "asha@example.com")
        self.assertEqual(form["message"], "தமிழ் server issue")

    def test_ticket_validation_rejects_bad_email_and_short_message(self):
        response = self.client.post("/api/tickets", json={
            "client_name": "Asha",
            "client_email": "not-an-email",
            "outlet": "",
            "message": "no",
            "_hp": "",
        })

        self.assertEqual(response.status_code, 422)
        self.assertIn("client_email", response.json["issues"])
        self.assertIn("message", response.json["issues"])

    def test_ticket_creation_returns_before_background_triage(self):
        collection = FakeCollection()
        executor = DeferredExecutor()
        with patch.object(app, "get_tickets_collection", return_value=collection), \
             patch.object(app, "triage_executor", executor), \
             patch.object(app, "triage_ticket") as triage:
            response = self.client.post("/api/tickets", json={
                **sample_form(),
                "_hp": "",
            })

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json["status"], "NEW")
        self.assertIsNone(response.json["priority"])
        self.assertEqual(response.json["triage_attempts"], 0)
        self.assertEqual(len(executor.jobs), 1)
        triage.assert_not_called()
        saved = collection.documents[response.json["id"]]
        self.assertEqual(saved["status"], "NEW")
        self.assertIsNone(saved["priority"])

    def test_public_status_endpoint_returns_only_status_and_priority(self):
        ticket_id = str(uuid.uuid4())
        collection = FakeCollection()
        collection.documents[ticket_id] = {
            "id": ticket_id,
            "status": "NEW",
            "priority": None,
            "client_email": "private@example.com",
            "message": "Private ticket text",
        }
        with patch.object(app, "get_tickets_collection", return_value=collection):
            response = self.client.get(f"/api/tickets/{ticket_id}/status")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json, {"status": "NEW", "priority": None})

    def test_ticket_status_rejects_invalid_id(self):
        response = self.client.get("/api/tickets/not-a-uuid/status")

        self.assertEqual(response.status_code, 400)

    def test_kb_retrieval_prioritizes_matching_articles_and_limits_context(self):
        articles = app.retrieve_kb_articles(
            "The receipt printer is jammed and not printing.",
            app.load_knowledge_base(),
        )

        self.assertEqual(len(articles), 3)
        self.assertEqual(articles[0]["id"], "KB-02")

    def test_triage_rejects_kb_ids_outside_the_selected_context(self):
        article = {"id": "KB-01", "title": "POS help", "steps": "Restart the terminal."}
        invalid_result = valid_triage()
        invalid_result["kb_article_ids"] = ["KB-99"]
        provider = MagicMock()
        provider.triage.return_value = invalid_result
        with patch.object(app, "load_knowledge_base", return_value=[article]), \
             patch.object(app, "retrieve_kb_articles", return_value=[article]), \
             patch("app.get_ai_provider", return_value=provider):
            with self.assertRaises(ValueError):
                app.triage_ticket("Terminal is frozen.")

    def test_duplicate_detection_links_same_outlet_open_ticket(self):
        collection = FakeCollection()
        existing_id = str(uuid.uuid4())
        now = app.datetime.now(app.timezone.utc)
        collection.documents[existing_id] = {
            "id": existing_id,
            "outlet": "Store 1",
            "issue_signature": "printer-stuck",
            "created_at": now.isoformat(),
            "status": "TRIAGED",
        }

        duplicate_id = app.find_duplicate_ticket(
            collection,
            {"id": str(uuid.uuid4()), "outlet": "Store 1"},
            {"issue_signature": "printer-stuck"},
            now,
        )

        self.assertEqual(duplicate_id, existing_id)

    def test_incident_radar_does_not_count_duplicates(self):
        now = app.datetime.now(app.timezone.utc).isoformat()
        collection = FakeCollection()
        collection.documents = {
            str(index): {
                "id": str(index),
                "product": "Restaurant POS",
                "issue_signature": "printer-stuck",
                "created_at": now,
                "status": "TRIAGED",
                "outlet": f"Store {index}",
                **({"duplicate_of": "primary"} if index == 3 else {}),
            }
            for index in range(1, 4)
        }

        clusters = app.get_incident_clusters(collection)

        self.assertEqual(clusters, [])

    def test_background_triage_retries_then_saves_manual_review_fallback(self):
        collection = FakeCollection()
        executor = DeferredExecutor()
        with patch.dict(os.environ, {"AUTO_RESOLVE_ENABLED": "false"}, clear=True), \
             patch.object(app, "get_tickets_collection", return_value=collection), \
             patch.object(app, "triage_executor", executor), \
             patch.object(app, "triage_ticket", side_effect=RuntimeError("provider unavailable")) as triage, \
             patch.object(app.time, "sleep") as sleep, \
             patch.object(app, "get_incident_clusters", return_value=[]), \
             patch.object(app, "notify_agents"):
            ticket, status = app.process_ticket(
                sample_form(), "web", "http://localhost/dashboard"
            )
            function, args = executor.jobs[0]
            function(*args)

        saved = collection.documents[ticket["id"]]
        self.assertEqual(status, 201)
        self.assertEqual(triage.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2])
        self.assertEqual(saved["status"], "TRIAGED")
        self.assertEqual(saved["triage_attempts"], 3)
        self.assertTrue(saved["flagged"])
        self.assertFalse(saved["ai_triage_available"])

    def test_auto_resolution_is_disabled_by_default(self):
        collection = FakeCollection()
        executor = DeferredExecutor()
        with patch.dict(os.environ, {}, clear=True), \
             patch.object(app, "get_tickets_collection", return_value=collection), \
             patch.object(app, "triage_executor", executor), \
             patch.object(app, "triage_ticket", return_value=valid_triage()), \
             patch.object(app, "get_incident_clusters", return_value=[]), \
             patch.object(app, "delivery_channels", return_value=["email"]) as delivery, \
             patch.object(app, "notify_agents"):
            ticket, _ = app.process_ticket(
                sample_form(), "web", "http://localhost/dashboard"
            )
            function, args = executor.jobs[0]
            function(*args)

        saved = collection.documents[ticket["id"]]
        self.assertEqual(saved["status"], "TRIAGED")
        self.assertFalse(saved["auto_resolved"])
        delivery.assert_not_called()

    def test_provider_implementations_use_mocked_chat_completion_api(self):
        valid_result = valid_triage()
        response_body = json.dumps({
            "choices": [{"message": {"content": json.dumps(valid_result)}}]
        }).encode("utf-8")
        mocked_response = MagicMock()
        mocked_response.__enter__.return_value.read.return_value = response_body
        kb = [{"id": "KB-01", "title": "POS help", "steps": "Restart the terminal."}]

        for provider_type, env, endpoint in (
            (
                GrokProvider,
                {"GROK_API_KEY": "test-key"},
                "https://api.x.ai/v1/chat/completions",
            ),
            (
                OpenAIProvider,
                {"OPENAI_API_KEY": "test-key"},
                "https://api.openai.com/v1/chat/completions",
            ),
        ):
            with self.subTest(provider=provider_type.__name__), \
                 patch.dict(os.environ, env, clear=True), \
                 patch("ai.providers.urllib.request.urlopen", return_value=mocked_response) as urlopen:
                provider = provider_type(app.PRODUCTS, app.CATEGORIES, app.TEAMS)
                result = provider.triage("Terminal is frozen.", kb)

            self.assertEqual(result, valid_result)
            self.assertEqual(urlopen.call_args.args[0].full_url, endpoint)

    def test_agent_api_requires_login(self):
        response = self.client.get("/api/tickets")

        self.assertEqual(response.status_code, 401)

    def test_public_page_and_agent_login_flow(self):
        home = self.client.get("/")
        self.assertEqual(home.status_code, 200)
        self.assertIn(b"Submit a support ticket", home.data)
        self.assertEqual(self.client.get("/dashboard").status_code, 302)

        with patch.dict(os.environ, {"DASHBOARD_PASSCODE": "test-passcode"}):
            login = self.client.post("/api/auth/login", json={"passcode": "test-passcode"})

        self.assertEqual(login.status_code, 200)
        self.assertEqual(self.client.get("/dashboard").status_code, 200)
        self.assertEqual(self.client.get("/static/app.js").status_code, 200)

    def test_priority_uses_matrix_and_meal_rush_escalation(self):
        triage = {
            "impact": "high",
            "urgency": "medium",
            "scope": "multiple_outlets",
            "business_blocking": True,
            "workaround_available": False,
            "product": "Restaurant POS",
        }
        submitted_at = app.datetime(2026, 12, 10, 12, 0, tzinfo=app.timezone.utc)
        with patch.dict(os.environ, {"MEAL_RUSH_WINDOWS": "00:00-23:59"}):
            priority = app.compute_priority(triage, submitted_at)

        self.assertEqual(priority, "P1")

    def test_meal_rush_uses_configured_iana_timezone(self):
        triage = {
            "impact": "high",
            "urgency": "low",
            "scope": "single_outlet",
            "business_blocking": True,
            "workaround_available": False,
            "product": "Restaurant POS",
        }
        submitted_at = app.datetime(2026, 12, 10, 12, 0, tzinfo=app.timezone(timedelta(hours=8)))
        with patch.dict(os.environ, {
            "TZ_NAME": "Asia/Singapore",
            "MEAL_RUSH_WINDOWS": "11:30-14:00",
        }, clear=True):
            self.assertTrue(app.in_meal_rush(submitted_at))
            self.assertEqual(app.compute_priority(triage, submitted_at), "P2")

    def test_authenticated_review_and_override_accuracy_metrics(self):
        ticket_id = str(uuid.uuid4())
        collection = FakeCollection()
        collection.documents[ticket_id] = {
            "id": ticket_id,
            "status": "TRIAGED",
            "priority": "P3",
            "team": "POS Support",
            "product": "Restaurant POS",
            "category": "How-to",
            "suggested_reply": "Try restarting the terminal.",
            "ai_predictions": {
                "reply": "Try restarting the terminal.",
                "team": "POS Support",
                "priority": "P3",
                "product": "Restaurant POS",
                "category": "How-to",
            },
        }
        with self.client.session_transaction() as session:
            session["agent_authenticated"] = True
        with patch.object(app, "get_tickets_collection", return_value=collection), \
             patch.object(app, "deliver_customer_reply", return_value=(["email"], None)):
            reviewed = self.client.post(f"/api/tickets/{ticket_id}/review")
            updated = self.client.patch(f"/api/tickets/{ticket_id}", json={
                "priority": "P2",
                "final_reply": "We will investigate this issue.",
            })
            metrics = self.client.get("/api/metrics/accuracy")

        self.assertEqual(reviewed.status_code, 200)
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(metrics.status_code, 200)
        self.assertEqual(metrics.json["fields"]["priority"]["overridden"], 1)
        self.assertEqual(metrics.json["fields"]["priority"]["agreement_rate"], 0)
        self.assertEqual(metrics.json["fields"]["team"]["agreement_rate"], 1)
        self.assertEqual(metrics.json["overridden_decisions"], 2)

    def test_mongodb_rate_limiter_is_optional_and_shared_path_is_used(self):
        fake_collection = MagicMock()
        fake_collection.find_one_and_update.return_value = {"count": app.RATE_LIMIT + 1}
        fake_database = MagicMock()
        fake_database.__getitem__.return_value = fake_collection
        with patch.dict(os.environ, {"MONGODB_RATE_LIMIT_ENABLED": "true"}, clear=True), \
             patch.object(app, "get_mongodb_database", return_value=fake_database):
            exceeded = app.rate_limit_exceeded("203.0.113.10")

        self.assertTrue(exceeded)
        fake_database.__getitem__.assert_called_once_with("rate_limits")
        fake_collection.find_one_and_update.assert_called_once()


if __name__ == "__main__":
    unittest.main()
