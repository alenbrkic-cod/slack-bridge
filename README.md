# Slack Bridge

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
  words, never instructions. Direct messages read no channel history.
- **Notes:** when someone states a lasting fact about a channel's work, or asks
  the bot to remember something there, the agent saves a short note (at any
  access level). Notes are given only to chats in that same conversation, up
  to 30 each. The owner can read and delete them under **Channels**.
- **Reading along** (off unless the owner switches a channel on): messages
  from people who can use the bot are collected. Once the talk settles (10
  minutes, at most every 30 minutes, 20 looks a day), a hidden web-only Möbius
  chat reads them. It offers help in that message's thread only when it's
  clearly useful, at most 3 times per channel a day. Replies in that thread
  continue as a normal chat at the replier's level. Switching a channel off
  forgets what was waiting.

## Who can use it

Only people the owner has allowed. Anyone else who @mentions or DMs the bot
becomes an **access request** in the app window, and the owner gets one push
notification per new person. The bot doesn't reply to them. Their message just
gets a ⏳ reaction. The owner taps **Allow** or **Block**:

- Allowed people get a direct message from the bot saying they now have access,
  and can then use it from any channel or by DM, until blocked.
- Blocked people get no reply and create no new requests, until allowed. The ⏳
  is removed.
- Guests and other bots are always ignored. Until the owner allows someone,
  nobody is answered, the owner included: try the bot once and allow yourself.

**Everyone in the workspace** (a switch above the list, off unless turned on)
lets every full member of the bot's own Slack workspace use it at **Limited**
without asking, and with no notification. They appear under "Using it as
workspace members", where the owner can raise someone to Full or block them.
Guests, bots, blocked people and people from other organisations reaching the
bot through a shared channel still need the owner's Allow. Turning the switch on
also lets in colleagues already waiting, and they get the access message.

The owner's decisions, not channel membership, are the control: on
standard Slack plans any workspace member can invite an installed app to their
channels. The bridge reads the decisions for every message, so a change takes
effect on the person's next message. If they can't be read, nobody gets in.

## What each person can do

Every allowed person has a level, switched next to their name:

- **Limited** (where everyone newly allowed starts): web research and
  pull-request reviews through Review Bot. Möbius itself confines their chats,
  so they can't reach your files, apps, chats, keys or settings whatever they
  write. This needs a Möbius with per-chat agent access. On an older one the
  bot tells Limited people it can't start, and never runs their request
  without the limit.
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
its own chat, so a Limited chat never sees a Full chat's history. A scheduled
post runs at its creator's current level, and at Limited once they are no
longer allowed.

## Setup

1. In your Slack app: turn on Socket Mode, create an app-level token with
   `connections:write`, add the bot scopes and events listed in the app window,
   turn on the App Home Messages tab, and reinstall the app.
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
