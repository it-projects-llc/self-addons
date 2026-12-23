CRM Telegram Bot
================

Odoo 15 addon for turning a private Telegram conversation into one CRM lead,
then replying through that lead's public chatter. Internal notes stay private.

Configuration
-------------

* Install ``itpp_crm_telegram_bot`` with its CRM dependency.
* As an administrator, open **CRM > Configuration > Telegram > Bots**.
* Create a bot with its BotFather token, company, sales team, stale interval
  in days and hours, thank-you delay in minutes, and English/Russian welcome
  and thank-you messages. The sales team must have **Leads** enabled;
  pipeline-only teams cannot be selected. Shared teams or teams belonging to the bot's company are available.
* Set Odoo's ``web.base.url`` to its public HTTPS address. For multiple databases,
  configure ``dbfilter`` so this hostname selects exactly the intended database.
  Configure the reverse proxy and ``proxy_mode`` as appropriate for your server.
* Save the bot, then click **Register webhook**. This calls Telegram's
  ``setWebhook`` with the generated
  ``https://your-odoo.example/telegram/webhook/<uuid>`` endpoint and a separate
  secret header. No Telegram token appears in the webhook URL.
* Keep **CRM Telegram: process messages and create leads** enabled under
  Settings > Technical > Automation > Scheduled Actions.

The Telegram section is administrator-only because it contains credentials and
raw messages. Salespeople use ordinary CRM leads and chatter. The lead form
shows the linked **Customer** as a contact selector that opens the contact record;
**Contact Name** remains Odoo's separate text field. The lead's
**Extra Info** tab shows a read-only **Telegram Chat ID** from its current
conversation link; opportunities show it under **Extra Information**. Another
lead with the same customer remains blank unless it has its own chat link. Contacts have a
**Telegram ID** field containing the numeric user ID, rather than @username.
Tokens are stored in the Odoo database; restrict database and backup access.

Messages use Odoo's HTML editor. Bold, italic, underline, strikethrough, links,
code and preformatted text are converted to Telegram HTML. Paragraphs and line
breaks are retained; unsupported formatting is stripped. Long messages are split
into independently balanced HTML messages within Telegram's text limit.

Workflow
--------

1. A private-chat user must send ``/start`` (including Telegram deep-link start
   parameters). The welcome language uses the base client language code:
   ``ru, be, kk, ky, uz, tg, tk, hy, az`` select Russian; everything else selects
   English. Groups, bot senders and updates other than messages are ignored.
2. Their first subsequent message immediately creates a lead with that message
   and its supported attachments, and assigns the configured sales team. Every
   ``/start`` repeats the welcome, including after lead creation.
3. An existing contact with the same Telegram ID in this company, or a shared
   contact, is reused (including archived contacts). If several match, the
   oldest is selected. Otherwise a contact named
   ``First_name Last_name (TG id 123456789)`` is created.
4. The thank-you message is sent after the bot's **Delay before thank-you
   message** (three minutes by default) from the first enquiry message, unless
   an agent replies publicly from the lead chatter first. An agent reply
   cancels the pending automatic thank-you. Its language uses the most recently
   received client language. Later messages, including
   ``/start``, go to the same lead's chatter. Each ``/start`` also sends the
   current welcome text in the client's language. Set **Time until Telegram
   lead is stale** on the bot to enable another thank-you after inactivity.
   Enter full days and additional hours (0–23); for example, 1 day and 2 hours
   is a 50-hour threshold. When the gap between incoming messages exceeds this
   duration, the
   first returning message schedules a thank-you after the same delay.
   The scheduler checks every minute. Follow-ups do not move the scheduled
   time or create a new lead. Set the interval to zero to disable it.
5. Public chatter comments and their attachments are sent immediately while
   the lead belongs to the bot's configured company and sales team. Internal
   notes and automatic tracking notifications are never sent. Incoming messages
   appear as the contact and are never echoed back to Telegram. Email
   notifications to the linked Telegram contact are suppressed, including when
   explicitly selected as a recipient, so SMTP failures do not appear as bot
   delivery errors. Other recipients retain their normal email/inbox notifications.
   Telegram delivery results and retries are shown under **Telegram > Deliveries**.

A chat stays linked to its active lead. When that lead is archived, the next
incoming message starts a new chat cycle. ``/start`` sends a welcome and waits
for the enquiry; the next regular message immediately creates a new lead using
the same contact and sends a new thank-you. Old messages remain on the archived
lead and are not copied to the new lead. Replies on an archived lead are not
sent to Telegram. Contacts and leads currently linked to a conversation cannot
be deleted; archive them instead. Multiple bots are
supported, including company-specific configuration. Archiving a bot stops its
webhook and queues locally; it does not unregister the webhook at Telegram.

Delivery and supported media
----------------------------

The first enquiry message creates the lead immediately. The initial thank-you
is scheduled after the bot's configured delay in minutes, giving an agent a
chance to reply from the lead chatter; a public reply cancels the pending
automatic message. After a lead exists, Telegram messages are posted to its chatter during the webhook request, and
public chatter replies and attachments are sent to Telegram as they are posted.
Every ``/start`` still sends the current welcome immediately. Earlier queued
messages in the same chat are processed first to preserve their order.
If the worker is busy or immediate delivery fails, the saved update/outgoing
message remains queued for the scheduler to retry. Busy queues or API failures
can therefore add delay.

Incoming updates are committed before the HTTP webhook responds. Repeated
Telegram update IDs are ignored. A PostgreSQL transaction lock serializes worker
processing. Lead creation, linking the conversation and queuing the thank-you
are atomic. Failed updates remain available for retry; later updates for that
bot wait to preserve order. Failures can be inspected under **Incoming Updates**.

Outgoing messages are retained in **Deliveries**, with errors and exponential
retry delays capped at one hour. Message order is preserved per chat. A blocked
or unavailable user does not prevent other chats from receiving replies.
Delivery is at least once: if Telegram accepts a message but the connection or
Odoo transaction fails before recording success, retry can duplicate that
message. Telegram's send API provides no idempotency key. The application queues
only one thank-you per conversation.

Photos, documents, voice/audio, videos, video notes, animations and stickers are
downloaded into Odoo attachments. Voice messages keep Telegram's original
OGG format. Stickers are converted to PNG images; animated and video stickers are
shown as their still Telegram thumbnail. Telegram converts GIFs to silent MP4
videos, and they are attached as that file. If a sticker cannot be converted, the
original file is attached instead. Location and contact messages become readable
text. Other message types receive a descriptive marker. Files exceeding the
public Telegram API's 20 MB download limit are represented by a marker and
caption; their binary content cannot be imported through this API. Outgoing
chatter attachments are sent as documents, subject to Telegram's upload limits.
Edits, deletions, reactions and message read receipts are not synchronized.
Saved incoming/outgoing records contain personal data and are retained until an
administrator removes them through an appropriate data retention procedure.

Tests
-----

Run against an Odoo 15 installation with PostgreSQL::

    odoo --addons-path=/path/to/odoo/addons,/path/to/self-addons \
        -d telegram_test -i itpp_crm_telegram_bot --without-demo=all \
        --test-enable --test-tags=/itpp_crm_telegram_bot --stop-after-init \
        --max-cron-threads=0

The suite covers languages, /start, immediate lead creation, live chatter,
contact reuse/creation, sales teams, permanent conversations, public/private
chatter, attachments, late messages, update deduplication, retries, rich text,
configuration constraints, access control and HTTP webhook authentication.
Telegram requests are mocked; tests send no messages to a real bot.

References
----------

* Telegram Bot API: https://core.telegram.org/bots/api
* Odoo 15 mail thread API:
  https://github.com/odoo/odoo/blob/15.0/addons/mail/models/mail_thread.py

License: AGPL-3. Maintainer: IT-Projects LLC.
