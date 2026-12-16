import json
from unittest.mock import patch

from odoo.tests import HttpCase, tagged

from ..models.telegram_bot import TelegramAPIError


@tagged("post_install", "-at_install")
class TestTelegramWebhook(HttpCase):
    def setUp(self):
        super().setUp()
        team = self.env["crm.team"].create({"name": "Webhook test", "use_leads": True})
        self.bot = self.env["crm.telegram.bot"].create(
            {"token": "webhook:test", "team_id": team.id}
        )
        self.path = "/telegram/webhook/" + self.bot.webhook_key
        self.headers = {
            "Content-Type": "application/json",
            "X-Telegram-Bot-Api-Secret-Token": self.bot.webhook_secret,
        }

    def post(self, data, headers=None, path=None):
        return self.url_open(
            path or self.path,
            data=data,
            headers=self.headers if headers is None else headers,
        )

    def test_authentication_and_malformed_updates(self):
        self.assertEqual(
            self.post(
                '{"update_id": 1}', headers={"Content-Type": "application/json"}
            ).status_code,
            404,
        )
        self.assertEqual(
            self.post('{"update_id": 1}', path="/telegram/webhook/missing").status_code,
            404,
        )
        self.assertEqual(self.post("not json").status_code, 400)
        for payload in (
            [],
            {},
            {"update_id": True},
            {"update_id": -1},
            {"update_id": 1, "message": []},
        ):
            self.assertEqual(self.post(json.dumps(payload)).status_code, 400)
        self.assertEqual(self.post("x" * (1024 * 1024 + 1)).status_code, 413)

    def test_accept_duplicate_and_archived_bot(self):
        payload = json.dumps({"update_id": 42, "message": {"text": "/start"}})
        self.assertEqual(self.post(payload).status_code, 200)
        self.assertEqual(self.post(payload).status_code, 200)
        self.assertEqual(
            self.env["crm.telegram.inbox"].search_count(
                [("bot_id", "=", self.bot.id), ("update_id", "=", 42)]
            ),
            1,
        )
        self.bot.active = False
        self.assertEqual(self.post(payload).status_code, 404)

    def test_regular_json_rpc_is_unchanged(self):
        response = self.url_open(
            "/web/webclient/version_info",
            data=json.dumps(
                {"jsonrpc": "2.0", "method": "call", "params": {}, "id": 9}
            ),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["jsonrpc"], "2.0")
        self.assertEqual(response.json()["id"], 9)
        self.assertIn("server_version", response.json()["result"])

    def start_payload(self, update_id=100):
        return json.dumps(
            {
                "update_id": update_id,
                "message": {
                    "message_id": update_id,
                    "text": "/start",
                    "date": 1700000000,
                    "chat": {"id": 987654321, "type": "private"},
                    "from": {
                        "id": 987654321,
                        "first_name": "Visitor",
                        "language_code": "ru",
                    },
                },
            }
        )

    def test_start_sends_welcome_before_webhook_returns(self):
        with patch.object(type(self.bot), "_api", return_value={}) as send:
            self.assertEqual(self.post(self.start_payload()).status_code, 200)
            self.assertEqual(send.call_count, 1)
            self.assertEqual(send.call_args.args[0], "sendMessage")
            self.assertIn("Здравствуйте", send.call_args.args[1]["text"])
            self.assertEqual(send.call_args.args[1]["chat_id"], "987654321")
            self.assertEqual(self.post(self.start_payload()).status_code, 200)
            self.assertEqual(send.call_count, 1)
        inbox = self.env["crm.telegram.inbox"].search([("bot_id", "=", self.bot.id)])
        self.assertTrue(inbox.processed)
        self.assertFalse(inbox.conversation_id.deadline)
        self.assertTrue(
            self.env["crm.telegram.outbox"].search([("bot_id", "=", self.bot.id)]).sent
        )

    def test_failed_immediate_welcome_stays_queued_for_retry(self):
        with patch.object(
            type(self.bot), "_api", side_effect=TelegramAPIError("Offline")
        ):
            self.assertEqual(self.post(self.start_payload()).status_code, 200)
        outgoing = self.env["crm.telegram.outbox"].search(
            [("bot_id", "=", self.bot.id)]
        )
        self.assertEqual(len(outgoing), 1)
        self.assertFalse(outgoing.sent)
        self.assertEqual(outgoing.attempts, 1)
        outgoing.next_attempt = False
        with patch.object(type(self.bot), "_api", return_value={}):
            self.env["crm.telegram.inbox"]._cron_process()
        self.assertTrue(outgoing.sent)
        self.assertEqual(
            self.env["crm.telegram.outbox"].search_count(
                [("bot_id", "=", self.bot.id)]
            ),
            1,
        )

    def test_start_processing_error_preserves_accepted_update(self):
        with patch.object(
            type(self.env["crm.telegram.inbox"]),
            "_process",
            side_effect=ValueError("Temporary"),
        ):
            self.assertEqual(self.post(self.start_payload()).status_code, 200)
        inbox = self.env["crm.telegram.inbox"].search([("bot_id", "=", self.bot.id)])
        self.assertEqual(len(inbox), 1)
        self.assertFalse(inbox.processed)
        with patch.object(type(self.bot), "_api", return_value={}) as send:
            self.env["crm.telegram.inbox"]._cron_process()
        self.assertTrue(inbox.processed)
        self.assertEqual(send.call_count, 1)

    def test_initial_collection_then_realtime_bidirectional_conversation(self):
        from datetime import timedelta

        from odoo import fields

        def post_message(text, update_id, **extra):
            payload = json.loads(self.start_payload(update_id))
            payload["message"]["text"] = text
            payload["message"].update(extra)
            return self.post(json.dumps(payload))

        with patch.object(type(self.bot), "_api", return_value={}) as send:
            self.assertEqual(post_message("/start", 100).status_code, 200)
            self.assertEqual(post_message("First question", 101).status_code, 200)
            conversation = self.env["crm.telegram.conversation"].search(
                [("bot_id", "=", self.bot.id)]
            )
            lead = conversation.lead_id
            self.assertTrue(lead)
            self.assertIn("First question", lead.description)
            due = conversation.stale_thanks_due
            self.assertTrue(due)
            self.assertEqual(post_message("More details", 102).status_code, 200)
            self.assertEqual(conversation.stale_thanks_due, due)
            self.assertEqual(conversation.lead_id, lead)
            self.assertIn("More details", "".join(lead.message_ids.mapped("body")))
            self.assertEqual(send.call_count, 1)
            with patch.object(
                fields.Datetime, "now", return_value=due + timedelta(seconds=1)
            ):
                self.env["crm.telegram.inbox"]._cron_process()
            before = send.call_count
            self.assertEqual(post_message("Live follow-up", 103).status_code, 200)
            self.assertTrue(
                lead.message_ids.filtered(lambda m: "Live follow-up" in m.body)
            )
            self.assertEqual(send.call_count, before)
            # Duplicate delivery is acknowledged without a second chatter post.
            self.assertEqual(post_message("Live follow-up", 103).status_code, 200)
            self.assertEqual(
                len(lead.message_ids.filtered(lambda m: "Live follow-up" in m.body)), 1
            )
            lead.message_post(
                body="Immediate answer",
                message_type="comment",
                subtype_xmlid="mail.mt_comment",
            )
            self.assertEqual(send.call_count, before + 1)
            self.assertIn("Immediate answer", send.call_args.args[1]["text"])
            lead.message_post(
                body="Private note",
                message_type="comment",
                subtype_xmlid="mail.mt_note",
            )
            self.assertEqual(send.call_count, before + 1)
            self.assertEqual(conversation.lead_id, lead)
            self.assertEqual(
                self.env["crm.telegram.outbox"].search_count(
                    [("bot_id", "=", self.bot.id), ("text", "ilike", "Спасибо")]
                ),
                1,
            )

    def test_failed_live_incoming_attachment_is_retried_without_loss(self):
        with patch.object(type(self.bot), "_api", return_value={}):
            self.post(self.start_payload())
            first = json.loads(self.start_payload(101))
            first["message"]["text"] = "Initial request"
            self.post(json.dumps(first))
            conversation = self.env["crm.telegram.conversation"].search(
                [("bot_id", "=", self.bot.id)]
            )
            conversation._create_lead()
            self.env["crm.telegram.outbox"]._deliver()
        payload = json.loads(self.start_payload(102))
        payload["message"].pop("text")
        payload["message"]["caption"] = "Live photo"
        payload["message"]["photo"] = [{"file_id": "photo", "file_size": 10}]
        with patch.object(
            type(self.bot), "_download", side_effect=TelegramAPIError("Offline")
        ):
            self.assertEqual(self.post(json.dumps(payload)).status_code, 200)
        inbox = self.env["crm.telegram.inbox"].search(
            [("bot_id", "=", self.bot.id), ("update_id", "=", 102)]
        )
        self.assertFalse(inbox.processed)
        with patch.object(type(self.bot), "_download", return_value=b"photo"):
            self.env["crm.telegram.inbox"]._cron_process()
        self.assertTrue(inbox.processed)
        messages = conversation.lead_id.message_ids.filtered(
            lambda m: "Live photo" in m.body
        )
        self.assertEqual(len(messages), 1)
        self.assertEqual(len(messages.attachment_ids), 1)

    def test_archived_conversation_restarts_via_webhook(self):
        def post_message(text, update_id):
            payload = json.loads(self.start_payload(update_id))
            payload["message"]["text"] = text
            return self.post(json.dumps(payload))

        with patch.object(type(self.bot), "_api", return_value={}):
            post_message("/start", 100)
            post_message("First enquiry", 101)
            conversation = self.env["crm.telegram.conversation"].search(
                [("bot_id", "=", self.bot.id)]
            )
            conversation._create_lead()
            old = conversation.lead_id
            old.active = False
            self.assertEqual(post_message("/start", 102).status_code, 200)
            self.assertFalse(conversation.lead_id)
            self.assertFalse(conversation.stale_thanks_due)
            self.assertEqual(post_message("Second enquiry", 103).status_code, 200)
            new = conversation.lead_id
            self.assertTrue(new)
            self.assertTrue(conversation.stale_thanks_due)
            self.assertNotEqual(new, old)
            self.assertEqual(new.partner_id, old.partner_id)
            self.assertIn("Second enquiry", new.description)
            self.assertNotIn("First enquiry", new.description)
            self.assertEqual(post_message("Follow-up", 104).status_code, 200)
            self.assertEqual(
                len(new.message_ids.filtered(lambda m: "Follow-up" in m.body)), 1
            )
            self.assertFalse(old.message_ids.filtered(lambda m: "Follow-up" in m.body))
