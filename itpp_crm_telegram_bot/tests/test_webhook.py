import json
from unittest.mock import patch

from odoo.tests import HttpCase, tagged

from ..models.telegram_bot import TelegramAPIError


@tagged("post_install", "-at_install")
class TestTelegramWebhook(HttpCase):
    def setUp(self):
        super().setUp()
        team = self.env["crm.team"].create({"name": "Webhook test"})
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
