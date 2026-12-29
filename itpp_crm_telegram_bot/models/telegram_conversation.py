import json
from datetime import timedelta
from html import escape
from os.path import splitext

from odoo import _, fields, models

from .telegram_bot import telegram_language
from .telegram_media import sticker_to_png

# Telegram names only some files. Give the others an extension that opens.
DEFAULT_EXTENSIONS = {
    "photo": ".jpg",
    "voice": ".ogg",
    "audio": ".mp3",
    "video": ".mp4",
    "video_note": ".mp4",
    "sticker": ".webp",
    "animation": ".mp4",
}


class TelegramConversation(models.Model):
    _name = "crm.telegram.conversation"
    _description = "Telegram Conversation"
    _order = "id"

    bot_id = fields.Many2one(
        "crm.telegram.bot", required=True, ondelete="cascade", index=True
    )
    chat_id = fields.Char(required=True, index=True)
    user_id = fields.Char(required=True)
    first_name = fields.Char()
    last_name = fields.Char()
    language = fields.Selection(
        [("en", "English"), ("ru", "Russian")], default="en", required=True
    )
    deadline = fields.Datetime(index=True)
    stale_thanks_due = fields.Datetime(index=True, copy=False)
    lead_id = fields.Many2one("crm.lead", ondelete="restrict", index=True)
    partner_id = fields.Many2one("res.partner", ondelete="restrict")
    inbox_ids = fields.One2many("crm.telegram.inbox", "conversation_id")

    _sql_constraints = [
        (
            "chat_unique",
            "unique(bot_id, chat_id)",
            "A chat can have only one conversation per bot.",
        ),
    ]

    def _receive(self, inbox, message):
        self.ensure_one()
        if self.lead_id and not self.lead_id.active:
            # The next enquiry after archiving starts a fresh lead cycle.
            # Keep the contact and bundled history, but stop routing to the old lead.
            self.write({"lead_id": False, "deadline": False, "stale_thanks_due": False})
        if (
            self.lead_id
            and (self.bot_id.stale_days or self.bot_id.stale_hours)
            and not self.stale_thanks_due
        ):
            self._schedule_stale_thanks(inbox)
        user = message["from"]
        self.write(
            {
                "first_name": user.get("first_name"),
                "last_name": user.get("last_name"),
                "language": telegram_language(user.get("language_code")),
            }
        )
        inbox.conversation_id = self
        text = message.get("text", "")
        if self._is_start(text):
            # Repeated /start never extends the collection deadline.
            self.bot_id._queue_text(
                self.chat_id, self.bot_id["welcome_" + self.language]
            )
            if self.lead_id:
                self._post_incoming(inbox)
            else:
                inbox.bundled = True
            return
        if self.lead_id:
            self._post_incoming(inbox)
            return
        # Create the CRM lead on the first enquiry message. It is then already
        # linked before any later Telegram message arrives, so follow-ups go
        # straight to chatter instead of being collected into a delayed bundle.
        self._create_lead(inbox)

    @staticmethod
    def _is_start(text):
        command = (text or "").split(maxsplit=1)[0] if (text or "").strip() else ""
        return command.split("@")[0] == "/start"

    def _schedule_stale_thanks(self, inbox):
        # Look at the saved history before linking the current update.
        previous = self.env["crm.telegram.inbox"].search(
            [
                ("conversation_id", "=", self.id),
                ("processed", "=", True),
            ],
            order="create_date desc, id desc",
            limit=1,
        )
        if previous and (
            inbox.create_date - previous.create_date
            > timedelta(days=self.bot_id.stale_days, hours=self.bot_id.stale_hours)
        ):
            self.stale_thanks_due = self._thanks_due(inbox)

    def _thanks_due(self, inbox):
        return inbox.create_date + timedelta(minutes=self.bot_id.thanks_delay_minutes)

    def _queue_stale_thanks(self):
        self.ensure_one()
        if self.lead_id.active:
            self.bot_id._queue_text(
                self.chat_id, self.bot_id["thanks_" + self.language]
            )
        self.stale_thanks_due = False

    @staticmethod
    def _media_source(kind, media):
        """Return the downloadable file and its fallback name extension."""
        if kind == "photo":
            return media[-1], DEFAULT_EXTENSIONS[kind]
        if kind == "sticker" and (media.get("is_animated") or media.get("is_video")):
            # Animated stickers are Lottie or WebM files, which are not images.
            # Telegram supplies a still image of them as the thumbnail.
            thumbnail = media.get("thumbnail") or media.get("thumb")
            if thumbnail:
                return thumbnail, DEFAULT_EXTENSIONS[kind]
            return media, ".tgs" if media.get("is_animated") else ".webm"
        return media, DEFAULT_EXTENSIONS.get(kind, "")

    def _incoming_values(self, inbox):
        message = json.loads(inbox.payload)["message"]
        text = message.get("text") or message.get("caption") or ""
        attachments = []
        for kind in (
            "photo",
            "document",
            "voice",
            "audio",
            "video",
            "video_note",
            "sticker",
            "animation",
        ):
            media = message.get(kind)
            if not media:
                continue
            if kind == "document" and message.get("animation"):
                # Telegram repeats a GIF as a document for older clients.
                continue
            media, extension = self._media_source(kind, media)
            name = media.get("file_name") or "%s_%s%s" % (
                kind,
                message["message_id"],
                extension,
            )
            # The public Bot API cannot download files larger than 20 MB.
            if media.get("file_size", 0) > 20 * 1024 * 1024:
                text += "\n[%s: %s; exceeds Telegram's 20 MB download limit]" % (
                    kind,
                    name,
                )
                continue
            content = self.bot_id._download(media["file_id"])
            if content is not None:
                image = sticker_to_png(content) if kind == "sticker" else None
                if image:
                    name, content = splitext(name)[0] + ".png", image
                attachments.append((name, content))
            else:
                text += "\n[%s: %s; unavailable for download]" % (kind, name)
        if message.get("location"):
            loc = message["location"]
            text += "\n[Location: %s, %s]" % (loc["latitude"], loc["longitude"])
        if message.get("contact"):
            contact = message["contact"]
            text += "\n[Contact: %s %s; %s]" % (
                contact.get("first_name", ""),
                contact.get("last_name", ""),
                contact.get("phone_number", ""),
            )
        if not text and not attachments:
            text = "[Telegram message: %s]" % ", ".join(
                sorted(set(message) - {"from", "chat", "date", "message_id"})
            )
        return text, attachments

    def _post_incoming(self, inbox):
        self.ensure_one()
        text, attachments = self._incoming_values(inbox)
        self.lead_id.with_context(
            telegram_incoming=True, mail_create_nosubscribe=True
        ).message_post(
            body="<p>%s</p>" % escape(text).replace("\n", "<br/>"),
            author_id=self.partner_id.id,
            message_type="comment",
            subtype_xmlid="mail.mt_comment",
            attachments=attachments,
        )
        inbox.bundled = True

    def _create_lead(self, current_inbox=None):
        self.ensure_one()
        if self.lead_id:
            return
        bot = self.bot_id
        partner = (
            self.env["res.partner"]
            .with_context(active_test=False)
            .search(
                [
                    ("telegram_id", "=", self.user_id),
                    "|",
                    ("company_id", "=", False),
                    ("company_id", "=", bot.company_id.id),
                ],
                order="id",
                limit=1,
            )
        )
        if not partner:
            name = " ".join(filter(None, [self.first_name, self.last_name]))
            partner = self.env["res.partner"].create(
                {
                    "name": "%s (TG id %s)" % (name or "Telegram", self.user_id),
                    "telegram_id": self.user_id,
                    "company_id": bot.company_id.id,
                }
            )
        pending = self.inbox_ids.filtered(
            lambda item: (item.processed or item == current_inbox) and not item.bundled
        ).sorted("update_id")
        texts, attachments = [], []
        for inbox in pending:
            text, media = self._incoming_values(inbox)
            texts.append(text)
            attachments.extend(media)
        body = "<p>%s</p>" % escape("\n".join(texts)).replace("\n", "<br/>")
        lead = (
            self.env["crm.lead"]
            .with_company(bot.company_id)
            .with_context(mail_create_nolog=True)
            .create(
                {
                    "name": _("Telegram enquiry: %s") % partner.name,
                    "type": "lead",
                    "partner_id": partner.id,
                    "team_id": bot.team_id.id,
                    "company_id": bot.company_id.id,
                    "description": body,
                    "user_id": False,
                }
            )
        )
        self.write({"lead_id": lead.id, "partner_id": partner.id})
        lead.with_context(
            telegram_incoming=True, mail_create_nosubscribe=True
        ).message_post(
            body=body,
            author_id=partner.id,
            message_type="comment",
            subtype_xmlid="mail.mt_comment",
            attachments=attachments,
        )
        pending.write({"bundled": True, "error": False})
        if current_inbox:
            # Give an agent a brief chance to respond before the automatic
            # acknowledgement, even though the lead is created immediately.
            self.stale_thanks_due = self._thanks_due(current_inbox)
