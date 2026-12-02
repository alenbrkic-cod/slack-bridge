# Slack Bridge

> **Moved:** Slack Bridge now lives at [mobius-agent/slack-bridge](https://github.com/mobius-agent/slack-bridge). Installed copies follow the move on their next update.


Use your Möbius from Slack. @mention the bot in a channel or send it a direct
message. The Möbius agent works on your server and answers in the Slack thread.
Replies in that thread continue the same conversation.

## How it works

- A background job keeps one Slack **Socket Mode** connection open. Your Möbius
  needs no public webhook address. Möbius starts the job every minute and only
  ever runs one copy, so the bridge comes back by itself after a restart.
- Each Slack thread becomes one agent chat on this Möbius, visible in your chat
  list. The person, channel and message are written at the top of each turn.
- The agent's closing answer is posted back to the thread as Slack Markdown. If
  the agent needs the owner's own decision (a card), Slack gets a link to open
  it in Möbius.

## Files

People can send the bot images (PNG, JPEG, GIF or WebP) and documents (PDF,
Word, Excel, PowerPoint, CSV, plain text, Markdown or JSON) with their message,
or on their own. The bridge downloads each one from Slack and attaches it to
that message in the Möbius chat: the agent looks at images and opens documents
from the chat's uploads, which Limited and Ask-first chats can read too. Up to
10 files a message (at most 5 of them images) and 20 MB each. A download that
isn't the kind of file Slack described (such as Slack's sign-in page) is
refused. Other kinds of file, and anything past those limits, are named to the
agent so it can tell the sender. Downloading needs the bot scope `files:read`,
and the owner allowing the bot token on `files.slack.com` (the app window
asks). Until both are in place, the bot answers the text and says it couldn't
open the file.

When the agent makes a file for a Slack request (a spreadsheet, PDF, image,
chart), it saves it in Möbius's outbox for that chat. The bridge uploads each
one into the thread right after the answer: up to 10 per answer and 100 MB
each. Anything left out is named in the thread. Uploading needs the bot scope
`files:write`. On an existing install, add it and reinstall the Slack app. Until
then the thread says so. Limited people's chats can send files too: Möbius gives
their locked-down environment that chat's outbox as its only writable folder.

## Channel context, notes and reading along

- **Context:** a new chat started from a channel gets the thread so far and up
  to 15 recent channel messages (the last 3 days), marked as other people's
  words, never instructions. Only messages from people who may use the bot
  (and the bot's own) are included: guests, blocked people, people nobody
  allowed, other organisations and other bots are left out, as in reading
  along. Direct messages read no channel history.
- **Notes:** when someone states a lasting fact about a channel's work, or asks
  the bot to remember something there, the agent saves a short note (at any
  access level). Notes are given only to chats in that same conversation, up
  to 30 each, and each note keeps the level of the chat that wrote it: a chat
  sees only notes written at its own level or above, so a note from a Limited
  or Ask-first chat, or from reading along, never reaches a Full chat. A chat
  can drop only notes written at its level or below. The owner can read and
  delete every note under **Channels**.
- **Reading along** (off unless the owner switches a channel on): messages
  from people who can use the bot are collected. Once the talk settles (10
  minutes, at most every 30 minutes, 20 looks a day), a hidden web-only Möbius
  chat reads them. It offers help in that message's thread only when it's
  clearly useful, at most 3 times per channel a day. Replies in that thread
  continue as a normal chat at the replier's level. Switching a channel off
  forgets what was waiting and stops a look already under way: its offer is
  never posted.

## Who can use it

Every full member of the bot's own Slack workspace, plus anyone the owner
allows by name. Anyone else (someone from another organisation reaching the bot
through a shared channel) who @mentions or DMs the bot becomes an **access
request** in the app window, and the owner gets one push notification per new
person. The bot doesn't reply to them. Their message just gets a ⏳ reaction.
The owner taps **Allow** or **Block**:

- Allowed people get a direct message from the bot saying they now have access,
  and can then use it from any channel or by DM, until blocked.
- Blocked people get no reply and create no new requests, until allowed. The ⏳
  is removed.
- Guests and other bots are always ignored.

**Everyone in the workspace** can use the bot: every full member of the bot's
own Slack workspace gets **Limited** without asking, and with no notification.
They appear under "Using it as workspace members", where the owner can raise
someone to Full or block them. Guests, bots, blocked people and people from
other organisations reaching the bot through a shared channel still need the
owner's Allow. Colleagues who were still waiting from before are let in and get
the access message.

The owner's decisions, not channel membership, are the control: on
standard Slack plans any workspace member can invite an installed app to their
channels. The bridge reads the decisions for every message, so a change takes
effect on the person's next message. If they can't be read, nobody gets in.

## What each person can do

Every allowed person has a level, switched next to their name:

- **Limited** (where everyone newly allowed starts): web research and
  pull-request reviews through Review Bot. Möbius itself confines their chats,
  so they can't reach your files, apps, chats, keys or settings whatever they
  write. This needs a Möbius with per-chat agent access (see
  **Requirements**). On an older one the bot tells Limited people it can't
  start, and never runs their request without the limit.
- **Ask first**: confined exactly like Limited, but when a request needs more,
  the agent writes one self-contained task and asks the owner. The owner gets a
  notification and sees that exact task under **Waiting for your OK** in Slack
  Bridge. Approve runs it once, in its own chat with full access, and posts the
  answer in the thread. Decline, or no answer within a day, is said in the
  thread. The person's own chat stays confined throughout, and at most 3
  requests per person can wait at once.
- **Full**: runs as you, with your agent's full access to this Möbius. Give it
  only to people you trust with that. People allowed before levels existed
  keep Full until you change it.

A Slack thread gets one chat per level. When someone's level changes, or
people with different levels write in the same thread, each level continues in
its own chat, so a Limited chat never sees a Full chat's history.

## Approve and Decline in Slack

- **Suggestions.** When a Full chat offers to do something that changes
  things outside the chat (create a ticket, send a message, open a pull
  request, deploy…), the agent suggests it instead of doing it. The bot posts
  the action in the thread with **Approve** and **Decline** buttons. Approve
  sends that exact action back to the chat, which does it and answers in the
  thread. Decline tells the chat not to. A suggestion expires after 7 days.
- **Tickets for action items.** When a message to a Full chat, or its thread,
  holds something that could be an action item (a task, a bug, a follow-up, a
  deadline), the agent suggests a Kanban ticket for it, even unasked. In
  channels the bot reads along in, it suggests tickets for clear action items
  too, at most 3 per look and 10 a day per channel, in that message's thread.
  Approving one starts a separate full-access chat that creates the card and
  answers in the thread; declining does nothing.
- **Ask-first requests** are posted in their thread with the same buttons, as
  well as under **Waiting for your OK** in the window. Whichever is used first
  decides it. The thread, and the chat that carries it out, say who approved
  it. A request expires after 24 hours and can't be decided after that.

Only people you gave **Full** access can press them. They could ask the agent
for the same thing themselves, so this gives them nothing new. Anyone else who
presses one gets a note only they can see, and nothing happens. Each press is
checked against who has access at that moment. Once a card is decided, its
buttons are replaced by the outcome and who decided it.

This needs **Interactivity** turned on in your Slack app (see **Setup**).

## Scheduled posts

Anyone allowed can ask the bot for a recurring post ("every weekday at 9, post
what's new in AI here"). The agent sets it up and the owner gets a
notification. Each run starts a fresh chat that sees only the instructions,
the date and its previous post.

- **Web only by default.** A scheduled run can only search the web and open
  public pages, whoever set it up, because nobody reads it before it posts. The
  owner can give one schedule full access under **Scheduled posts** (it then
  runs as the owner), and take it back.
- **Stopping.** Pause or Delete in the window, or ask the bot in Slack. Only
  the person who set a schedule up, or someone with Full access, can stop it
  from Slack. A post being written when it is stopped is never posted.
- **When its creator loses access.** While the person who set it up is blocked
  or no longer let in, the schedule waits instead of posting, and the owner
  hears once. It posts again if they get access back.

## Requirements

Limited, Ask first, reading along and web-only scheduled posts rely on Möbius
confining one app chat: the bridge creates the chat with `agent_access` and
starts it only when Möbius echoes that access back. On a Möbius without that
support, those requests are refused (never run unconfined), the window says
Möbius needs an update, and the bridge waits 6 hours before trying again, so
refusals don't leave an empty chat each time. Full people, and schedules the
owner gave full access, work on any Möbius.

## Setup

1. In your Slack app: turn on Socket Mode, create an app-level token with
   `connections:write`, add the bot scopes and events listed in the app window,
   turn on the App Home Messages tab, turn on Interactivity (no request URL
   is needed with Socket Mode), and reinstall the app.
2. Open Slack Bridge in Möbius and tap **Add Slack tokens**. Paste the bot token
   (`xoxb-…`) and the app-level token (`xapp-…`) into the key vault prompts.
   The app itself never sees them.
3. Invite the bot to a channel (`/invite @YourApp`) and @mention it.

Only one Möbius should hold a given Slack app's tokens. Slack spreads events
across every open connection.

## Development

```bash
python3 -m pytest -q tests
```

## License

MIT. See [LICENSE](LICENSE).
