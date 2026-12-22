from odoo import api, fields, models


class CrmLead(models.Model):
    _inherit = "crm.lead"

    telegram_conversation_ids = fields.One2many(
        "crm.telegram.conversation",
        "lead_id",
        copy=False,
        groups="base.group_system",
    )
    telegram_chat_id = fields.Char(
        "Telegram Chat ID",
        compute="_compute_telegram_chat_id",
        compute_sudo=True,
        copy=False,
        help="The Telegram chat linked to this lead. Empty when no conversation is linked.",
    )

    @api.depends("telegram_conversation_ids.chat_id")
    def _compute_telegram_chat_id(self):
        for lead in self:
            lead.telegram_chat_id = (
                ", ".join(sorted(set(lead.telegram_conversation_ids.mapped("chat_id"))))
                or False
            )

    def _telegram_conversations(self):
        self.ensure_one()
        return (
            self.env["crm.telegram.conversation"]
            .sudo()
            .search(
                [
                    ("lead_id", "=", self.id),
                    ("bot_id.active", "=", True),
                    ("bot_id.team_id", "=", self.team_id.id),
                    ("bot_id.company_id", "=", self.company_id.id),
                ]
            )
        )

    def _notify_record_by_email(
        self, message, recipients_data, msg_vals=False, **kwargs
    ):
        # Telegram contacts use the bot's delivery queue, not SMTP. Keep normal
        # mail and inbox notifications for colleagues and other recipients.
        if len(self) == 1:
            telegram_partners = self._telegram_conversations().partner_id.ids
            recipients_data = [
                recipient
                for recipient in recipients_data
                if recipient["notif"] != "email"
                or recipient["id"] not in telegram_partners
            ]
        return super()._notify_record_by_email(
            message, recipients_data, msg_vals=msg_vals, **kwargs
        )

    def _message_post_after_hook(self, message, msg_vals):
        result = super()._message_post_after_hook(message, msg_vals)
        if not self.active or self.env.context.get("telegram_incoming"):
            return result
        if (
            message.message_type != "comment"
            or not message.subtype_id
            or message.subtype_id.internal
        ):
            return result
        # Creating the Odoo message already checked the user's access to the lead.
        conversations = self._telegram_conversations()
        for conversation in conversations:
            # A live staff reply means the conversation is already in progress;
            # suppress any delayed stale-lead acknowledgement for this return.
            if conversation.stale_thanks_due:
                conversation.stale_thanks_due = False
            bot = conversation.bot_id
            bot._queue_text(conversation.chat_id, message.body)
            for attachment in message.attachment_ids:
                self.env["crm.telegram.outbox"].sudo().create(
                    {
                        "bot_id": bot.id,
                        "chat_id": conversation.chat_id,
                        "method": "sendDocument",
                        "attachment_id": attachment.id,
                    }
                )
            self.env["crm.telegram.outbox"].sudo()._deliver_now(
                bot_id=bot.id, chat_id=conversation.chat_id
            )
        return result
