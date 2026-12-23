import base64
import io
import json
from datetime import timedelta
from unittest.mock import Mock, patch
from xml.etree import ElementTree

import requests
from PIL import Image

from odoo import fields
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import TransactionCase, tagged

from ..models.telegram_bot import TelegramAPIError, telegram_language
from ..models.telegram_queue import telegram_html_chunks


@tagged("post_install", "-at_install")
class TestTelegramBot(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.team = cls.env["crm.team"].create(
            {
                "name": "Telegram Sales",
                "company_id": cls.env.company.id,
                "use_leads": True,
            }
        )
        cls.bot = cls.env["crm.telegram.bot"].create(
            {
                "name": "Test bot",
                "token": "123:test",
                "team_id": cls.team.id,
                "welcome_en": "<p>Hello <strong>there</strong></p>",
                "welcome_ru": "<p>Здравствуйте</p>",
                "thanks_en": "<p>Thank you</p>",
                "thanks_ru": "<p>Спасибо</p>",
            }
        )
        cls.Inbox = cls.env["crm.telegram.inbox"]
        cls.Outbox = cls.env["crm.telegram.outbox"]
        cls.Conversation = cls.env["crm.telegram.conversation"]

    def update(self, text="hello", user_id=1234567890123, language="en", **extra):
        self._update_id = getattr(self, "_update_id", 0) + 1
        message = {
            "message_id": self._update_id,
            "date": 1700000000,
            "from": {
                "id": user_id,
                "first_name": "First",
                "last_name": "Last",
                "language_code": language,
            },
            "chat": {"id": user_id, "type": "private"},
            "text": text,
        }
        message.update(extra)
        return {"update_id": self._update_id, "message": message}

    def receive(self, text="hello", **kwargs):
        update = self.update(text, **kwargs)
        self.Inbox._accept(self.bot, update)
        inbox = self.Inbox.search(
            [("bot_id", "=", self.bot.id), ("update_id", "=", update["update_id"])]
        )
        inbox._process()
        return inbox

    def start_collecting(self, language="en"):
        self.receive("/start source", language=language)
        inbox = self.receive("one", language=language)
        conversation = inbox.conversation_id
        due = conversation.stale_thanks_due
        with patch.object(type(self.bot), "_api", return_value={}):
            with patch.object(fields.Datetime, "now", return_value=due):
                self.Inbox._cron_process()
        return conversation

    def expire(self, conversation):
        conversation.deadline = fields.Datetime.now() - timedelta(seconds=1)

    def test_language_selection(self):
        for code in (
            "ru",
            "be",
            "kk",
            "ky",
            "uz",
            "tg",
            "tk",
            "hy",
            "az",
            "RU-RU",
            "kk-KZ",
        ):
            self.assertEqual(telegram_language(code), "ru")
        for code in (None, "", "en", "uk", "de-DE"):
            self.assertEqual(telegram_language(code), "en")

    def test_created_lead_exposes_linked_customer_in_form(self):
        conversation = self.start_collecting()
        self.expire(conversation)
        conversation._create_lead()
        lead = conversation.lead_id
        self.assertEqual(lead.partner_id, conversation.partner_id)
        self.assertTrue(lead.partner_id.exists())
        user = (
            self.env["res.users"]
            .with_context(no_reset_password=True)
            .create(
                {
                    "name": "Telegram salesperson",
                    "login": "telegram_customer_reader",
                    "groups_id": [
                        (6, 0, [self.env.ref("sales_team.group_sale_salesman").id])
                    ],
                }
            )
        )
        view = lead.with_user(user).fields_view_get(view_type="form")
        arch = ElementTree.fromstring(view["arch"])
        customer = arch.find(".//group[@name='lead_partner']/field[@name='partner_id']")
        self.assertIsNotNone(customer)
        self.assertFalse(json.loads(customer.get("modifiers", "{}")).get("invisible"))
        self.assertEqual(customer.get("widget"), "res_partner_many2one")
        self.assertEqual(customer.get("string"), "Customer")
        self.assertEqual(view["fields"]["partner_id"]["relation"], "res.partner")
        self.assertEqual(
            lead.with_user(user).read(["partner_id"])[0]["partner_id"][0],
            conversation.partner_id.id,
        )

    def test_contact_form_telegram_id_has_own_labeled_row_after_mobile(self):
        view = self.env["res.partner"].fields_view_get(view_type="form")
        arch = ElementTree.fromstring(view["arch"])
        parents = {child: parent for parent in arch.iter() for child in parent}
        telegram = arch.find(".//field[@name='telegram_id']")
        self.assertIsNotNone(telegram)
        group = parents[telegram]
        self.assertEqual(group.tag, "group")
        self.assertNotEqual(telegram.get("nolabel"), "1")
        self.assertEqual(view["fields"]["telegram_id"]["string"], "Telegram ID")
        mobile = arch.find(".//field[@name='mobile']")
        row = mobile
        while parents[row] is not group:
            row = parents[row]
        children = list(group)
        self.assertIs(children[children.index(row) + 1], telegram)

    def test_requires_start_and_ignores_groups(self):
        self.receive("before start")
        self.receive("/start", chat={"id": -123, "type": "group"})
        self.assertFalse(self.Conversation.search([("bot_id", "=", self.bot.id)]))
        self.assertFalse(self.Outbox.search([("bot_id", "=", self.bot.id)]))
        start = self.receive("/start@test_bot campaign", language="kk-KZ")
        self.assertEqual(start.conversation_id.language, "ru")
        self.assertFalse(start.conversation_id.deadline)
        self.assertIn(
            "Здравствуйте", self.Outbox.search([("bot_id", "=", self.bot.id)]).text
        )

    def test_first_message_creates_lead_and_followups_go_to_chatter(self):
        self.receive("/start source")
        first_message = self.receive("one")
        conversation = first_message.conversation_id
        lead = conversation.lead_id
        self.assertTrue(lead)
        self.assertIn("one", lead.description)
        self.assertEqual(lead.team_id, self.team)
        self.assertEqual(lead.partner_id.telegram_id, "1234567890123")
        self.assertEqual(lead.partner_id.name, "First Last (TG id 1234567890123)")
        thanks = self.Outbox.search(
            [("bot_id", "=", self.bot.id), ("text", "ilike", "Thank you")]
        )
        self.assertFalse(thanks)
        due = first_message.create_date + timedelta(minutes=3)
        self.assertEqual(conversation.stale_thanks_due, due)
        with patch.object(type(self.bot), "_api", return_value={}) as api:
            with patch.object(fields.Datetime, "now", return_value=due):
                self.Inbox._cron_process()
        thanks = self.Outbox.search(
            [("bot_id", "=", self.bot.id), ("text", "ilike", "Thank you")]
        )
        self.assertEqual(len(thanks), 1)
        self.receive("two <unsafe>")
        self.assertNotIn("two &lt;unsafe&gt;", lead.description)
        self.assertIn("two &lt;unsafe&gt;", "".join(lead.message_ids.mapped("body")))
        self.assertEqual(conversation.lead_id, lead)
        self.assertEqual(
            len(
                lead.message_ids.filtered(
                    lambda msg: msg.subtype_id == self.env.ref("mail.mt_comment")
                )
            ),
            2,
        )
        self.assertTrue(thanks.sent)
        self.assertTrue(api.called)

    def test_reuse_contact_and_russian_thanks(self):
        partner = self.env["res.partner"].create(
            {"name": "Existing", "telegram_id": "1234567890123"}
        )
        conversation = self.start_collecting(language="az")
        self.expire(conversation)
        conversation._create_lead()
        self.assertEqual(conversation.lead_id.partner_id, partner)
        self.assertEqual(
            self.Outbox.search_count(
                [("text", "ilike", "Спасибо"), ("bot_id", "=", self.bot.id)]
            ),
            1,
        )

    def test_first_message_is_posted_once_when_lead_is_created(self):
        self.receive("/start")
        inbox = self.receive("one")
        conversation = inbox.conversation_id
        lead = conversation.lead_id
        self.assertIn("one", lead.description)
        self.assertFalse(
            self.Outbox.search(
                [("bot_id", "=", self.bot.id), ("text", "ilike", "Thank you")]
            )
        )
        self.assertEqual(
            conversation.stale_thanks_due,
            inbox.create_date + timedelta(minutes=3),
        )
        with patch.object(type(self.bot), "_api", return_value={}) as api:
            with patch.object(
                fields.Datetime,
                "now",
                return_value=conversation.stale_thanks_due,
            ):
                self.Inbox._cron_process()
            self.assertTrue(api.called)
        matches = lead.message_ids.filtered(lambda msg: "one" in msg.body)
        self.assertEqual(len(matches), 1)

    def test_duplicate_updates_and_no_duplicate_lead(self):
        payload = self.update("/start")
        self.Inbox._accept(self.bot, payload)
        self.Inbox._accept(self.bot, payload)
        self.assertEqual(self.Inbox.search_count([("bot_id", "=", self.bot.id)]), 1)
        with patch.object(type(self.bot), "_api", return_value={}):
            self.Inbox._cron_process()
        conversation = self.receive("request").conversation_id
        self.expire(conversation)
        with patch.object(type(self.bot), "_api", return_value={}):
            self.Inbox._cron_process()
            lead = conversation.lead_id
            self.Inbox._cron_process()
        self.assertEqual(conversation.lead_id, lead)
        self.assertEqual(
            self.env["crm.lead"].search_count([("team_id", "=", self.team.id)]), 1
        )

    def test_chatter_public_only_team_gate_and_no_echo(self):
        conversation = self.start_collecting()
        self.expire(conversation)
        conversation._create_lead()
        lead = conversation.lead_id
        count = self.Outbox.search_count([])
        lead.message_post(
            body="Private", message_type="comment", subtype_xmlid="mail.mt_note"
        )
        self.assertEqual(self.Outbox.search_count([]), count)
        attachment = self.env["ir.attachment"].create(
            {
                "name": "reply.txt",
                "datas": base64.b64encode(b"reply"),
                "res_model": "crm.lead",
                "res_id": lead.id,
            }
        )
        with patch.object(type(self.bot), "_api", return_value={}) as send:
            lead.message_post(
                body="<p>Public reply</p>",
                message_type="comment",
                subtype_xmlid="mail.mt_comment",
                attachment_ids=attachment.ids,
            )
        self.assertTrue(send.called)
        self.assertEqual(self.Outbox.search_count([]), count + 2)
        document = self.Outbox.search([("attachment_id", "=", attachment.id)])
        self.assertEqual(document.method, "sendDocument")
        self.receive("incoming reply")
        self.assertEqual(self.Outbox.search_count([]), count + 2)
        lead.team_id = self.env["crm.team"].create({"name": "Another team"})
        lead.message_post(
            body="Other team", message_type="comment", subtype_xmlid="mail.mt_comment"
        )
        self.assertEqual(self.Outbox.search_count([]), count + 2)

    def test_retry_failure_retains_lead_and_order(self):
        conversation = self.start_collecting()
        self.bot._queue_text(conversation.chat_id, "<p>Retry me</p>")
        with patch.object(
            type(self.bot), "_api", side_effect=TelegramAPIError("Unavailable")
        ) as api:
            self.Inbox._cron_process()
        self.assertTrue(conversation.lead_id)
        self.assertEqual(api.call_count, 1)
        items = self.Outbox.search(
            [("bot_id", "=", self.bot.id), ("text", "ilike", "Retry me")]
        )
        self.assertFalse(any(items.mapped("sent")))
        self.assertEqual(items[0].attempts, 1)
        items[0].next_attempt = False
        with patch.object(type(self.bot), "_api", return_value={}):
            self.Inbox._cron_process()
        self.assertTrue(all(items.mapped("sent")))

    def test_media_incoming_and_large_file_marker(self):
        conversation = self.start_collecting()
        with patch.object(type(self.bot), "_download", return_value=b"photo content"):
            self.receive(
                "",
                photo=[{"file_id": "photo", "file_size": 10}],
                caption="Photo caption",
            )
            self.receive(
                "",
                document={
                    "file_id": "large",
                    "file_name": "huge.pdf",
                    "file_size": 21 * 1024 * 1024,
                },
            )
        lead = conversation.lead_id
        chatter = "\n".join(lead.message_ids.mapped("body"))
        self.assertIn("Photo caption", chatter)
        self.assertIn("20 MB", chatter)
        attachment = self.env["ir.attachment"].search(
            [("res_model", "=", "crm.lead"), ("res_id", "=", lead.id)]
        )
        self.assertEqual(len(attachment), 1)
        self.assertEqual(base64.b64decode(attachment.datas), b"photo content")

    def receive_media(self, conversation, content, **message):
        """Receive one message; return its attachments and requested file ID."""
        known = conversation.lead_id.message_ids
        with patch.object(
            type(self.bot), "_download", return_value=content
        ) as download:
            self.receive("", **message)
        download.assert_called_once()
        posted = conversation.lead_id.message_ids - known
        return posted.attachment_ids, download.call_args.args[0]

    def test_voice_is_attached_as_original_ogg(self):
        attachment, file_id = self.receive_media(
            self.start_collecting(),
            b"OggS voice",
            voice={"file_id": "voice", "mime_type": "audio/ogg", "duration": 2},
        )
        self.assertEqual(file_id, "voice")
        self.assertEqual(len(attachment), 1)
        self.assertRegex(attachment.name, r"^voice_\d+\.ogg$")
        self.assertEqual(attachment.mimetype, "audio/ogg")
        self.assertEqual(base64.b64decode(attachment.datas), b"OggS voice")

    def test_unconvertible_sticker_keeps_original_file(self):
        logger = "odoo.addons.itpp_crm_telegram_bot.models.telegram_media"
        with self.assertLogs(logger, "WARNING"):
            sticker, _file_id = self.receive_media(
                self.start_collecting(), b"broken", sticker={"file_id": "sticker"}
            )
        self.assertRegex(sticker.name, r"^sticker_\d+\.webp$")
        self.assertEqual(base64.b64decode(sticker.datas), b"broken")

    def test_stickers_are_attached_as_png_images(self):
        conversation = self.start_collecting()
        output = io.BytesIO()
        Image.new("RGBA", (64, 32), (255, 0, 0, 128)).save(output, format="WEBP")
        webp = output.getvalue()
        self.assertEqual(webp[8:12], b"WEBP")
        for sticker, expected_file in (
            ({"file_id": "static"}, "static"),
            (
                {"file_id": "a", "is_animated": True, "thumbnail": {"file_id": "at"}},
                "at",
            ),
            ({"file_id": "v", "is_video": True, "thumb": {"file_id": "vt"}}, "vt"),
        ):
            attachment, file_id = self.receive_media(
                conversation, webp, sticker=sticker
            )
            self.assertEqual(file_id, expected_file)
            self.assertEqual(len(attachment), 1)
            self.assertRegex(attachment.name, r"^sticker_\d+\.png$")
            self.assertEqual(attachment.mimetype, "image/png")
            with Image.open(io.BytesIO(base64.b64decode(attachment.datas))) as image:
                self.assertEqual(image.format, "PNG")
                self.assertEqual(image.size, (64, 32))
                self.assertAlmostEqual(image.getpixel((5, 5))[3], 128, delta=2)

    def test_gif_is_attached_once_as_file(self):
        # Telegram sends both keys for every GIF.
        media = {
            "file_id": "gif",
            "file_name": "funny.gif.mp4",
            "mime_type": "video/mp4",
        }
        attachment, file_id = self.receive_media(
            self.start_collecting(), b"mp4 content", animation=media, document=media
        )
        self.assertEqual(file_id, "gif")
        self.assertEqual(len(attachment), 1)
        self.assertEqual(attachment.name, "funny.gif.mp4")
        self.assertEqual(base64.b64decode(attachment.datas), b"mp4 content")

    def test_thank_you_delay_is_configurable(self):
        self.assertEqual(self.bot.thanks_delay_minutes, 3)
        self.bot.thanks_delay_minutes = 10
        self.receive("/start")
        inbox = self.receive("one")
        conversation = inbox.conversation_id
        due = inbox.create_date + timedelta(minutes=10)
        self.assertEqual(conversation.stale_thanks_due, due)
        self.assertTrue(conversation.lead_id)
        thanks = [("bot_id", "=", self.bot.id), ("text", "ilike", "Thank you")]
        with patch.object(type(self.bot), "_api", return_value={}):
            for now, count in ((due - timedelta(seconds=1), 0), (due, 1)):
                with patch.object(fields.Datetime, "now", return_value=now):
                    self.Inbox._cron_process()
                self.assertEqual(self.Outbox.search_count(thanks), count)
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            self.bot.thanks_delay_minutes = -1

    def test_pending_inbox_processing_retries_lead_creation(self):
        self.receive("/start")
        payload = self.update("queued")
        self.Inbox._accept(self.bot, payload)
        with patch.object(
            type(self.Inbox), "_process", side_effect=ValueError("broken")
        ):
            self.Inbox._cron_process()
        self.assertFalse(
            self.Conversation.search(
                [
                    ("bot_id", "=", self.bot.id),
                    ("chat_id", "=", str(payload["message"]["chat"]["id"])),
                ]
            ).lead_id
        )
        queued = self.Inbox.search(
            [("bot_id", "=", self.bot.id), ("update_id", "=", payload["update_id"])]
        )
        self.assertTrue(queued.error)
        with patch.object(type(self.bot), "_api", return_value={}):
            self.Inbox._cron_process()
        self.assertTrue(queued.conversation_id.lead_id)

    def test_rich_text_and_long_messages(self):
        chunks = telegram_html_chunks(
            "<p><strong>Hello &amp; welcome</strong><br/>"
            '<a href="https://example.com">Link</a><img src="x"/></p>'
        )
        self.assertIn("<b>Hello &amp; welcome</b>", chunks[0])
        self.assertNotIn("<p>", chunks[0])
        self.assertIn('<a href="https://example.com">Link</a>', chunks[0])
        long = "Hello & 😀 " * 1500
        chunks = telegram_html_chunks(
            "<p><strong>%s</strong></p>" % long.replace("&", "&amp;")
        )
        self.assertGreater(len(chunks), 1)
        restored = ""
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 3500)
            restored += "".join(
                ElementTree.fromstring("<root>" + chunk + "</root>").itertext()
            )
        self.assertEqual(restored.strip(), long.strip())
        self.assertFalse(telegram_html_chunks("<p><br/></p>"))

    def test_configuration_and_access(self):
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.bot.stale_days = -1
        partner = self.env["res.partner"].create({"name": "Contact"})
        with self.assertRaises(ValidationError), self.cr.savepoint():
            partner.telegram_id = "@username"
        user = (
            self.env["res.users"]
            .with_context(no_reset_password=True)
            .create(
                {
                    "name": "Salesperson",
                    "login": "telegram_sales_test",
                    "groups_id": [
                        (6, 0, [self.env.ref("sales_team.group_sale_salesman").id])
                    ],
                }
            )
        )
        with self.assertRaises(AccessError):
            self.bot.with_user(user).read(["token"])
        with self.assertRaises(AccessError):
            self.Inbox.with_user(user).create(
                {"bot_id": self.bot.id, "update_id": 500, "payload": "{}"}
            )

    def test_api_errors_do_not_leak_token(self):
        target = "odoo.addons.itpp_crm_telegram_bot.models.telegram_bot.requests.post"
        with patch(target, side_effect=requests.Timeout("secret token in URL")):
            with self.assertRaises(TelegramAPIError) as caught:
                self.bot._api("sendMessage", {})
        self.assertNotIn("secret", str(caught.exception))
        response = Mock(status_code=429)
        response.json.return_value = {
            "ok": False,
            "error_code": 429,
            "description": self.bot.token,
        }
        with patch(target, return_value=response):
            with self.assertRaises(TelegramAPIError) as caught:
                self.bot._api("sendMessage", {})
        self.assertNotIn(self.bot.token, str(caught.exception))
        response.status_code = 200
        response.json.return_value = {"ok": True, "result": {"message_id": 4}}
        with patch(target, return_value=response) as post:
            self.assertEqual(
                self.bot._api("sendMessage", {"text": "Hi"}), {"message_id": 4}
            )
        self.assertEqual(post.call_args.kwargs["json"], {"text": "Hi"})

    def test_blocked_chat_backlog_does_not_starve_another_user(self):
        self.Outbox.create(
            [
                {
                    "bot_id": self.bot.id,
                    "chat_id": "blocked",
                    "method": "sendMessage",
                    "text": "Waiting",
                    "next_attempt": fields.Datetime.now() + timedelta(hours=1),
                }
                for number in range(101)
            ]
        )
        other = self.Outbox.create(
            {
                "bot_id": self.bot.id,
                "chat_id": "other",
                "method": "sendMessage",
                "text": "Hi",
            }
        )
        with patch.object(type(self.bot), "_api", return_value={}) as api:
            self.Outbox._deliver()
        self.assertTrue(other.sent)
        self.assertEqual(api.call_count, 1)

    def test_salesperson_can_reply_without_access_to_bot_models(self):
        conversation = self.start_collecting()
        self.expire(conversation)
        conversation._create_lead()
        user = (
            self.env["res.users"]
            .with_context(no_reset_password=True)
            .create(
                {
                    "name": "Telegram salesperson",
                    "login": "telegram_reply_salesperson",
                    "email": "salesperson@example.invalid",
                    "groups_id": [
                        (6, 0, [self.env.ref("sales_team.group_sale_salesman").id])
                    ],
                }
            )
        )
        lead = conversation.lead_id
        lead.write({"user_id": user.id, "team_id": self.team.id})
        before = self.Outbox.search_count([])
        with patch.object(type(self.bot), "_api", return_value={}) as send:
            lead.with_user(user).message_post(
                body="Sales reply",
                message_type="comment",
                subtype_xmlid="mail.mt_comment",
            )
        self.assertTrue(send.called)
        self.assertEqual(self.Outbox.search_count([]), before + 1)
        with self.assertRaises(AccessError):
            self.bot.with_user(user).read(["token"])

    def test_contact_matching_is_company_scoped(self):
        company = self.env["res.company"].create({"name": "Other Telegram company"})
        other_partner = self.env["res.partner"].create(
            {
                "name": "Other company contact",
                "telegram_id": "1234567890123",
                "company_id": company.id,
            }
        )
        conversation = self.start_collecting()
        self.expire(conversation)
        conversation._create_lead()
        self.assertNotEqual(conversation.partner_id, other_partner)
        self.assertEqual(conversation.partner_id.company_id, self.bot.company_id)

    def test_immediate_start_preserves_earlier_chat_messages(self):
        self.receive("/start")
        previous = self.update("Earlier enquiry")
        self.Inbox._accept(self.bot, previous)
        start = self.update("/start")
        self.Inbox._accept(self.bot, start)
        with patch.object(type(self.bot), "_api", return_value={}):
            self.Inbox._process_webhook(self.bot, start)
        earlier = self.Inbox.search(
            [("bot_id", "=", self.bot.id), ("update_id", "=", previous["update_id"])]
        )
        self.assertTrue(earlier.processed)
        self.assertTrue(earlier.conversation_id.lead_id)
        self.assertTrue(earlier.bundled)

    def test_immediate_start_does_not_deliver_other_chats(self):
        other = self.Outbox.create(
            {
                "bot_id": self.bot.id,
                "chat_id": "other",
                "method": "sendMessage",
                "text": "Queued",
            }
        )
        start = self.update("/start")
        self.Inbox._accept(self.bot, start)
        with patch.object(type(self.bot), "_api", return_value={}) as send:
            self.Inbox._process_webhook(self.bot, start)
        self.assertEqual(send.call_count, 1)
        self.assertFalse(other.sent)

    def test_immediate_start_after_lead_creation_repeats_welcome(self):
        conversation = self.start_collecting()
        self.expire(conversation)
        conversation._create_lead()
        with patch.object(type(self.bot), "_api", return_value={}):
            self.Outbox._deliver()
        start = self.update("/start")
        self.Inbox._accept(self.bot, start)
        with patch.object(type(self.bot), "_api", return_value={}) as send:
            self.Inbox._process_webhook(self.bot, start)
        self.assertEqual(send.call_count, 1)
        self.assertIn("Hello", send.call_args.args[1]["text"])
        self.assertEqual(
            len(
                conversation.lead_id.message_ids.filtered(
                    lambda msg: "/start" in msg.body
                )
            ),
            1,
        )

    def test_returning_user_gets_updated_welcome_without_new_lead_or_thanks(self):
        conversation = self.start_collecting()
        self.expire(conversation)
        conversation._create_lead()
        lead = conversation.lead_id
        with patch.object(type(self.bot), "_api", return_value={}):
            self.Outbox._deliver()
        self.bot.welcome_en = "<p>Updated English welcome</p>"
        self.bot.welcome_ru = "<p>Обновлённое приветствие</p>"
        for language, expected in [
            ("en", "Updated English welcome"),
            ("kk-KZ", "Обновлённое приветствие"),
        ]:
            update = self.update("/start@test_bot campaign", language=language)
            self.Inbox._accept(self.bot, update)
            with patch.object(type(self.bot), "_api", return_value={}) as send:
                self.Inbox._process_webhook(self.bot, update)
                self.Inbox._process_webhook(self.bot, update)
            self.assertEqual(send.call_count, 1)
            self.assertIn(expected, send.call_args.args[1]["text"])
        self.receive("Another question")
        self.assertEqual(conversation.lead_id, lead)
        self.assertEqual(
            self.env["crm.lead"].search_count([("team_id", "=", self.team.id)]), 1
        )
        self.assertEqual(
            self.Outbox.search_count(
                [("bot_id", "=", self.bot.id), ("text", "ilike", "Thank you")]
            ),
            1,
        )
        self.assertIn("Another question", "".join(lead.message_ids.mapped("body")))

    def test_stale_return_sends_one_delayed_thank_you_on_existing_lead(self):
        self.bot.stale_days = 1
        self.bot.stale_hours = 2
        conversation = self.start_collecting()
        self.expire(conversation)
        conversation._create_lead()
        lead = conversation.lead_id
        history = conversation.inbox_ids
        self.env.cr.execute(
            "UPDATE crm_telegram_inbox SET create_date = %s WHERE id IN %s",
            [fields.Datetime.now() - timedelta(hours=51), tuple(history.ids)],
        )
        history.invalidate_cache(["create_date"])
        self.Outbox.search([("bot_id", "=", self.bot.id)]).write({"sent": True})

        first = self.receive("Back after a break", language="ru")
        due = first.create_date + timedelta(minutes=3)
        self.assertEqual(conversation.stale_thanks_due, due)
        self.assertIn("Back after a break", "".join(lead.message_ids.mapped("body")))
        self.receive("Another message", language="ru")
        self.assertEqual(conversation.stale_thanks_due, due)
        self.assertEqual(conversation.lead_id, lead)
        with patch.object(type(self.bot), "_api", return_value={}) as api:
            with patch.object(
                fields.Datetime, "now", return_value=due - timedelta(seconds=1)
            ):
                self.Inbox._cron_process()
                api.assert_not_called()
            with patch.object(
                fields.Datetime, "now", return_value=due + timedelta(seconds=1)
            ):
                self.Inbox._cron_process()
                self.Inbox._cron_process()
                api.assert_called_once()
                self.assertIn("Спасибо", api.call_args.args[1]["text"])
        self.assertFalse(conversation.stale_thanks_due)

    def test_recent_return_does_not_schedule_thank_you(self):
        self.bot.stale_days = 7
        conversation = self.start_collecting()
        self.expire(conversation)
        conversation._create_lead()
        self.receive("Still active")
        self.assertFalse(conversation.stale_thanks_due)

    def test_staff_reply_cancels_pending_stale_thank_you(self):
        self.bot.stale_days = 7
        conversation = self.start_collecting()
        self.expire(conversation)
        conversation._create_lead()
        history = conversation.inbox_ids
        self.env.cr.execute(
            "UPDATE crm_telegram_inbox SET create_date = %s WHERE id IN %s",
            [fields.Datetime.now() - timedelta(days=8), tuple(history.ids)],
        )
        history.invalidate_cache(["create_date"])
        self.Outbox.search([("bot_id", "=", self.bot.id)]).write({"sent": True})

        first = self.receive("Back after a break")
        due = first.create_date + timedelta(minutes=3)
        self.assertEqual(conversation.stale_thanks_due, due)
        with patch.object(type(self.bot), "_api", return_value={}) as api:
            conversation.lead_id.message_post(
                body="An agent is already helping",
                message_type="comment",
                subtype_xmlid="mail.mt_comment",
            )
            self.assertFalse(conversation.stale_thanks_due)
            self.assertTrue(api.called)
            api.reset_mock()
            with patch.object(
                fields.Datetime, "now", return_value=due + timedelta(seconds=1)
            ):
                self.Inbox._cron_process()
            api.assert_not_called()

    def test_stale_interval_cannot_be_negative(self):
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            self.bot.stale_days = -1
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            self.bot.stale_hours = 24

    def test_hours_only_stale_interval_is_enabled(self):
        self.bot.stale_hours = 2
        conversation = self.start_collecting()
        history = conversation.inbox_ids
        self.env.cr.execute(
            "UPDATE crm_telegram_inbox SET create_date = %s WHERE id IN %s",
            [fields.Datetime.now() - timedelta(hours=3), tuple(history.ids)],
        )
        history.invalidate_cache(["create_date"])
        inbox = self.receive("After two hours")
        self.assertEqual(
            conversation.stale_thanks_due,
            inbox.create_date + timedelta(minutes=3),
        )

    def test_failed_live_chatter_reply_is_saved_and_retried(self):
        conversation = self.start_collecting()
        self.expire(conversation)
        conversation._create_lead()
        with patch.object(type(self.bot), "_api", return_value={}):
            self.Outbox._deliver()
        with patch.object(
            type(self.bot), "_api", side_effect=TelegramAPIError("Offline")
        ):
            message = conversation.lead_id.message_post(
                body="Live reply",
                message_type="comment",
                subtype_xmlid="mail.mt_comment",
            )
        self.assertTrue(message.exists())
        outgoing = self.Outbox.search([("text", "ilike", "Live reply")])
        self.assertEqual(len(outgoing), 1)
        self.assertFalse(outgoing.sent)
        self.assertEqual(outgoing.attempts, 1)
        outgoing.next_attempt = False
        with patch.object(type(self.bot), "_api", return_value={}):
            self.Inbox._cron_process()
        self.assertTrue(outgoing.sent)

    def test_unexpected_live_delivery_error_keeps_chatter_and_queue(self):
        conversation = self.start_collecting()
        self.expire(conversation)
        conversation._create_lead()
        with patch.object(
            type(self.Outbox), "_deliver", side_effect=ValueError("Temporary")
        ):
            message = conversation.lead_id.message_post(
                body="Keep this reply",
                message_type="comment",
                subtype_xmlid="mail.mt_comment",
            )
        self.assertTrue(message.exists())
        outgoing = self.Outbox.search([("text", "ilike", "Keep this reply")])
        self.assertEqual(len(outgoing), 1)
        self.assertFalse(outgoing.sent)

    def test_archived_lead_restarts_collection_and_reuses_contact(self):
        conversation = self.start_collecting()
        self.expire(conversation)
        conversation._create_lead()
        old_lead = conversation.lead_id
        partner = conversation.partner_id
        old_count = len(old_lead.message_ids)
        old_lead.active = False
        start = self.update("/start")
        self.Inbox._accept(self.bot, start)
        with patch.object(type(self.bot), "_api", return_value={}) as send:
            self.Inbox._process_webhook(self.bot, start)
        self.assertTrue(send.called)
        self.assertFalse(conversation.lead_id)
        self.assertFalse(conversation.deadline)
        self.assertEqual(conversation.partner_id, partner)
        self.assertEqual(len(old_lead.message_ids), old_count)
        self.receive("New enquiry")
        new_lead = conversation.lead_id
        self.assertTrue(new_lead)
        due = conversation.stale_thanks_due
        self.assertTrue(due)
        self.receive("More new details")
        self.receive("/start")
        with patch.object(type(self.bot), "_api", return_value={}):
            with patch.object(fields.Datetime, "now", return_value=due):
                self.Inbox._cron_process()
        self.assertEqual(conversation.lead_id, new_lead)
        self.assertNotEqual(new_lead, old_lead)
        self.assertTrue(new_lead.active)
        self.assertFalse(old_lead.active)
        self.assertEqual(new_lead.partner_id, partner)
        self.assertIn("New enquiry", new_lead.description)
        self.assertIn("More new details", "".join(new_lead.message_ids.mapped("body")))
        self.assertNotIn("one", new_lead.description)
        self.assertEqual(
            self.env["res.partner"].search_count(
                [("telegram_id", "=", partner.telegram_id)]
            ),
            1,
        )
        self.assertEqual(
            self.Outbox.search_count(
                [("bot_id", "=", self.bot.id), ("text", "ilike", "Thank you")]
            ),
            2,
        )
        self.receive("Live on the new lead")
        self.assertTrue(
            new_lead.message_ids.filtered(lambda m: "Live on the new lead" in m.body)
        )
        self.assertFalse(
            old_lead.message_ids.filtered(lambda m: "Live on the new lead" in m.body)
        )

    def test_archived_lead_regular_message_creates_new_lead_immediately(self):
        conversation = self.start_collecting()
        old_lead = conversation.lead_id
        old_lead.active = False
        inbox = self.receive("New question without start")
        new_lead = conversation.lead_id
        self.assertTrue(new_lead)
        self.assertNotEqual(new_lead, old_lead)
        self.assertTrue(inbox.bundled)
        self.assertIn("New question without start", new_lead.description)
        self.assertFalse(
            old_lead.message_ids.filtered(
                lambda msg: "New question without start" in msg.body
            )
        )

    def test_archived_lead_chatter_is_not_relayed(self):
        conversation = self.start_collecting()
        self.expire(conversation)
        conversation._create_lead()
        lead = conversation.lead_id
        lead.active = False
        before = self.Outbox.search_count([])
        with patch.object(type(self.bot), "_api", return_value={}) as send:
            lead.message_post(
                body="Archived lead reply",
                message_type="comment",
                subtype_xmlid="mail.mt_comment",
            )
        self.assertFalse(send.called)
        self.assertEqual(self.Outbox.search_count([]), before)

    def test_telegram_contact_has_no_duplicate_email_but_other_notifications_remain(
        self,
    ):
        conversation = self.start_collecting()
        self.expire(conversation)
        conversation._create_lead()
        lead = conversation.lead_id
        partner = conversation.partner_id
        partner.email = "telegram@example.invalid"
        other = self.env["res.partner"].create(
            {"name": "Email recipient", "email": "other@example.invalid"}
        )
        colleague = (
            self.env["res.users"]
            .with_context(no_reset_password=True)
            .create(
                {
                    "name": "Inbox colleague",
                    "login": "telegram_inbox_colleague",
                    "email": "colleague@example.invalid",
                    "notification_type": "inbox",
                    "groups_id": [(6, 0, [self.env.ref("base.group_user").id])],
                }
            )
        )
        recipients = [partner.id, other.id, colleague.partner_id.id]
        lead.message_subscribe(partner_ids=recipients)
        with patch.object(type(self.bot), "_api", return_value={}) as send:
            message = lead.with_context(mail_notify_force_send=False).message_post(
                body="Telegram channel reply",
                message_type="comment",
                subtype_xmlid="mail.mt_comment",
                partner_ids=recipients,
            )
        self.assertTrue(send.called)
        notifications = self.env["mail.notification"].search(
            [("mail_message_id", "=", message.id)]
        )
        self.assertFalse(
            notifications.filtered(
                lambda n: n.res_partner_id == partner and n.notification_type == "email"
            )
        )
        self.assertTrue(
            notifications.filtered(
                lambda n: n.res_partner_id == other and n.notification_type == "email"
            )
        )
        self.assertTrue(
            notifications.filtered(
                lambda n: n.res_partner_id == colleague.partner_id
                and n.notification_type == "inbox"
            )
        )
        self.assertFalse(
            self.env["mail.mail"].search(
                [
                    ("mail_message_id", "=", message.id),
                    ("recipient_ids", "in", partner.ids),
                ]
            )
        )

    def test_failed_telegram_delivery_does_not_fall_back_to_email(self):
        conversation = self.start_collecting()
        self.expire(conversation)
        conversation._create_lead()
        with patch.object(type(self.bot), "_api", return_value={}):
            self.Outbox._deliver()
        partner = conversation.partner_id
        partner.email = "telegram@example.invalid"
        with patch.object(
            type(self.bot), "_api", side_effect=TelegramAPIError("Offline")
        ):
            message = conversation.lead_id.with_context(
                mail_notify_force_send=False
            ).message_post(
                body="Retry via Telegram",
                message_type="comment",
                subtype_xmlid="mail.mt_comment",
                partner_ids=partner.ids,
            )
        self.assertFalse(
            self.env["mail.notification"].search(
                [
                    ("mail_message_id", "=", message.id),
                    ("res_partner_id", "=", partner.id),
                    ("notification_type", "=", "email"),
                ]
            )
        )
        outgoing = self.Outbox.search([("text", "ilike", "Retry via Telegram")])
        self.assertFalse(outgoing.sent)
        self.assertEqual(outgoing.attempts, 1)
        self.assertTrue(outgoing.error)

    def test_other_team_keeps_normal_contact_email(self):
        conversation = self.start_collecting()
        self.expire(conversation)
        conversation._create_lead()
        lead = conversation.lead_id
        lead.team_id = self.env["crm.team"].create({"name": "Email team"})
        partner = conversation.partner_id
        partner.email = "normal@example.invalid"
        with patch.object(type(self.bot), "_api", return_value={}) as send:
            message = lead.with_context(mail_notify_force_send=False).message_post(
                body="Normal email reply",
                message_type="comment",
                subtype_xmlid="mail.mt_comment",
                partner_ids=partner.ids,
            )
        self.assertFalse(send.called)
        self.assertTrue(
            self.env["mail.notification"].search(
                [
                    ("mail_message_id", "=", message.id),
                    ("res_partner_id", "=", partner.id),
                    ("notification_type", "=", "email"),
                ]
            )
        )

    def test_bot_rejects_pipeline_only_team_on_create_and_write(self):
        pipeline = self.env["crm.team"].create(
            {"name": "Pipeline only", "use_leads": False}
        )
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.bot.team_id = pipeline
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.env["crm.telegram.bot"].create(
                {"token": "99:pipeline", "team_id": pipeline.id}
            )
        self.assertEqual(self.bot.team_id, self.team)
        self.assertTrue(self.bot.team_id.use_leads)

    def test_team_selector_only_offers_leads_teams_in_allowed_company(self):
        from odoo.tools.safe_eval import safe_eval

        shared = self.env["crm.team"].create(
            {"name": "Shared leads", "use_leads": True, "company_id": False}
        )
        pipeline = self.env["crm.team"].create(
            {"name": "Pipeline", "use_leads": False, "company_id": self.env.company.id}
        )
        company = self.env["res.company"].create({"name": "Another company"})
        other = self.env["crm.team"].create(
            {
                "name": "Other company's leads",
                "use_leads": True,
                "company_id": company.id,
            }
        )
        domain = safe_eval(
            self.bot._fields["team_id"].domain, {"company_id": self.bot.company_id.id}
        )
        available = self.env["crm.team"].sudo().search(domain)
        self.assertIn(self.team, available)
        self.assertIn(shared, available)
        self.assertNotIn(pipeline, available)
        self.assertNotIn(other, available)

    def test_chat_id_reflects_link_and_is_visible_to_salesperson(self):
        conversation = self.start_collecting()
        self.expire(conversation)
        conversation._create_lead()
        lead = conversation.lead_id
        self.assertEqual(lead.telegram_chat_id, conversation.chat_id)
        other = self.env["crm.lead"].create(
            {
                "name": "Same customer, no Telegram link",
                "type": "lead",
                "partner_id": conversation.partner_id.id,
                "team_id": self.team.id,
            }
        )
        self.assertFalse(other.telegram_chat_id)
        user = (
            self.env["res.users"]
            .with_context(no_reset_password=True)
            .create(
                {
                    "name": "Chat ID reader",
                    "login": "telegram_chat_id_reader",
                    "groups_id": [
                        (6, 0, [self.env.ref("sales_team.group_sale_salesman").id])
                    ],
                }
            )
        )
        self.assertEqual(
            lead.with_user(user).read(["telegram_chat_id"])[0]["telegram_chat_id"],
            conversation.chat_id,
        )
        with self.assertRaises(AccessError):
            conversation.with_user(user).read(["chat_id"])

    def test_chat_id_moves_to_new_lead_after_archived_chat_restarts(self):
        conversation = self.start_collecting()
        self.expire(conversation)
        conversation._create_lead()
        old = conversation.lead_id
        self.assertEqual(old.telegram_chat_id, conversation.chat_id)
        old.active = False
        self.receive("Fresh enquiry")
        self.assertFalse(old.telegram_chat_id)
        self.expire(conversation)
        conversation._create_lead()
        new = conversation.lead_id
        self.assertNotEqual(new, old)
        self.assertEqual(new.telegram_chat_id, conversation.chat_id)
        self.assertFalse(old.telegram_chat_id)
