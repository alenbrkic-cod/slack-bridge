#!/usr/bin/env python3
"""Slack Bridge job: keeps one Slack Socket Mode connection open and turns
Slack messages into agent turns on this Möbius, posting each answer back into
its Slack thread.

The platform runs this every minute and never runs two copies at once, so a
live connection simply makes later ticks skip. The run exits before its
two-hour app token expires; replies still owed are saved and finished by the
next run. Slack tokens stay in the owner's key vault: every Slack call is a
vault borrow, and the WebSocket address Slack returns needs no token.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bridge_core as core  # noqa: E402

BOT_KEY = "slack-bot-token"
APP_KEY = "slack-app-token"
RUN_SECONDS = 100 * 60          # the job's app token lasts 2 hours
POLL_SECONDS = 4
NO_ANSWER_SECONDS = 180         # idle with no answer this long: tell Slack
GIVE_UP_SECONDS = 12 * 3600
KEY_RETRY_SECONDS = 10 * 60
CACHE_SECONDS = 300
HEARTBEAT_SECONDS = 60
ACCESS_FILE = "access.json"      # {"allowed": [...], "blocked": [...]}, written only by the window
REQUESTS_FILE = "requests.json"  # people who asked, written only by this job
REQUEST_RENOTIFY_SECONDS = 24 * 3600
WAITING_REACTION = "hourglass_flowing_sand"  # on a message whose sender awaits access
WAITING_KEEP = 5
REVIEW_COMPLETIONS_PATH = "/api/services/review-bot/slack-completions"
REVIEW_LESSON_PATH = "/api/services/review-bot/slack-lesson"
REVIEW_VERDICTS = {
  "APPROVE": "Approved", "REQUEST_CHANGES": "Changes requested", "COMMENT": "Commented",
}
LESSON_DECISION_MESSAGES = {
  "approved": "Your Review Bot suggestion was approved and added to the playbook.",
  "sent": "Your Review Bot suggestion was approved and sent to the team. It isn't in the playbook yet.",
}
DECISION_POLL_SECONDS = 15
CHECK_FAILED = "Möbius can't check access right now. Please try again shortly."  # how soon an Allow reaches the person waiting
READ_FAILURES_BEFORE_GIVING_UP = 15     # about a minute of refused reads
ACTIVITY_KEEP = 30
SEEN_KEEP = 500
SCHEDULE_OWNER_FILE = "schedule-owner.json"  # {"paused", "deleted", "full": [ids]}, written only by the window
SCHEDULE_TICK_SECONDS = 30
SCHEDULE_AGENT_SECONDS = 60 * 60   # how long a scheduled run may take to write its post
APPROVALS_FILE = "approvals.json"              # ask-first requests and their outcome, written only by this job
APPROVALS_OWNER_FILE = "approvals-owner.json"  # {"decisions": {id: "approve" | "decline"}}, written only by the window
CHANNELS_FILE = "channels.json"              # channels, notes and watch status, written only by this job
CHANNEL_OWNER_FILE = "channels-owner.json"   # {"watched": [ids], "deleted_notes": [ids]}, written only by the window
WATCH_TICK_SECONDS = 60
CHANNEL_LIST_SECONDS = 30 * 60
CONFINE_RETRY_SECONDS = 6 * 3600   # after Möbius couldn't confine a chat, ask again this much later


class VaultDenied(Exception):
  """The key is missing or not approved for this app on that path."""


class SlackError(Exception):
  pass


class ScheduleProblem(Exception):
  """Why a scheduled post wasn't made, in words for the owner."""


class LimitUnavailable(Exception):
  """This Möbius did not confirm a Limited chat's confinement, so no turn was sent."""


LIMIT_UNAVAILABLE = ("Your access to this bot is Limited, and this Möbius can't enforce that "
                     "yet, so I didn't start. Ask the owner to update Möbius.")


class ScheduleHeld(Exception):
  """A schedule whose creator lost access: it waits instead of posting."""


class Mobius:
  """This Möbius's API with the job's app token."""

  def __init__(self, base: str, token: str, app_id: str):
    self.base = base.rstrip("/")
    self.token = token
    self.app_id = app_id
    self._readers: dict[str, tuple[float, str]] = {}  # chat_id -> (expiry, session)

  def request(self, method: str, path: str, body=None, raw: bytes | None = None,
              content_type: str = "application/json", timeout: float = 30,
              bearer: str | None = None, headers: dict | None = None):
    data = raw if raw is not None else (
      json.dumps(body).encode() if body is not None else None
    )
    req = urllib.request.Request(self.base + path, data=data, method=method)
    req.add_header("Authorization", f"Bearer {bearer or self.token}")
    for name, value in (headers or {}).items():
      req.add_header(name, value)
    if data is not None:
      req.add_header("Content-Type", content_type)
    try:
      with urllib.request.urlopen(req, timeout=timeout) as res:
        payload = res.read()
        return res.status, dict(res.headers), payload
    except urllib.error.HTTPError as err:
      return err.code, dict(err.headers or {}), err.read()

  def json(self, method: str, path: str, body=None, *, bearer: str | None = None,
           headers: dict | None = None) -> dict:
    status, _, payload = self.request(method, path, body, bearer=bearer, headers=headers)
    if status >= 400:
      raise RuntimeError(f"{method} {path} -> {status}: {payload[:300]!r}")
    return json.loads(payload or b"{}")

  def read_chat(self, chat_id: str, limit: int = 6) -> dict:
    """One of this app's own chats, with its messages and running state.

    The owner-only chat route refuses app tokens; an app reads a chat it
    created through a short-lived participant session for that one chat
    (the same pass an app's embedded chat panel uses), refreshed before
    its 15-minute expiry.
    """
    session, instance = self._session(chat_id)
    try:
      return self.json("GET", f"/api/chats/{chat_id}?limit={limit}", bearer=session,
                       headers={"X-Mobius-Embed-Instance": instance})
    except RuntimeError:
      self._readers.pop(chat_id, None)  # re-mint on the next poll
      raise

  def _session(self, chat_id: str) -> tuple[str, str]:
    instance = f"slack-bridge-job-{chat_id}"
    expiry, session = self._readers.get(chat_id, (0.0, ""))
    if time.time() >= expiry:
      grant = self.json("POST", f"/api/app-chats/{chat_id}/embed-capability",
                        {"instance_id": instance})
      session = self.json("POST", "/api/app-chat-embeds/session",
                          {"instance_id": instance},
                          bearer=grant["capability"])["token"]
      self._readers[chat_id] = (time.time() + 12 * 60, session)
    return session, instance

  def generated_file(self, chat_id: str, name: str) -> bytes:
    """One file an answer in this app's chat delivered, through the same
    participant session, exchanged for a short-lived media pass."""
    session, instance = self._session(chat_id)
    media = self.json("POST", f"/api/chats/{chat_id}/media-token", {}, bearer=session,
                      headers={"X-Mobius-Embed-Instance": instance})["token"]
    path = f"/api/chats/{chat_id}/generated-files/{urllib.parse.quote(name, safe='')}"
    status, _, payload = self.request("GET", path, bearer=media, timeout=120)
    if status != 200:
      raise RuntimeError(f"GET generated file -> {status}")
    return payload

  def upload_to_chat(self, chat_id: str, image: dict) -> dict:
    """Save one file as an upload in one of this app's chats, through the
    same participant session, and return what Möbius recorded for it.

    One file per request: Möbius refuses any request body over 64 MiB, and
    a message's files together can be larger than that."""
    session, instance = self._session(chat_id)
    boundary = f"slackbridge{uuid.uuid4().hex}"
    name = image["name"].replace('"', "_").replace("\r", "_").replace("\n", "_")
    body = b"".join((
      (f"--{boundary}\r\nContent-Disposition: form-data; name=\"files\"; "
       f"filename=\"{name}\"\r\nContent-Type: {image['mime_type']}\r\n\r\n").encode(),
      image["data"], f"\r\n--{boundary}--\r\n".encode()))
    status, _, payload = self.request(
      "POST", f"/api/chats/{chat_id}/uploads", raw=body, timeout=120,
      content_type=f"multipart/form-data; boundary={boundary}", bearer=session,
      headers={"X-Mobius-Embed-Instance": instance})
    if status >= 400:
      raise RuntimeError(f"POST uploads -> {status}: {payload[:200]!r}")
    return json.loads(payload)[0]

  def slack_file(self, path: str, mimetype: str) -> tuple[str, bytes]:
    """One private Slack file of the type Slack described, with the bot
    token added by the vault. Returns its content type and bytes."""
    status, headers, payload = self.request(
      "GET", f"/api/keys/use/{BOT_KEY}/{core.SLACK_FILES_HOST}{path}", timeout=120)
    lower = {k.lower(): v for k, v in headers.items()}
    if lower.get("x-vault-denied") or status in (401, 403) and b"vault" in payload.lower():
      raise VaultDenied("the owner hasn't allowed the bot token to download Slack files yet")
    # Without files:read Slack redirects to its sign-in page (the vault hands
    # the redirect back instead of following it) or answers with that page.
    no_scope = SlackError("Slack didn't hand over the file (the app may need the files:read scope)")
    if 300 <= status < 400:
      raise no_scope
    if status != 200:
      raise SlackError(f"Slack answered HTTP {status}")
    ctype = (lower.get("content-type") or "").split(";")[0].strip().lower()
    if not core.download_is(mimetype, ctype, payload):
      raise no_scope
    if len(payload) > core.MAX_INCOMING_BYTES:
      raise SlackError(f"over {core.MAX_INCOMING_BYTES // 2**20} MB")
    # An image keeps the type Slack served it as; a document, the one Slack
    # described (its download is often served as a generic binary).
    return (ctype if core.is_image(mimetype) else mimetype), payload

  def upload_bytes(self, url: str, data: bytes) -> None:
    """Send a file's bytes to the one-time upload address Slack issued.
    The address itself is the permission, so no token goes with it."""
    if not url.startswith("https://files.slack.com/"):
      raise SlackError("Slack gave an unexpected upload address.")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/octet-stream")
    try:
      with urllib.request.urlopen(req, timeout=300) as res:
        if res.status != 200:
          raise SlackError(f"file upload HTTP {res.status}")
    except urllib.error.HTTPError as err:
      raise SlackError(f"file upload HTTP {err.code}") from None

  # Slack, through the vault --------------------------------------------------

  def slack(self, api_method: str, params: dict | None = None, *,
            key: str = BOT_KEY, as_json: bool = False) -> dict:
    path = f"/api/keys/use/{key}/slack.com/api/{api_method}"
    if as_json:
      raw = json.dumps(params or {}).encode()
      ctype = "application/json; charset=utf-8"
    else:
      raw = urllib.parse.urlencode(params or {}).encode()
      ctype = "application/x-www-form-urlencoded"
    status, headers, payload = self.request("POST", path, raw=raw, content_type=ctype)
    lower = {k.lower(): v for k, v in headers.items()}
    if lower.get("x-vault-denied") or status in (401, 403, 404) and b"vault" in payload.lower():
      label = "bot token" if key == BOT_KEY else "app-level token"
      raise VaultDenied(f"The Slack {label} isn't added or allowed for Slack Bridge yet.")
    if status == 429:
      raise SlackError("ratelimited")
    if status >= 400:
      raise SlackError(f"{api_method} HTTP {status}: {payload[:200]!r}")
    data = json.loads(payload or b"{}")
    if not data.get("ok"):
      raise SlackError(f"{api_method}: {data.get('error')}")
    return data


class State:
  """Job state that must survive between runs (threads and owed replies)."""

  def __init__(self, path: Path):
    self.path = path
    try:
      self.data = json.loads(path.read_text())
    except (OSError, ValueError):
      self.data = {}
    self.data.setdefault("threads", {})
    self.data.setdefault("seen", [])
    self.data.setdefault("activity", [])
    self.data.setdefault("schedules", [])       # written only by this job
    self.data.setdefault("schedule_runs", {})   # id -> {slot, pending, last, last_text}
    self.data.setdefault("notes", {})           # conversation id -> [{id, text, by, at}]
    self.data.setdefault("note_where", {})      # conversation id -> "#dev", for the window
    self.data.setdefault("watch", {})           # channel id -> buffer, counts, pending look
    self.data.setdefault("approvals", {})       # id -> an ask-first request for the owner
    self.data.setdefault("suggestions", {})     # id -> an action a full chat suggested, for the owner's buttons
    self.data.setdefault("offered", {})         # thread scope -> when the bot offered help there

  def save(self) -> None:
    tmp = self.path.with_suffix(".tmp")
    tmp.write_text(json.dumps(self.data, indent=1))
    os.replace(tmp, self.path)

  @property
  def threads(self) -> dict:
    return self.data["threads"]

  def seen(self, key: str) -> bool:
    if key in self.data["seen"]:
      return True
    self.data["seen"] = (self.data["seen"] + [key])[-SEEN_KEEP:]
    return False

  def log(self, **entry) -> None:
    entry["at"] = int(time.time())
    self.data["activity"] = ([entry] + self.data["activity"])[:ACTIVITY_KEEP]


class Bridge:
  def __init__(self, api: Mobius, state: State, *, origin: str = ""):
    self.api = api
    self.state = state
    self.origin = origin.rstrip("/")
    self.bot_user = ""
    self.bot_name = ""
    self.team_name = ""
    self.team_id = ""
    self.status = {"state": "starting"}
    self.locks: dict[str, asyncio.Lock] = {}
    self.watchers: dict[str, asyncio.Task] = {}
    self.inflight: set[asyncio.Task] = set()
    self.schedule_tasks: dict[str, asyncio.Task] = {}
    self._users: dict[str, tuple[float, dict]] = {}
    self._channels: dict[str, tuple[float, str]] = {}
    self.channel_choices: dict = {}   # the owner's channels-owner.json, refreshed each watch tick
    self.look_tasks: dict[str, asyncio.Task] = {}
    self._listed_at = 0.0

  # Slack helpers --------------------------------------------------------------

  async def slack(self, method: str, params: dict | None = None, **kw) -> dict:
    return await asyncio.to_thread(self.api.slack, method, params, **kw)

  async def whoami(self) -> None:
    info = await self.slack("auth.test")
    self.bot_user = info.get("user_id", "")
    self.bot_name = info.get("user", "")
    self.team_name = info.get("team", "")
    self.team_id = info.get("team_id", "")

  async def user(self, uid: str) -> dict:
    hit = self._users.get(uid)
    if hit and time.time() - hit[0] < CACHE_SECONDS:
      return hit[1]
    data = (await self.slack("users.info", {"user": uid})).get("user") or {}
    self._users[uid] = (time.time(), data)
    return data

  async def where(self, msg: core.Incoming) -> str:
    if msg.is_dm:
      return "a direct message to the Möbius bot"
    hit = self._channels.get(msg.channel)
    if not hit or time.time() - hit[0] > CACHE_SECONDS:
      try:
        name = (await self.slack("conversations.info", {"channel": msg.channel}))["channel"]["name"]
      except (SlackError, KeyError):
        name = msg.channel
      hit = (time.time(), name)
      self._channels[msg.channel] = hit
    return f"#{hit[1]}"

  async def access(self) -> dict | None:
    """The owner's decisions, read fresh for every message so a change takes
    effect at once. None when they can't be read: then nobody gets in."""
    def read() -> dict | None:
      status, _, payload = self.api.request(
        "GET", f"/api/storage/apps/{self.api.app_id}/{ACCESS_FILE}")
      if status == 404:
        return {}  # the owner hasn't decided about anyone yet
      if status != 200:
        return None
      try:
        data = json.loads(payload)
      except ValueError:
        return None
      return data if isinstance(data, dict) else None
    return await asyncio.to_thread(read)

  async def record_request(self, user: dict, where: str, msg: core.Incoming) -> None:
    """Add or refresh this person's access request for the owner's window.

    Only this job writes the requests file; the window decides by writing the
    owner's access file, so the two never race. The owner hears about a new
    request once, and again only if it is still undecided a day later. The
    message gets a waiting reaction everyone can see, and its place is kept
    so the person can be told in that thread once the owner decides."""
    requests = self.state.data.setdefault("requests", {})
    who = core.person(user)
    now = int(time.time())
    entry = requests.get(who["id"]) or {"first_at": now, "count": 0, "notified_at": 0}
    if entry.get("resolved"):  # asked before, decided, and now neither again
      entry = {"first_at": now, "count": 0, "notified_at": 0}
    waiting = (entry.get("waiting") or []) + [
      {"channel": msg.channel, "ts": msg.ts, "thread_ts": msg.thread_ts, "dm": msg.is_dm}]
    entry.update(who, last_at=now, where=where, count=entry["count"] + 1,
                 waiting=waiting[-WAITING_KEEP:])
    requests[who["id"]] = entry
    notify = now - entry.get("notified_at", 0) > REQUEST_RENOTIFY_SECONDS
    if notify:
      entry["notified_at"] = now
    self.state.save()
    await self.react(True, msg.channel, msg.ts, WAITING_REACTION)
    await self.publish_requests()
    if notify:
      await asyncio.to_thread(self.api.request, "POST", "/api/notifications/send", {
        "title": "Slack access request",
        "body": f"{who['name']} asked to use the Möbius bot in {where}. Allow or block them in Slack Bridge.",
        "source_type": "app", "source_id": str(self.api.app_id),
        "target": f"/shell/?app={self.api.app_id}",
        "tag": f"slack-access.{who['id']}",
      })

  async def record_member(self, user: dict, where: str) -> None:
    """Note a workspace member who used the bot through workspace access, so
    the owner can see them and raise them to Full or block them. Quiet: no
    notification, since every member is let in at Limited."""
    members = self.state.data.setdefault("members", {})
    who = core.person(user)
    now = int(time.time())
    entry = members.get(who["id"]) or {"first_at": now, "count": 0}
    entry.update(who, last_at=now, where=where, count=entry["count"] + 1)
    members[who["id"]] = entry
    self.state.save()
    await self.publish_requests()

  async def publish_requests(self) -> None:
    requests = self.state.data.get("requests") or {}
    members = self.state.data.get("members") or {}
    await asyncio.to_thread(
      self.api.request, "PUT", f"/api/storage/apps/{self.api.app_id}/{REQUESTS_FILE}",
      {"requests": [r for r in requests.values() if not r.get("resolved")],
       "members": list(members.values()),
       "updated_at": int(time.time())})

  async def settle_requests(self) -> None:
    """Pass on the owner's answer: an allowed person gets a direct message from
    the bot, a blocked one hears nothing; either way the waiting mark comes off."""
    requests = self.state.data.get("requests") or {}
    open_ids = [uid for uid, r in requests.items() if not r.get("resolved")]
    if not open_ids:
      return
    decisions = await self.access()
    if decisions is None:
      return
    allowed, blocked = core.allowed_ids(decisions), core.blocked_ids(decisions)
    # Members of this workspace are let in at Limited, so any of them still
    # waiting from before is let in and told so.
    allowed = allowed | {uid for uid in open_ids if uid not in blocked
                         and self.team_id and requests[uid].get("team_id") == self.team_id}
    changed = False
    for uid in open_ids:
      if uid not in allowed and uid not in blocked:
        continue
      entry = requests[uid]
      entry["resolved"] = "allowed" if uid in allowed else "blocked"
      changed = True
      self.state.save()  # never tell anyone twice, even if posting fails below
      waiting = entry.get("waiting") or []
      for place in waiting:
        await self.react(False, place["channel"], place["ts"], WAITING_REACTION)
      if entry["resolved"] == "allowed":  # a decline is not announced
        # A direct message from the bot, wherever they asked.
        notice = {"channel": uid, "text": core.ACCESS_GRANTED}
        try:
          await self.slack("chat.postMessage", notice, as_json=True)
        except SlackError as exc:
          self.state.log(user=uid, where=uid, outcome="access notice failed",
                         detail=str(exc)[:200])
      self.state.log(user=uid, name=entry.get("name"), where=entry.get("where"),
                     outcome=entry["resolved"])
    if changed:
      self.state.save()
      await self.publish_requests()

  async def post(self, channel: str, thread_ts: str, markdown: str) -> None:
    for part in core.split_markdown(markdown) or ["(empty reply)"]:
      message = {
        "channel": channel, "text": core.fallback_text(part),
        "blocks": [{"type": "markdown", "text": part}], "unfurl_links": False,
      }
      if thread_ts:  # none for a scheduled post: it starts its own message
        message["thread_ts"] = thread_ts
      await self.slack("chat.postMessage", message, as_json=True)

  async def post_files(self, thread: dict, files) -> None:
    """Upload the files an answer delivered into its thread, after its text.

    Slack's upload is three steps: ask for a one-time address, send the
    bytes there, then share the uploaded files into the thread. Anything
    that can't be uploaded is said in the thread, never silently dropped."""
    chosen, problems = core.files_to_upload(files)
    shared = []
    for item in chosen:
      try:
        data = await asyncio.to_thread(self.api.generated_file, thread["chat_id"], item["name"])
        slot = await self.slack("files.getUploadURLExternal",
                                {"filename": item["name"], "length": len(data)})
        await asyncio.to_thread(self.api.upload_bytes, slot["upload_url"], data)
        shared.append({"id": slot["file_id"], "title": item["name"]})
      except SlackError as exc:
        if "missing_scope" in str(exc):
          problems = [core.FILES_SCOPE_MISSING]
          shared = []
          break
        problems.append(f"{item['name']} couldn't be uploaded ({str(exc)[:80]})")
      except Exception as exc:  # noqa: BLE001 - say so in the thread, keep running
        problems.append(f"{item['name']} couldn't be read from Möbius")
        self.state.log(where=thread["channel"], chat_id=thread["chat_id"],
                       outcome="file read failed", detail=f"{type(exc).__name__}: {str(exc)[:150]}")
    if shared:
      try:
        # Form-encoded, with files as a JSON string, as Slack documents it.
        await self.slack("files.completeUploadExternal", {
          "files": json.dumps(shared), "channel_id": thread["channel"],
          "thread_ts": thread["thread_ts"]})
        self.state.log(where=thread["channel"], chat_id=thread["chat_id"],
                       outcome=f"uploaded {len(shared)} file{'s' if len(shared) > 1 else ''}")
      except SlackError as exc:
        problems = [core.FILES_SCOPE_MISSING] if "missing_scope" in str(exc) else [
          f"Slack refused to share the files ({str(exc)[:80]})"]
    if problems:
      note = "_" + "; ".join(problems) + "._" + self.link_suffix(thread["chat_id"])
      try:
        await self.post(thread["channel"], thread["thread_ts"], note)
      except SlackError:
        pass

  def completion_posts(self, result: dict, threads: dict):
    for review in result["completions"]:
      thread = threads.get(review["chat_id"])
      if thread and not thread.get("watching"):
        verdict = REVIEW_VERDICTS[review["verdict"]]
        yield (review["key"], thread["channel"], thread["thread_ts"],
               f"**{verdict}** · [{review['pr']}]({review['url']})")
    for decision in result.get("lesson_decisions", []):
      if not self.team_id or decision["team"] != self.team_id:
        continue
      if "chat_id" in decision:
        thread = threads.get(decision["chat_id"])
        if not thread or thread.get("watching"):
          continue
      else:
        thread = decision
      yield (decision["key"], thread["channel"], thread["thread_ts"],
             LESSON_DECISION_MESSAGES[decision["status"]])

  async def deliver_review_completions(self) -> None:
    # The original chat may have gone idle hours ago. Its persisted thread
    # mapping, not a model-chosen channel or a guessed PR match, is the address.
    team_scope = f"slack:{self.team_id}:"
    threads = {t["chat_id"]: t for scope, t in self.state.threads.items()
               if not t.get("watching") and (not self.team_id or scope.startswith(team_scope))}
    receipts = self.state.data.setdefault("review_completion_receipts", [])
    chat_ids = list(threads)
    if not chat_ids and not receipts and not self.team_id:
      return
    for offset in range(0, max(1, len(chat_ids)), 100):
      acknowledged = receipts[:100]
      query = {"chat_ids": chat_ids[offset:offset + 100], "delivered": acknowledged}
      if self.team_id:
        query["team"] = self.team_id
      status, _, raw = await asyncio.to_thread(self.api.request, "POST", REVIEW_COMPLETIONS_PATH, query)
      if status in (403, 404):  # optional integration, not enabled on every instance
        return
      if status != 200:
        raise RuntimeError(f"Review Bot completion check returned HTTP {status}.")
      result = json.loads(raw)
      self.status["review_completions_checked_at"] = int(time.time())
      if self.team_id and "lesson_decisions" in result:
        self.status["review_lesson_decisions_checked_at"] = self.status["review_completions_checked_at"]
      if acknowledged:
        del receipts[:len(acknowledged)]
        self.state.save()
      for key, channel, thread_ts, message in self.completion_posts(result, threads):
        if key in receipts:
          continue
        try:
          await self.post(channel, thread_ts, message)
        except SlackError as exc:
          self.state.log(outcome="review reply failed", detail=str(exc)[:200])
          self.state.save()
          if str(exc) == "ratelimited":
            return
          continue
        receipts.append(key)
        self.state.save()

  async def react(self, add: bool, channel: str, ts: str, name: str = "eyes") -> None:
    try:
      await self.slack("reactions.add" if add else "reactions.remove",
                       {"channel": channel, "timestamp": ts, "name": name})
    except SlackError:
      pass  # a reaction is a courtesy, never a reason to fail the turn

  def chat_link(self, chat_id: str) -> str:
    return f"{self.origin}/shell/?chat={chat_id}" if self.origin else ""

  async def create_chat(self, body: dict, wanted: dict | None) -> str:
    """Create a scoped chat without a turn, confined to ``wanted`` when given.

    A confined chat must have Möbius echo the confined access back before any
    turn goes to it: an older Möbius ignores the request, and a turn must
    never run in a chat the limit does not hold for. Such a Möbius is
    remembered for a few hours, so confined requests are refused without
    leaving an empty chat behind each time."""
    if wanted:
      if time.time() - float(self.state.data.get("confine_unavailable_at") or 0) < CONFINE_RETRY_SECONDS:
        raise LimitUnavailable()
      body = {**body, "agent_access": wanted}
    created = await asyncio.to_thread(self.api.json, "POST", "/api/app-chats", {
      k: v for k, v in body.items() if k not in ("content", "cid")})
    if wanted and created.get("agent_access") != wanted:
      self.state.data["confine_unavailable_at"] = int(time.time())
      self.state.save()
      if created.get("id"):  # never used: keep it out of the owner's chat list
        try:
          await asyncio.to_thread(self.api.json, "PATCH", f"/api/app-chats/{created['id']}",
                                  {"owner_visible": False})
        except Exception:  # noqa: BLE001 - tidying only
          pass
      raise LimitUnavailable()
    if wanted:
      self.state.data.pop("confine_unavailable_at", None)
    return created["id"]

  async def start_chat(self, body: dict, level: str, access: dict | None = None) -> dict:
    """Start a scoped chat and its first turn at this level, or with exactly
    ``access`` when given (a watched channel's web-only looks)."""
    wanted = access or core.start_access(level).get("agent_access")
    if wanted:
      await self.create_chat(body, wanted)
      body = {**body, "agent_access": wanted}
    return await asyncio.to_thread(self.api.json, "POST", "/api/app-chats/start", body)

  def _not_passed_on(self, msg: core.Incoming, where: str, name: str, why: str,
                     exc: Exception) -> str:
    """Log one file that won't reach the agent; returns how it is named to it."""
    reason = str(exc).removeprefix("files.info: ") or type(exc).__name__
    if reason == "missing_scope":
      reason = "the app needs the files:read scope"
    self.state.log(user=msg.user, where=where, outcome="file not passed on",
                   detail=f"{name}: {why}: {reason[:150]}")
    return f"{name} ({why}: {reason[:120]})"

  async def choose_files(self, msg: core.Incoming, where: str) -> tuple[list, list[str]]:
    """The images and documents a message carries that can be passed on, and every file
    that can't, named with why. Nothing is downloaded yet.

    A file Slack sent without details (Slack Connect's check_file_info) is
    looked up first, so the type and size limits apply to what it really is."""
    files, skipped = [], []
    for item in msg.files:
      if core.needs_lookup(item):
        try:
          info = await self.slack("files.info", {"file": item["id"]})
          item = core.file_entry(info.get("file")) or item
        except Exception as exc:  # noqa: BLE001 - one file's lookup never loses the message
          skipped.append(self._not_passed_on(msg, where, item["name"], "couldn't look it up", exc))
          continue
      files.append(item)
    chosen, refused = core.files_to_fetch(files)
    return chosen, skipped + refused

  async def attach(self, chat_id: str, chosen: list, msg: core.Incoming,
                   where: str) -> tuple[list, list[str]]:
    """Download each chosen file from Slack and save it into the chat, one
    at a time. Returns the message's attachments and, named with why, any
    file that didn't make it: one file failing never loses the message."""
    attachments, failed = [], []
    for item in chosen:
      try:
        path = core.slack_file_path(item["url"])
        if path is None:
          raise SlackError("Slack gave an unexpected file address")
        mime, data = await asyncio.to_thread(self.api.slack_file, path, item["mimetype"])
      except Exception as exc:  # noqa: BLE001 - e.g. a truncated transfer (IncompleteRead)
        failed.append(self._not_passed_on(msg, where, item["name"], "couldn't download it", exc))
        continue
      try:
        saved = await asyncio.to_thread(
          self.api.upload_to_chat, chat_id, {"name": item["name"], "mime_type": mime, "data": data})
      except Exception as exc:  # noqa: BLE001 - the text still goes, the file is named
        self._not_passed_on(msg, where, item["name"], "upload", exc)
        failed.append(f"{item['name']} (Möbius couldn't save it)")
        continue
      attachments.append({"name": saved["name"], "size": saved.get("size", 0),
                          "mime_type": saved.get("mime_type", "")})
    return attachments, failed

  # Events ---------------------------------------------------------------------

  async def on_event(self, payload: dict) -> None:
    msg = core.parse_event(payload, self.bot_user)
    if msg is None:
      return
    if self.state.seen(f"{msg.channel}:{msg.ts}"):
      return  # Slack retried, or delivered the same message twice
    known = (any(core.thread_key(msg.scope, level) in self.state.threads
                 for level in core.LEVELS) or msg.scope in self.state.data["offered"])
    if not core.wants_turn(msg, known):
      if not msg.is_dm and msg.thread_ts != msg.ts and msg.channel in self.watched():
        await self.collect(msg)  # a thread reply: history reading only sees top-level messages
      return
    user = await self.user(msg.user)
    decisions = await self.access()
    if decisions is None:
      access = core.Access(False, CHECK_FAILED)
    else:
      asked = (self.state.data.get("requests") or {}).get(msg.user) or {}
      pending = bool(asked) and not asked.get("resolved")
      access = core.decide_access(user, decisions, requested=pending, team=self.team_id)
    if access.member:
      await self.record_member(user, await self.where(msg))
    if not access.allowed:
      where = await self.where(msg)
      if access.request:
        await self.record_request(user, where, msg)
      self.state.log(user=msg.user, name=core.display_name(user), where=where,
                     outcome="refused", detail=access.reason or "bot or deactivated user")
      self.state.save()
      if access.reason == CHECK_FAILED:  # a fault, not a decision: say so
        await self.post(msg.channel, msg.thread_ts, CHECK_FAILED)
      return
    key = core.thread_key(msg.scope, access.level)
    lock = self.locks.setdefault(key, asyncio.Lock())
    async with lock:
      await self.forward(msg, user, access.level, decisions)

  async def forward(self, msg: core.Incoming, user: dict, level: str,
                    decisions: dict | None = None) -> None:
    key = core.thread_key(msg.scope, level)
    names = {}
    for uid in {m for m in core._MENTION.findall(msg.text) if m != self.bot_user}:
      try:
        names[uid] = core.display_name(await self.user(uid))
      except SlackError:
        pass
    text = core.clean_text(msg.text, self.bot_user, names)
    lesson = core.review_lesson(text)
    if lesson is not None and await self.propose_review_lesson(msg, lesson, key):
      return
    where = await self.where(msg)
    await self.react(True, msg.channel, msg.ts)
    thread = self.state.threads.get(key)
    # A new chat learns who it is with from its standing instructions; after
    # that, only someone other than the last person to write is named.
    newcomer = thread is not None and (thread.get("asker") or {}).get("id") != msg.user
    content = core.agent_message(text, core.sender(user, msg.user) if newcomer else "")
    background = await self.background(msg, where, decisions) if thread is None else ""

    def compose(problems: list[str]) -> str:
      # The sender's words, then what came attached, then the channel context.
      return (content + core.file_note(problems)
              + (f"\n\n{background}" if background else ""))

    async def send(chat_id: str) -> None:
      attachments, failed = await self.attach(chat_id, chosen, msg, where)
      payload = {"content": compose(skipped + failed), "cid": cid}
      if attachments:
        payload["attachments"] = attachments
      await asyncio.to_thread(self.api.json, "POST", f"/api/chats/{chat_id}/messages", payload)

    since = int(time.time() * 1000) - 1000
    cid = str(uuid.uuid4())
    try:
      chosen, skipped = await self.choose_files(msg, where) if msg.files else ([], [])
      if thread is None:
        label = f"{where} · {core.display_name(user)}"[:120]
        title = (f"Slack: {text}" if text else core.untitled(chosen))[:80]
        body = {
          "scope": key, "scope_label": label, "title": title,
          "system_prompt": core.conversation_prompt(
            self.api.app_id, level, who=core.sender(user, msg.user), where=where,
            notes=core.notes_for(self.notes(msg.channel), level)),
          "owner_visible": True,
        }
        if chosen:
          # Files need the chat to exist first, so it is created empty and
          # its first turn sent as an ordinary message carrying them. The
          # thread is kept from here, so a retry reuses the chat. Creating
          # it also settles confinement, so nothing is downloaded for a
          # turn that can't run.
          chat_id = await self.create_chat(body, core.start_access(level).get("agent_access"))
        else:
          started = await self.start_chat({**body, "content": compose(skipped), "cid": cid}, level)
          chat_id = started.get("chat_id")
          if not chat_id:
            raise RuntimeError(f"no chat started: {started}")
        thread = {"chat_id": chat_id, "channel": msg.channel,
                  "thread_ts": msg.thread_ts, "posted": [], "level": level}
        self.state.threads[key] = thread
        if chosen:
          await send(chat_id)
      else:
        await send(thread["chat_id"])
    except Exception as exc:  # noqa: BLE001 - tell the sender, keep running
      await self.react(False, msg.channel, msg.ts)
      unenforced = isinstance(exc, LimitUnavailable)
      self.state.log(user=msg.user, where=where, outcome="failed",
                     detail="limited access not enforced by this Möbius" if unenforced
                     else str(exc)[:200])
      self.state.save()
      await self.post(msg.channel, msg.thread_ts, LIMIT_UNAVAILABLE if unenforced else
                      "Möbius couldn't take this request right now. Please try again shortly.")
      return
    thread.setdefault("pending", []).append({"ts": msg.ts})
    # Who asked last and where: a schedule set up in this turn posts there.
    thread["where"] = where
    thread["asker"] = {"id": msg.user, "name": core.display_name(user)}
    if not thread.get("watching"):
      thread["since"] = since  # a follow-up joins the answer already owed
      thread["watch_started"] = time.time()
    thread["watching"] = True
    self.state.log(user=msg.user, name=core.display_name(user), where=where,
                   chat_id=thread["chat_id"], outcome="sent", level=level)
    self.state.save()
    self.watch(key)

  async def propose_review_lesson(self, msg: core.Incoming, lesson: str, key: str) -> bool:
    if not lesson:
      answer = "Write your suggestion after **teach Review Bot:** and I’ll save it for approval."
    elif len(lesson) > 2000:
      answer = "Keep a suggestion under 2,000 characters and send it again."
    else:
      thread = self.state.threads.get(key) or {}
      try:
        status, _, payload = await asyncio.to_thread(
          self.api.request, "POST", REVIEW_LESSON_PATH,
          {"text": lesson, "team": msg.team, "channel": msg.channel, "ts": msg.ts,
           "thread_ts": msg.thread_ts, "user": msg.user, "chat_id": thread.get("chat_id")},
        )
        if status in (403, 404):  # optional integration; use normal chat when absent
          return False
        if status != 200:
          raise RuntimeError(f"Review Bot lesson submission returned HTTP {status}.")
        answer = ("Suggestion saved. It’s waiting for approval in Review Bot."
                  if json.loads(payload)["status"] == "pending"
                  else "Review Bot already received this suggestion.")
      except (OSError, RuntimeError, ValueError, KeyError) as exc:
        self.state.log(outcome="review suggestion failed", detail=str(exc)[:200])
        answer = "I couldn’t confirm that Review Bot saved the suggestion. Check its approval queue before resending."
    self.state.save()
    await self.post(msg.channel, msg.thread_ts, answer)
    return True

  # Replies ----------------------------------------------------------------------

  def watch(self, scope: str) -> None:
    task = self.watchers.get(scope)
    if task and not task.done():
      return
    self.watchers[scope] = asyncio.create_task(self.follow(scope))

  async def follow(self, scope: str) -> None:
    """Post the chat's answers into the thread until it is idle and answered."""
    thread = self.state.threads[scope]
    chat_id = thread["chat_id"]
    # Saved with the thread, so the job restarting every RUN_SECONDS
    # doesn't restart the GIVE_UP_SECONDS clock.
    if "watch_started" not in thread:  # saved before 0.5.1
      thread["watch_started"] = time.time()
      self.state.save()
    started = float(thread["watch_started"])
    last_busy = time.time()
    failures = 0
    while time.time() - started < GIVE_UP_SECONDS:
      await asyncio.sleep(POLL_SECONDS)
      try:
        chat = await asyncio.to_thread(self.api.read_chat, chat_id)
        failures = 0
      except Exception as exc:  # noqa: BLE001 - transient unless it persists
        failures += 1
        if failures == READ_FAILURES_BEFORE_GIVING_UP:
          self.state.log(where=thread["channel"], chat_id=chat_id, outcome="read failed",
                         detail=f"{type(exc).__name__}: {str(exc)[:200]}")
          await self.finish(scope, "Möbius is working on this, but the bridge can't read "
                            "the answer back." + self.link_suffix(chat_id))
          return
        continue
      if not core.chat_is_idle(chat) or chat.get("pending_question_id"):
        last_busy = time.time()  # working, or waiting on the owner's card
      if not core.chat_is_idle(chat):
        continue
      posted = set(thread.get("posted") or [])
      reply = core.finished_reply(chat, int(thread.get("since") or 0), posted)
      if reply is None:
        if time.time() - last_busy > NO_ANSWER_SECONDS:
          await self.finish(scope, "Möbius finished without a written answer."
                            + self.link_suffix(chat_id))
          return
        continue
      text = await self.apply_schedule_blocks(thread, reply.text)
      text = await self.apply_note_blocks(thread["channel"], text, thread.get("where") or "",
                                          (thread.get("asker") or {}).get("name") or "someone in Slack",
                                          core.ASK if thread.get("approval") else thread.get("level") or core.FULL)
      text, asked = await self.apply_ask_blocks(thread, text)
      text, suggested = self.apply_suggest_blocks(scope, thread, text)
      cards = [(core.APPROVAL, item) for item in asked] + [(core.SUGGESTION, item) for item in suggested]
      if not text and not cards:
        text = "(no written answer)"
      if reply.asks_owner or chat.get("pending_question_id"):
        text += ("\n\n_Waiting for the Möbius owner to answer a question in Möbius._"
                 + self.link_suffix(chat_id))
      thread["posted"] = (list(posted) + [reply.message_id])[-50:]
      if reply.asks_owner or chat.get("pending_question_id"):
        await self.post(thread["channel"], thread["thread_ts"], text.strip())
        if reply.files:
          await self.post_files(thread, reply.files)
        await self.post_cards(thread, cards)
        thread["since"] = int(time.time() * 1000) - 1000
        self.state.save()
        continue  # the owner's answer starts another turn; keep following it
      await self.finish(scope, text, reply.files, cards)
      return
    await self.finish(scope, "Stopped waiting for Möbius to answer." + self.link_suffix(chat_id))

  def link_suffix(self, chat_id: str) -> str:
    link = self.chat_link(chat_id)
    return f" [Open in Möbius]({link})" if link else ""

  async def finish(self, scope: str, text: str, files=(), cards=()) -> None:
    thread = self.state.threads[scope]
    if text:  # empty when the whole answer was a suggestion, posted as its card
      try:
        await self.post(thread["channel"], thread["thread_ts"], text)
      except SlackError as exc:
        self.state.log(where=thread["channel"], outcome="reply failed", detail=str(exc)[:200])
    if files:
      await self.post_files(thread, files)
    if cards:
      await self.post_cards(thread, cards)
    for item in thread.get("pending") or []:
      await self.react(False, thread["channel"], item["ts"])
    thread["pending"] = []
    thread["watching"] = False
    self.state.save()

  def resume(self) -> None:
    for scope, thread in self.state.threads.items():
      if thread.get("watching"):
        self.watch(scope)

  # Scheduled posts -----------------------------------------------------------------

  @property
  def schedules(self) -> list:
    return self.state.data["schedules"]

  def schedule_run(self, sid: str) -> dict:
    return self.state.data["schedule_runs"].setdefault(sid, {})

  async def apply_schedule_blocks(self, thread: dict, text: str) -> str:
    """Carry out the schedule blocks in an answer before it reaches Slack."""
    if "mobius-schedule" not in text:
      return text
    asker = thread.get("asker") or {}
    where = thread.get("where")
    if not where:  # a thread from before 0.4 never saved its place
      channel = thread["channel"]
      where = await self.where(core.Incoming(
        team="", channel=channel, channel_type="im" if channel.startswith("D") else "channel",
        user="", text="", ts="", thread_ts="", mentioned=False))
    origin = core.ScheduleOrigin(
      channel=thread["channel"], where=where,
      user=asker.get("id") or "", user_name=asker.get("name") or "someone in Slack",
      level=core.ASK if thread.get("approval") else thread.get("level") or core.FULL)
    targets = {raw: await self.schedule_target(raw, origin.user)
               for raw in core.requested_channels(text)}
    text, schedules, changes = core.apply_schedule_blocks(
      text, origin, self.schedules, lambda: uuid.uuid4().hex[:8], int(time.time() * 1000),
      targets)
    if not changes:
      return text
    self.state.data["schedules"] = schedules
    for change in changes:
      item = change.schedule
      if change.kind == "removed":
        self.state.data["schedule_runs"].pop(item["id"], None)
        self.stop_schedule_task(item["id"])
      self.state.log(name=origin.user_name, where=origin.where, outcome=f"schedule {change.kind}",
                     detail=f"{item['title']}: {core.describe_when(item)}")
    self.state.save()
    await self.publish_schedules()
    for change in changes:
      item = change.schedule
      verb = "scheduled" if change.kind == "added" else "stopped"
      body = f"{origin.user_name} {verb} “{item['title']}” in {item.get('where')}"
      if change.kind == "added" and change.elsewhere:
        body += f" (from {item.get('asked_where')})"
      body += f": {core.describe_when(item)}." if change.kind == "added" else "."
      if change.kind == "added":
        body += " It runs with web access only; give it full access in Slack Bridge if it needs more."
      await asyncio.to_thread(self.api.request, "POST", "/api/notifications/send", {
        "title": "Slack schedule " + change.kind, "body": body[:900],
        "source_type": "app", "source_id": str(self.api.app_id),
        "target": f"/shell/?app={self.api.app_id}", "tag": f"slack-schedule.{item['id']}",
      })
    return text

  async def bot_channels(self) -> dict:
    """Channels the bot is in, id -> name (public and private)."""
    found, cursor = {}, ""
    for _ in range(20):
      params = {"types": "public_channel,private_channel", "exclude_archived": "true",
                "limit": "200"}
      if cursor:
        params["cursor"] = cursor
      data = await self.slack("users.conversations", params)
      for ch in data.get("channels") or []:
        found[ch.get("id")] = ch.get("name") or ch.get("id")
      cursor = (data.get("response_metadata") or {}).get("next_cursor") or ""
      if not cursor:
        break
    return found

  async def is_member(self, channel: str, user: str) -> bool:
    cursor = ""
    for _ in range(50):
      params = {"channel": channel, "limit": "1000"}
      if cursor:
        params["cursor"] = cursor
      data = await self.slack("conversations.members", params)
      if user in (data.get("members") or []):
        return True
      cursor = (data.get("response_metadata") or {}).get("next_cursor") or ""
      if not cursor:
        return False
    return False

  async def schedule_target(self, raw: str, user: str):
    """The channel a schedule block names, checked with Slack: a ScheduleTarget
    when the bot is in it and ``user`` is a member, else the reason it isn't."""
    ref = core.channel_ref(raw)
    if ref is None:
      return f"{raw} isn't a Slack channel; name it like #dev-team"
    if not user:
      return "the bridge couldn't tell who asked"
    try:
      channels = await self.bot_channels()
      kind, value = ref
      if kind == "id":
        channel = value if value in channels else ""
      else:
        channel = next((cid for cid, name in channels.items() if name.lower() == value), "")
      if not channel:
        return (f"the Möbius bot isn't in {raw}; invite it there first "
                "(it can only post in channels it's in)")
      if not await self.is_member(channel, user):
        return f"you're not a member of #{channels[channel]}, so you can't schedule posts there"
    except SlackError as exc:
      self.state.log(outcome="schedule channel check failed", detail=str(exc)[:200])
      return f"Slack couldn't confirm {raw} right now; try again shortly"
    return core.ScheduleTarget(channel=channel, where=f"#{channels[channel]}")

  async def publish_schedules(self) -> None:
    """The window's copy: every schedule with how its last run went."""
    runs = self.state.data["schedule_runs"]
    listed = []
    for item in self.schedules:
      run = runs.get(item["id"]) or {}
      listed.append({**item, "when": core.describe_when(item), "last": run.get("last"),
                     "running": bool(run.get("pending"))})
    await asyncio.to_thread(
      self.api.request, "PUT", f"/api/storage/apps/{self.api.app_id}/{core.SCHEDULES_FILE}",
      {"schedules": listed, "updated_at": int(time.time())})

  async def owner_schedule_choices(self) -> dict | None:
    """The owner's pauses and deletions from the window; None if unreadable."""
    def read() -> dict | None:
      status, _, payload = self.api.request(
        "GET", f"/api/storage/apps/{self.api.app_id}/{SCHEDULE_OWNER_FILE}")
      if status == 404:
        return {}
      if status != 200:
        return None
      try:
        data = json.loads(payload)
      except ValueError:
        return None
      return data if isinstance(data, dict) else None
    return await asyncio.to_thread(read)

  async def tick_schedules(self, now: float | None = None) -> None:
    """Drop what the owner deleted, then start every scheduled post now owed."""
    choices = await self.owner_schedule_choices()
    if choices is None:
      return  # can't tell what the owner paused, so post nothing this round
    deleted = set(choices.get("deleted") or [])
    paused = set(choices.get("paused") or [])
    if any(s["id"] in deleted for s in self.schedules):
      self.state.data["schedules"] = [s for s in self.schedules if s["id"] not in deleted]
      for sid in deleted:
        self.state.data["schedule_runs"].pop(sid, None)
        self.stop_schedule_task(sid)  # a post being written is never posted
      self.state.save()
      await self.publish_schedules()
    now = time.time() if now is None else now
    for item in self.schedules:
      sid = item["id"]
      task = self.schedule_tasks.get(sid)
      if task and not task.done():
        continue  # it checks the owner's choices again just before posting
      if sid in paused:
        run = self.schedule_run(sid)
        if run.pop("pending", None):  # owed from an earlier run: drop it, never post it late
          run["last"] = {"outcome": "stopped", "detail": "Paused before the post went out.",
                         "at": int(now)}
          self.state.save()
          await self.publish_schedules()
        continue
      run = self.schedule_run(sid)
      if run.get("pending"):
        self.start_schedule_task(item)  # a post owed from an earlier run of the bridge
        continue
      slot = core.schedule_due(item, float(run.get("slot") or 0), now)
      if slot is None:
        continue
      run["slot"] = slot  # claimed before it starts, so it is never posted twice
      self.state.save()
      self.start_schedule_task(item)

  def schedule_access(self, item: dict, choices: dict) -> dict | None:
    """What a run may reach: the web only, unless the owner gave this schedule
    full access in the window (None: the bridge's own access)."""
    return None if item["id"] in (choices.get("full") or []) else core.SCHEDULE_ACCESS

  async def check_creator(self, item: dict) -> None:
    """A schedule waits while the person who set it up can't use the bot (blocked,
    or no longer let in): it posts again once they can."""
    uid = (item.get("created_by") or {}).get("id") or ""
    decisions = await self.access()
    if decisions is None:
      raise ScheduleProblem("Möbius couldn't check who may use the bot right now.")
    try:
      user = await self.user(uid) if uid else {}
    except SlackError:
      raise ScheduleProblem("Slack couldn't confirm that its creator still has access.") from None
    if not uid or not core.decide_access(user, decisions, False, team=self.team_id).allowed:
      raise ScheduleHeld("Waiting: the person who set it up no longer has access. It posts "
                         "again if they get access back; delete it if it should stop.")

  async def schedule_stopped(self, item: dict) -> str:
    """Why a post that is ready must not go out ('' when it may): the owner
    deleted or paused the schedule, or someone stopped it from Slack, while
    it was being written. Unreadable choices count as stopped."""
    if all(s["id"] != item["id"] for s in self.schedules):
      return "It was stopped while the post was being written."
    choices = await self.owner_schedule_choices()
    if choices is None:
      return "Möbius couldn't confirm it was still on."
    if item["id"] in (choices.get("deleted") or []):
      return "It was deleted while the post was being written."
    if item["id"] in (choices.get("paused") or []):
      return "It was paused while the post was being written."
    return ""

  def start_schedule_task(self, item: dict) -> None:
    self.schedule_tasks[item["id"]] = asyncio.create_task(self.run_schedule(item))

  def stop_schedule_task(self, sid: str) -> None:
    task = self.schedule_tasks.pop(sid, None)
    if task and not task.done():
      task.cancel()

  async def run_schedule(self, item: dict) -> None:
    sid = item["id"]
    run = self.schedule_run(sid)
    record: dict = {}
    try:
      if not run.get("pending"):
        await self.check_creator(item)
        choices = await self.owner_schedule_choices()
        if choices is None:
          raise ScheduleProblem("Möbius couldn't read your schedule choices right now.")
        when = f"{datetime.now(core._zone(item['tz'])):%A %-d %B %Y, %H:%M} ({item['tz']})"
        since = int(time.time() * 1000) - 1000
        access = self.schedule_access(item, choices)
        try:
          started = await self.start_chat({
            "scope": f"schedule:{sid}:{since}",
            "scope_label": f"{item.get('where')} · scheduled",
            "title": f"Scheduled: {item['title']}"[:80],
            "system_prompt": core.SCHEDULED_SYSTEM_PROMPT, "owner_visible": True,
            "content": core.scheduled_request(item, when, run.get("last_text") or ""),
            "cid": str(uuid.uuid4()),
          }, core.FULL if access is None else core.LIMITED, access=access)
        except LimitUnavailable:
          raise ScheduleProblem("This Möbius can't keep a scheduled post to web access yet; "
                                "update Möbius, or give this schedule full access.") from None
        if not started.get("chat_id"):
          raise ScheduleProblem("Möbius couldn't start writing the post.")
        run["pending"] = {"chat_id": started["chat_id"], "since": since, "started": time.time()}
        self.state.save()
        await self.publish_schedules()
      pending = run["pending"]
      record["chat_id"] = pending["chat_id"]
      text = await self.scheduled_text(pending)
      stopped = await self.schedule_stopped(item)
      if stopped:
        record.update(outcome="stopped", detail=stopped)
      elif text.upper().startswith(core.SCHEDULE_SKIP):
        record.update(outcome="skipped", detail=text[len(core.SCHEDULE_SKIP):].strip()[:200])
      else:
        await self.post(item["channel"], "", text)
        record["outcome"] = "posted"
        run["last_text"] = text[:6000]
    except asyncio.CancelledError:
      raise  # the bridge is handing over (or the schedule was deleted)
    except ScheduleHeld as exc:
      record.update(outcome="waiting", detail=str(exc))
    except ScheduleProblem as exc:
      record.update(outcome="failed", detail=str(exc))
    except SlackError as exc:
      record.update(outcome="failed", detail=f"Slack refused the post ({str(exc)[:150]}).")
    except Exception as exc:  # noqa: BLE001 - recorded for the owner, never fatal
      record.update(outcome="failed", detail=f"{type(exc).__name__}: {str(exc)[:150]}")
    record["at"] = int(time.time())
    run.pop("pending", None)
    held_before = run.get("last", {}).get("outcome") == "waiting"
    run["last"] = record
    self.state.log(where=item.get("where"), chat_id=record.get("chat_id"),
                   outcome=f"scheduled post {record['outcome']}",
                   detail=f"{item['title']}" + (f": {record['detail']}" if record.get("detail") else ""))
    self.state.save()
    await self.publish_schedules()
    if record["outcome"] == "failed" or (record["outcome"] == "waiting" and not held_before):
      await asyncio.to_thread(self.api.request, "POST", "/api/notifications/send", {
        "title": f"“{item['title']}” didn't post",
        "body": f"Scheduled post for {item.get('where')}: {record['detail']}"[:900],
        "source_type": "app", "source_id": str(self.api.app_id),
        "target": f"/shell/?app={self.api.app_id}", "tag": f"slack-schedule.{sid}",
      })

  async def scheduled_text(self, pending: dict) -> str:
    """Wait for the scheduled chat's finished post."""
    chat_id, since = pending["chat_id"], int(pending["since"])
    began = float(pending.get("started") or time.time())
    last_busy = time.time()
    while time.time() - began < SCHEDULE_AGENT_SECONDS:
      await asyncio.sleep(POLL_SECONDS)
      try:
        chat = await asyncio.to_thread(self.api.read_chat, chat_id)
      except Exception:  # noqa: BLE001 - transient; the deadline bounds it
        continue
      if not core.chat_is_idle(chat):
        last_busy = time.time()
        continue
      reply = core.finished_reply(chat, since, set())
      if (reply and reply.asks_owner) or chat.get("pending_question_id"):
        raise ScheduleProblem("Möbius asked a question instead of writing the post.")
      if reply is None:
        if time.time() - last_busy > NO_ANSWER_SECONDS:
          raise ScheduleProblem("Möbius finished without writing the post.")
        continue
      if not reply.text.strip():
        raise ScheduleProblem("Möbius finished without writing the post.")
      return reply.text.strip()
    raise ScheduleProblem("Möbius took too long to write the post.")


  # Ask-first approvals -------------------------------------------------------------

  def new_approval_id(self) -> str:
    # Random, never a counter: the owner's decisions live in app storage, so a
    # reset job state must not let a new request inherit an old "approve".
    return "a" + uuid.uuid4().hex[:12]

  async def apply_ask_blocks(self, thread: dict, text: str) -> tuple[str, list]:
    """Turn an ask-first chat's request for the owner into a pending approval."""
    if "mobius-ask-owner" not in (text or ""):
      return text, []
    asker = thread.get("asker") or {}
    approvals = self.state.data["approvals"]
    waiting = sum(1 for a in approvals.values()
                  if a.get("status") == "pending" and (a.get("person") or {}).get("id") == asker.get("id"))
    origin = {"person": asker, "where": thread.get("where") or "", "channel": thread["channel"],
              "thread_ts": thread["thread_ts"]}
    cleaned, made = core.apply_ask_blocks(text, thread.get("level") or core.FULL, waiting,
                                          self.new_approval_id, int(time.time()), origin)
    for item in made:
      approvals[item["id"]] = item
      self.state.log(user=asker.get("id"), name=asker.get("name"), where=item["where"],
                     outcome="asked the owner", detail=item["task"][:200])
    if made:
      self.state.save()
      await self.publish_approvals()
      for item in made:
        await asyncio.to_thread(self.api.request, "POST", "/api/notifications/send", {
          "title": "A Slack request needs your OK",
          "body": f"{asker.get('name') or 'Someone'} in {item['where'] or 'Slack'}: {item['task']}"[:900],
          "source_type": "app", "source_id": str(self.api.app_id),
          "target": f"/shell/?app={self.api.app_id}", "tag": f"slack-approval.{item['id']}",
        })
    return cleaned, made

  async def publish_approvals(self) -> None:
    items = sorted(self.state.data["approvals"].values(), key=lambda a: a.get("asked_at", 0), reverse=True)
    await asyncio.to_thread(
      self.api.request, "PUT", f"/api/storage/apps/{self.api.app_id}/{APPROVALS_FILE}",
      {"approvals": items[:50], "updated_at": int(time.time())})

  async def owner_approval_choices(self) -> dict | None:
    def read() -> dict | None:
      status, _, payload = self.api.request(
        "GET", f"/api/storage/apps/{self.api.app_id}/{APPROVALS_OWNER_FILE}")
      if status == 404:
        return {}
      if status != 200:
        return None
      try:
        data = json.loads(payload)
      except ValueError:
        return None
      return data if isinstance(data, dict) else None
    return await asyncio.to_thread(read)

  async def settle_approvals(self, now: float | None = None) -> None:
    """Carry out the owner's answers: an approved task runs once with full
    access and answers in its thread; a declined or expired one is said there."""
    approvals = self.state.data["approvals"]
    waiting = [a for a in approvals.values() if a.get("status") == "pending"]
    if not waiting:
      return
    choices = await self.owner_approval_choices()
    # Unreadable answers from the window: a press in Slack still counts, but
    # nothing expires on a guess.
    decisions = (choices or {}).get("decisions") or {}
    now = time.time() if now is None else now
    for item in waiting:
      if item.get("status") != "pending":
        continue  # a press in Slack settled it while the window's answers were read
      verdict = item.get("slack_decision") or decisions.get(item["id"])
      if verdict not in ("approve", "decline"):
        if choices is None or not core.approval_expired(item, now):
          continue
        verdict = "expire"
      item["status"] = {"approve": "approved", "decline": "declined", "expire": "expired"}[verdict]
      item["decided_at"] = int(now)
      self.state.save()  # decided once, even if what follows fails
      person = item.get("person") or {}
      self.state.log(user=person.get("id"), name=person.get("name"), where=item.get("where"),
                     outcome=(f"{item['status']} by {item['decided_by']}" if item.get("slack_decision")
                              and item.get("decided_by") else f"owner {item['status']}"),
                     detail=item["task"][:200])
      await self.close_card(core.APPROVAL, item)
      try:
        if verdict == "approve":
          await self.run_approved(item)
        elif verdict == "decline":
          await self.post(item["channel"], item["thread_ts"],
                          f"{core.decider(item)} didn't approve that request, so it wasn't done.")
        else:
          await self.post(item["channel"], item["thread_ts"],
                          "The request for the Möbius owner expired without an answer, so it wasn't done. "
                          "Ask again if it's still needed.")
      except Exception as exc:  # noqa: BLE001 - recorded for the owner, said in the thread
        item["problem"] = f"{type(exc).__name__}: {str(exc)[:150]}"
        self.state.log(where=item.get("where"), outcome="approval failed", detail=item["problem"])
        if verdict == "approve":
          try:
            await self.post(item["channel"], item["thread_ts"],
                            f"{core.decider(item)} approved it, but Möbius couldn't start the task. "
                            "The owner can see what went wrong in Slack Bridge; ask again later.")
          except SlackError:
            pass
      self.state.save()
    if len(approvals) > 100:
      for aid in sorted(approvals, key=lambda k: approvals[k].get("asked_at", 0))[:len(approvals) - 100]:
        if approvals[aid].get("status") != "pending":
          approvals.pop(aid)
    await self.publish_approvals()

  async def run_approved(self, item: dict) -> None:
    """Start the one-off full-access chat for an approved task and follow its
    answer into the thread it came from."""
    key = f"approved:{item['id']}"
    person = item.get("person") or {}
    since = int(time.time() * 1000) - 1000
    started = await self.start_chat({
      "scope": key, "scope_label": f"{item.get('where') or 'Slack'} · approved for {person.get('name') or 'someone'}"[:120],
      "title": f"Approved: {' '.join(item['task'].split())}"[:80],
      "system_prompt": core.system_prompt(self.api.app_id, core.FULL) + core.APPROVED_PROMPT,
      "owner_visible": True, "content": core.approved_request(item), "cid": str(uuid.uuid4()),
    }, core.FULL)
    chat_id = started.get("chat_id")
    if not chat_id:
      raise RuntimeError(f"no chat started: {started}")
    item["chat_id"] = chat_id
    self.state.threads[key] = {
      "chat_id": chat_id, "channel": item["channel"], "thread_ts": item["thread_ts"], "posted": [],
      "level": core.FULL, "where": item.get("where"), "asker": person, "since": since,
      "watching": True, "watch_started": time.time(), "pending": [], "approval": item["id"],
    }
    self.state.save()
    await self.post(item["channel"], item["thread_ts"],
                    f"✅ {core.decider(item)} approved it. Working on it now with full access.")
    self.watch(key)

  async def run_ticket(self, item: dict, by: str, uid: str, cid: str, since: int) -> None:
    """Start the full-access chat that creates an approved read-along ticket
    and follow its answer, from ``since`` (its first try), into the thread
    the ticket came from."""
    key = item["scope"]
    started = await self.start_chat({
      "scope": key, "scope_label": f"{item.get('where') or 'Slack'} · ticket approved by {by}"[:120],
      "title": f"Ticket: {' '.join(item['action'].split())}"[:80],
      "system_prompt": core.system_prompt(self.api.app_id, core.FULL) + core.TICKET_PROMPT,
      "owner_visible": True, "content": core.approved_ticket(item, by, uid), "cid": cid,
    }, core.FULL)
    chat_id = started.get("chat_id")
    if not chat_id:
      raise RuntimeError(f"no chat started: {started}")
    item["chat_id"] = chat_id
    self.state.threads[key] = {
      "chat_id": chat_id, "channel": item["channel"], "thread_ts": item["thread_ts"], "posted": [],
      "level": core.FULL, "where": item.get("where"), "asker": {"id": uid, "name": by}, "since": since,
      "watching": True, "watch_started": time.time(), "pending": [],
    }
    self.state.save()
    self.watch(key)

  # Approve and Decline buttons for people with Full access --------------------------------------------

  def apply_suggest_blocks(self, scope: str, thread: dict, text: str) -> tuple[str, list]:
    """Turn a full-access chat's suggested actions into pending suggestions."""
    if "mobius-suggest" not in (text or ""):
      return text, []
    level = core.ASK if thread.get("approval") else thread.get("level") or core.FULL
    cleaned, made = core.apply_suggest_blocks(text, level, lambda: "s" + uuid.uuid4().hex[:12],
                                              int(time.time()))
    suggestions = self.state.data["suggestions"]
    for item in made:
      item.update(scope=scope, chat_id=thread["chat_id"], channel=thread["channel"],
                  thread_ts=thread["thread_ts"], where=thread.get("where") or "")
      suggestions[item["id"]] = item
      self.state.log(where=item["where"], chat_id=item["chat_id"], outcome="suggested",
                     detail=item["action"][:200])
    self.prune_suggestions()
    if made:
      self.state.save()
    return cleaned, made

  def prune_suggestions(self) -> None:
    """Keep only the newest suggestions, whichever path made them."""
    suggestions = self.state.data["suggestions"]
    if len(suggestions) > core.SUGGESTIONS_KEEP:
      for sid in sorted(suggestions, key=lambda k: suggestions[k].get("asked_at", 0))[:len(suggestions) - core.SUGGESTIONS_KEEP]:
        suggestions.pop(sid)

  async def post_cards(self, thread: dict, cards) -> None:
    """Post each pending decision in its thread with the owner's buttons."""
    for kind, item in cards:
      message = {"channel": thread["channel"], "text": core.card_fallback(kind, item),
                 "blocks": core.card_blocks(kind, item), "unfurl_links": False}
      if thread.get("thread_ts"):
        message["thread_ts"] = thread["thread_ts"]
      try:
        sent = await self.slack("chat.postMessage", message, as_json=True)
      except SlackError as exc:
        self.state.log(where=thread.get("where") or thread["channel"], outcome="buttons failed",
                       detail=str(exc)[:200])
        continue
      item["card"] = {"channel": sent.get("channel") or thread["channel"], "ts": sent.get("ts") or ""}
    self.state.save()

  async def close_card(self, kind: str, item: dict) -> None:
    """Swap a decided card's buttons for its outcome. Best effort: the
    decision itself is already kept."""
    card = item.get("card") or {}
    if not card.get("ts"):
      return
    try:
      await self.slack("chat.update", {
        "channel": card["channel"], "ts": card["ts"], "text": core.card_fallback(kind, item),
        "blocks": core.closed_card_blocks(kind, item)}, as_json=True)
    except SlackError as exc:
      self.state.log(where=item.get("where"), outcome="card update failed", detail=str(exc)[:200])

  async def tell(self, click: core.Click, text: str) -> None:
    """A note only the person who pressed the button sees."""
    params = {"channel": click.channel, "user": click.user, "text": text}
    if click.thread_ts:
      params["thread_ts"] = click.thread_ts
    try:
      await self.slack("chat.postEphemeral", params, as_json=True)
    except SlackError:
      pass

  async def on_click(self, payload: dict) -> None:
    """An Approve or Decline press. Only people with Full access count."""
    click = core.parse_click(payload)
    if click is None:
      return
    access = await self.access()
    if access is None:
      await self.tell(click, CHECK_FAILED)
      return
    try:
      user = await self.user(click.user)
    except Exception as exc:  # noqa: BLE001 - the presser hears why nothing happened
      self.state.log(user=click.user, outcome="button check failed", detail=str(exc)[:200])
      await self.tell(click, CHECK_FAILED)
      return
    by = core.display_name(user)
    if not core.can_decide(user, access, self.team_id):
      self.state.log(user=click.user, name=by, outcome="button refused", detail="no full access")
      self.state.save()
      await self.tell(click, core.NOT_FULL)
      return
    lock = self.locks.setdefault(f"card:{click.id}", asyncio.Lock())
    async with lock:
      if click.kind == core.SUGGESTION:
        await self.decide_suggestion(click, by, click.user)
      else:
        await self.decide_approval(click, by)

  def _card_matches(self, item: dict | None, click: core.Click) -> bool:
    card = (item or {}).get("card") or {}
    return bool(item) and card.get("ts") == click.message_ts and card.get("channel") == click.channel

  async def decide_suggestion(self, click: core.Click, by: str, uid: str) -> None:
    item = self.state.data["suggestions"].get(click.id)
    if not self._card_matches(item, click):
      await self.tell(click, "The bridge no longer has this suggestion, so nothing was done.")
      return
    if core.suggestion_expired(item, time.time()):
      item["status"] = "expired"
      self.state.save()
      await self.close_card(core.SUGGESTION, item)
    if item.get("status") != "pending":
      await self.tell(click, f"This suggestion was already {item.get('status')}.")
      return
    # The first hand-off is kept with the suggestion: its choice, its message
    # id and when it was sent. If its answer was lost, it may still have
    # reached the chat, so a press again can only repeat that choice; it
    # resends the same id, which Möbius takes as the message it already has,
    # and follows the chat's answer from the first send, so neither the action
    # nor its answer is lost or doubled.
    first = item.setdefault("handoff", {"verdict": click.verdict, "cid": uuid.uuid4().hex,
                                        "since": int(time.time() * 1000) - 1000})
    if first["verdict"] != click.verdict:
      tried = "Approve" if first["verdict"] == "approve" else "Decline"
      await self.tell(click, f"{tried} was pressed first and may already have reached Möbius, "
                             f"so it can't be changed. Press {tried} again to finish passing it on.")
      return
    item.update(status="approved" if click.verdict == "approve" else "declined",
                decided_at=int(time.time()), decided_by=by)
    self.state.save()  # decided once, even if what follows fails
    try:
      if not item.get("fresh"):
        await self.continue_thread(item["scope"], core.suggestion_verdict(item, click.verdict, by, uid),
                                   first["cid"], first["since"])
      elif click.verdict == "approve":
        await self.run_ticket(item, by, uid, first["cid"], first["since"])
    except Exception as exc:  # noqa: BLE001 - undo, so the owner can press again
      item.update(status="pending", decided_at=None, decided_by=None)
      self.state.save()
      self.state.log(where=item.get("where"), outcome="suggestion failed", detail=str(exc)[:200])
      await self.tell(click, "Möbius couldn't pass that on right now. Please press again shortly.")
      return
    self.state.log(user=click.user, name=by, where=item.get("where"), chat_id=item.get("chat_id"),
                   outcome=f"{item['status']} by {by}", detail=item["action"][:200])
    self.state.save()
    await self.close_card(core.SUGGESTION, item)

  async def decide_approval(self, click: core.Click, by: str) -> None:
    item = self.state.data["approvals"].get(click.id)
    if not self._card_matches(item, click):
      await self.tell(click, "The bridge no longer has this request, so nothing was done.")
      return
    if item.get("status") != "pending":
      await self.tell(click, f"This request was already {item.get('status')}.")
      return
    if core.approval_expired(item, time.time()):
      await self.tell(click, "This request expired without an answer, so it can't be decided now.")
      await self.settle_approvals()  # marks it expired and closes the card
      return
    item.update(slack_decision=click.verdict, decided_by=by)
    self.state.save()
    await self.settle_approvals()

  async def continue_thread(self, scope: str, content: str, cid: str, since: int) -> None:
    """Send the bridge's own message into a thread's chat and follow its
    answer. ``cid`` and ``since`` (when it was first sent) stay the same for
    every attempt at the same message."""
    thread = self.state.threads.get(scope)
    if not thread:
      raise RuntimeError("that thread's chat is gone")
    lock = self.locks.setdefault(scope, asyncio.Lock())
    async with lock:
      await asyncio.to_thread(self.api.json, "POST", f"/api/chats/{thread['chat_id']}/messages",
                              {"content": content, "cid": cid})
      if not thread.get("watching"):
        thread["since"] = since
        thread["watch_started"] = time.time()
      thread["watching"] = True
      self.state.save()
    self.watch(scope)

  # Channel context and notes ----------------------------------------------------

  async def names_for(self, messages: list) -> dict[str, str]:
    """Display names for everyone who wrote or is mentioned in these messages."""
    ids: list[str] = []
    for m in messages:
      for uid in [m.get("user") or ""] + core._MENTION.findall(m.get("text") or ""):
        if uid and uid != self.bot_user and uid not in ids:
          ids.append(uid)
    names = {}
    for uid in ids[:30]:
      try:
        names[uid] = core.display_name(await self.user(uid))
      except SlackError:
        pass
    return names

  async def zones_for(self, messages: list) -> dict[str, str]:
    """Each writer's time zone from their Slack profile, so a look can assume
    where they are when a question leaves it out."""
    zones = {}
    for uid in dict.fromkeys(m.get("user") or "" for m in messages):
      try:
        tz = (await self.user(uid)).get("tz") if uid else ""
      except SlackError:
        tz = ""
      if tz:
        zones[uid] = tz
    return zones

  async def background(self, msg: core.Incoming, where: str,
                       decisions: dict | None = None) -> str:
    """What a new chat's first message ends with: the thread so far and the
    channel's recent messages. Any part Slack refuses is left out. (The notes
    go in its standing instructions.)

    Only messages from people who may use the bot (and the bot's own) are
    included, the same rule reading along follows."""
    thread: list = []
    recent: list = []
    if msg.thread_ts != msg.ts:
      try:
        got = await self.slack("conversations.replies", {
          "channel": msg.channel, "ts": msg.thread_ts, "limit": core.CONTEXT_THREAD + 1})
        thread = [m for m in got.get("messages") or [] if float(m.get("ts") or 0) < float(msg.ts)]
      except (SlackError, ValueError):
        pass
    if not msg.is_dm:
      try:
        got = await self.slack("conversations.history", {
          "channel": msg.channel, "latest": msg.thread_ts, "inclusive": "false",
          "oldest": str(int(time.time() - core.CONTEXT_OLDEST_SECONDS)),
          "limit": core.CONTEXT_RECENT})
        recent = list(reversed(got.get("messages") or []))
      except SlackError:
        pass
    thread = await self.readable(thread, decisions)
    recent = await self.readable(recent, decisions)
    names = await self.names_for(thread + recent)
    return core.channel_context(where, recent, thread,
                                names, self.bot_user)

  def notes(self, conversation: str) -> list:
    return self.state.data["notes"].get(conversation) or []

  def new_note_id(self) -> str:
    return "n" + uuid.uuid4().hex[:10]

  async def apply_note_blocks(self, conversation: str, text: str, where: str, by: str,
                              level: str) -> str:
    """Save or drop the notes an answer asked for, before it reaches Slack.
    Each note keeps the level of the chat that wrote it."""
    if "mobius-channel-note" not in (text or ""):
      return text
    cleaned, notes, changes = core.apply_note_blocks(
      text, self.notes(conversation), self.new_note_id, by, int(time.time()), level)
    if changes:
      self.state.data["notes"][conversation] = notes
      if where:
        self.state.data["note_where"][conversation] = where
      for change in changes:
        self.state.log(where=where or conversation, outcome=f"note {change.kind}",
                       detail=change.note["text"][:200])
      self.state.save()
      await self.publish_channels()
    return cleaned

  # Watched channels ---------------------------------------------------------------

  def watched(self) -> set[str]:
    return set(self.channel_choices.get("watched") or [])

  def watch_state(self, channel: str) -> dict:
    w = self.state.data["watch"].setdefault(channel, {})
    today = time.strftime("%Y-%m-%d", time.gmtime())
    if w.get("day") != today:
      w.update(day=today, looks=0, offers=0, tickets=0)
    w.setdefault("buffer", [])
    return w

  async def readable(self, messages: list, decisions: dict | None) -> list:
    """The messages whose authors may use the bot. Nobody else's words are read."""
    if decisions is None:
      return []
    kept = []
    for m in messages:
      uid = m.get("user") or ""
      if uid and uid == self.bot_user:
        kept.append(m)  # the bot's own earlier answers
        continue
      if not uid or m.get("bot_id"):
        continue  # other bots and integrations
      try:
        user = await self.user(uid)
      except SlackError:
        continue
      if core.decide_access(user, decisions, False, team=self.team_id).allowed:
        kept.append(m)
    return kept

  async def collect(self, msg: core.Incoming) -> None:
    """Keep a thread reply in a watched channel for the next look."""
    got = await self.readable([{"ts": msg.ts, "thread_ts": msg.thread_ts, "user": msg.user,
                                "text": msg.text[:core.CONTEXT_MESSAGE_CHARS * 2]}], await self.access())
    if got:
      w = self.watch_state(msg.channel)
      w["buffer"] = core.merge_waiting(w["buffer"], got)
      self.state.save()

  async def read_new(self, channel: str, now: float) -> bool:
    """Read a watched channel's top-level messages since its bookmark, from
    Slack's own history, so nothing is lost to a restart or a missed event.
    Returns whether anything changed."""
    w = self.watch_state(channel)
    if not w.get("read_from"):
      w["read_from"] = core.watch_start(self.channel_choices.get("updated_at"), now)
    oldest = max(core.ts_value(w["read_from"]), core.ts_value(f"{now - core.WATCH_CATCHUP_SECONDS:.6f}"))
    try:
      got = await self.slack("conversations.history", {
        "channel": channel, "oldest": str(oldest), "inclusive": "false",
        "limit": core.WATCH_BUFFER_KEEP})
    except SlackError as exc:
      problem = f"reading the channel: {str(exc)[:150]}"
      if w.get("read_problem") != problem:  # say it once, not every minute
        w["read_problem"] = problem
        self.state.log(where=await self.where(core.Incoming(
          team="", channel=channel, channel_type="channel", user="", text="", ts="",
          thread_ts="", mentioned=False)), outcome="error", detail=problem)
        return True
      return False
    fresh, newest = core.history_since(got.get("messages") or [], str(oldest), self.bot_user)
    changed = newest != w["read_from"] or bool(w.pop("read_problem", None))
    w["read_from"] = newest
    if fresh:
      kept = await self.readable(fresh, await self.access())
      if kept:
        w["buffer"] = core.merge_waiting(w["buffer"], kept)
        changed = True
    return changed

  async def still_watched(self, channel: str) -> bool:
    """Read the owner's choices again just before an offer goes out: a look can
    take a while, and switching a channel off must stop it."""
    choices = await self.owner_channel_choices()
    if choices is None:
      return False
    self.channel_choices = choices
    return channel in self.watched()

  async def owner_channel_choices(self) -> dict | None:
    def read() -> dict | None:
      status, _, payload = self.api.request(
        "GET", f"/api/storage/apps/{self.api.app_id}/{CHANNEL_OWNER_FILE}")
      if status == 404:
        return {}
      if status != 200:
        return None
      try:
        data = json.loads(payload)
      except ValueError:
        return None
      return data if isinstance(data, dict) else None
    return await asyncio.to_thread(read)

  async def refresh_channel_list(self) -> None:
    """The channels the bot is in, for the window's list."""
    found, cursor = [], ""
    for _ in range(5):
      params = {"types": "public_channel,private_channel", "exclude_archived": "true", "limit": 200}
      if cursor:
        params["cursor"] = cursor
      got = await self.slack("users.conversations", params)
      for c in got.get("channels") or []:
        found.append({"id": c.get("id"), "name": c.get("name") or c.get("id"),
                      "private": bool(c.get("is_private"))})
      cursor = (got.get("response_metadata") or {}).get("next_cursor") or ""
      if not cursor:
        break
    self.state.data["channel_list"] = sorted(found, key=lambda c: c["name"])
    self._listed_at = time.time()

  async def publish_channels(self) -> None:
    watch = {}
    for cid, w in self.state.data["watch"].items():
      watch[cid] = {"waiting": len(w.get("buffer") or []), "looks": w.get("looks", 0),
                    "offers": w.get("offers", 0), "day": w.get("day"),
                    "last_look": w.get("last_look", 0), "last": w.get("last") or {},
                    "looking": bool(w.get("pending"))}
    notes = {cid: {"where": self.state.data["note_where"].get(cid, ""), "notes": items}
             for cid, items in self.state.data["notes"].items() if items}
    await asyncio.to_thread(
      self.api.request, "PUT", f"/api/storage/apps/{self.api.app_id}/{CHANNELS_FILE}",
      {"channels": self.state.data.get("channel_list") or [], "notes": notes, "watch": watch,
       "limits": {"offers_per_day": core.MAX_OFFERS_PER_DAY, "looks_per_day": core.MAX_LOOKS_PER_DAY,
                  "gap_minutes": core.WATCH_GAP_SECONDS // 60},
       "updated_at": int(time.time())})

  async def tick_watch(self, now: float | None = None) -> None:
    """Apply the owner's channel choices, then start every look now due."""
    choices = await self.owner_channel_choices()
    if choices is None:
      return  # can't tell which channels the owner watches: read nothing this round
    self.channel_choices = choices
    changed = False
    deleted = set(choices.get("deleted_notes") or [])
    for cid, items in self.state.data["notes"].items():
      kept = [n for n in items if n["id"] not in deleted]
      if len(kept) != len(items):
        self.state.data["notes"][cid] = kept
        changed = True
    watched = self.watched()
    for cid, w in self.state.data["watch"].items():
      if cid not in watched and (w.get("buffer") or w.get("read_from") or w.get("pending")):
        task = self.look_tasks.pop(cid, None)
        if task and not task.done():
          task.cancel()  # a look under way never posts its offer
        w["buffer"] = []  # switched off: forget what was waiting, and start
        w.pop("read_from", None)  # from the moment it's next switched on
        w.pop("pending", None)
        changed = True
    if time.time() - self._listed_at > CHANNEL_LIST_SECONDS:
      try:
        await self.refresh_channel_list()
        changed = True
      except SlackError as exc:
        self.state.log(outcome="error", detail=f"listing channels: {str(exc)[:150]}")
        self._listed_at = time.time()
    now = time.time() if now is None else now
    for cid in watched:
      task = self.look_tasks.get(cid)
      if task and not task.done():
        continue
      w = self.watch_state(cid)
      if not w.get("pending"):
        changed = await self.read_new(cid, now) or changed
      if w.get("pending") or core.look_due(w["buffer"], float(w.get("last_look") or 0), w["looks"], now):
        self.look_tasks[cid] = asyncio.create_task(self.run_look(cid))
        changed = True
    if changed:
      self.state.save()
      await self.publish_channels()

  async def run_look(self, channel: str) -> None:
    """Read a watched channel's new messages and offer help if it is clearly useful."""
    w = self.watch_state(channel)
    record: dict = {}
    where = await self.where(core.Incoming(team="", channel=channel, channel_type="channel",
                                           user="", text="", ts="", thread_ts="", mentioned=False))
    try:
      if not w.get("pending"):
        batch = w["buffer"]
        w["buffer"] = []
        w["last_look"] = time.time()
        w["looks"] = w.get("looks", 0) + 1
        since = int(time.time() * 1000) - 1000
        names = await self.names_for(batch)
        started = await self.start_chat({
          "scope": f"watch:{channel}:{since}", "scope_label": f"{where} · watching",
          "title": f"Watching {where}"[:80], "system_prompt": core.watch_system_prompt(
            where, core.notes_for(self.notes(channel), core.WATCHING)),
          "owner_visible": False, "cid": str(uuid.uuid4()),
          "content": core.watch_request(batch,
                                        names, self.bot_user,
                                        core.MAX_OFFERS_PER_DAY - w.get("offers", 0),
                                        await self.zones_for(batch)),
        }, core.LIMITED, access=core.WATCH_ACCESS)
        if not started.get("chat_id"):
          raise ScheduleProblem("Möbius couldn't start the look.")
        w["pending"] = {"chat_id": started["chat_id"], "since": since, "started": time.time(),
                        "messages": [{"ts": m["ts"], "thread_ts": m.get("thread_ts") or m["ts"],
                                      "user": m.get("user") or "", "text": (m.get("text") or "")[:300]}
                                     for m in batch]}
        self.state.save()
      pending = w["pending"]
      record["chat_id"] = pending["chat_id"]
      text = await self.scheduled_text(pending)
      await self.apply_note_blocks(channel, text, where, "watching", core.WATCHING)
      threads = {m["ts"]: m["thread_ts"] for m in pending.get("messages") or []}
      offer = core.parse_offer(text, set(threads))
      if offer is None:
        record["outcome"] = "nothing to add"
      elif w.get("offers", 0) >= core.MAX_OFFERS_PER_DAY:
        record["outcome"] = "offer held back (daily limit)"
      elif not await self.still_watched(channel):
        record.update(outcome="offer dropped", detail="reading along was switched off")
      else:
        thread_ts = threads[offer[0]]
        await self.post(channel, thread_ts, offer[1] + core.OFFER_FOOTER)
        self.state.data["offered"][f"slack:{self.team_id}:{channel}:{thread_ts}"] = int(time.time())
        w["offers"] = w.get("offers", 0) + 1
        record["outcome"] = "offered help"
        record["detail"] = core.fallback_text(offer[1])
      tickets = core.parse_tickets(text, set(threads),
                                   min(core.MAX_TICKETS_PER_LOOK, core.MAX_TICKETS_PER_DAY - w.get("tickets", 0)))
      if tickets and await self.still_watched(channel):
        posted = await self.suggest_tickets(channel, where, tickets, pending.get("messages") or [])
        w["tickets"] = w.get("tickets", 0) + posted
        if posted:
          record["tickets"] = posted
          if record["outcome"] == "nothing to add":
            record.update(outcome="suggested tickets", detail=f"{posted} ticket{'s' if posted > 1 else ''}")
    except asyncio.CancelledError:
      raise  # handing over: the next run finishes this look
    except LimitUnavailable:
      record.update(outcome="failed", detail="this Möbius can't confine a watching look yet")
    except ScheduleProblem as exc:
      record.update(outcome="failed", detail=str(exc).replace("write the post", "finish the look")
                    .replace("writing the post", "finishing the look"))
    except SlackError as exc:
      record.update(outcome="failed", detail=f"Slack refused the offer ({str(exc)[:150]}).")
    except Exception as exc:  # noqa: BLE001 - recorded for the owner, never fatal
      record.update(outcome="failed", detail=f"{type(exc).__name__}: {str(exc)[:150]}")
    record["at"] = int(time.time())
    w.pop("pending", None)
    w["last"] = record
    offered = self.state.data["offered"]
    if len(offered) > 300:  # keep the newest offered threads
      for scope in sorted(offered, key=offered.get)[:len(offered) - 300]:
        offered.pop(scope)
    self.state.log(where=where, chat_id=record.get("chat_id"), outcome=f"watching: {record['outcome']}",
                   detail=record.get("detail", ""))
    self.state.save()
    await self.publish_channels()

  async def suggest_tickets(self, channel: str, where: str, tickets: list, messages: list) -> int:
    """Post each ticket a look suggested in its message's thread with the
    Approve and Decline buttons. Nothing is created until someone with Full
    access approves; then a fresh full-access chat creates the card."""
    by_ts = {m["ts"]: m for m in messages}
    suggestions = self.state.data["suggestions"]
    posted = 0
    for t in tickets:
      m = by_ts.get(t["reply_to"]) or {}
      author = ""
      if m.get("user"):
        try:
          author = core.display_name(await self.user(m["user"]))
        except SlackError:
          author = ""
      item = {"id": "s" + uuid.uuid4().hex[:12],
              "action": core.ticket_action(t, where, author, m.get("text") or ""),
              "why": "Looks like an action item.", "status": "pending",
              "asked_at": int(time.time()), "fresh": True, "where": where,
              "channel": channel, "thread_ts": m.get("thread_ts") or t["reply_to"]}
      item["scope"] = f"ticket:{item['id']}"
      thread = {"channel": channel, "thread_ts": item["thread_ts"], "where": where}
      await self.post_cards(thread, [(core.SUGGESTION, item)])
      if not item.get("card"):
        continue
      suggestions[item["id"]] = item
      posted += 1
      self.state.log(where=where, outcome="suggested", detail=item["action"][:200])
    if posted:
      self.prune_suggestions()
      self.state.save()
    return posted


# Status shown in the app's window --------------------------------------------

def running_version() -> str:
  """The version of the code this job is actually running (its own manifest)."""
  try:
    return json.loads((Path(__file__).resolve().parent / "mobius.json").read_text()).get("version", "")
  except (OSError, ValueError):
    return ""


VERSION = running_version()


def write_status(api: Mobius, bridge: Bridge | None, **status) -> None:
  status["updated_at"] = int(time.time())
  status["version"] = VERSION
  if bridge is not None:
    status.setdefault("bot", {"name": bridge.bot_name, "team": bridge.team_name})
    status["threads"] = len(bridge.state.threads)
    if bridge.state.data.get("confine_unavailable_at"):
      status["confinement"] = "unavailable"
    status["activity"] = bridge.state.data["activity"][:ACTIVITY_KEEP]
  try:
    api.request("PUT", f"/api/storage/apps/{api.app_id}/status.json", status)
  except Exception:  # noqa: BLE001 - the window is informational
    pass


async def socket_loop(bridge: Bridge, deadline: float, connect=None) -> None:
  """Hold the Socket Mode connection, reconnecting until the run's deadline."""
  if connect is None:
    from websockets.asyncio.client import connect  # noqa: PLW0621
  backoff = 1
  while time.time() < deadline:
    try:
      opened = await bridge.slack("apps.connections.open", key=APP_KEY)
      async with connect(opened["url"], ping_interval=30, open_timeout=20,
                         max_size=4 * 1024 * 1024) as ws:
        backoff = 1
        while time.time() < deadline:
          try:
            raw = await asyncio.wait_for(ws.recv(), timeout=max(1, deadline - time.time()))
          except asyncio.TimeoutError:
            return
          envelope = json.loads(raw)
          if envelope.get("envelope_id"):
            await ws.send(json.dumps({"envelope_id": envelope["envelope_id"]}))
          kind = envelope.get("type")
          if kind == "hello":
            bridge.status = {"state": "connected", "since": int(time.time())}
            await asyncio.to_thread(write_status, bridge.api, bridge, **bridge.status)
          elif kind == "disconnect":
            break
          elif kind in ("events_api", "interactive"):
            handler = bridge.on_event if kind == "events_api" else bridge.on_click
            task = asyncio.create_task(guard(bridge, envelope.get("payload") or {}, handler))
            bridge.inflight.add(task)
            task.add_done_callback(bridge.inflight.discard)
    except VaultDenied:
      raise
    except Exception as exc:  # noqa: BLE001 - reconnect after any socket failure
      bridge.status = {"state": "reconnecting", "detail": str(exc)[:200]}
      write_status(bridge.api, bridge, **bridge.status)
      await asyncio.sleep(min(backoff, 60))
      backoff *= 2


async def heartbeat(bridge: Bridge) -> None:
  """Refresh the window's status each minute so a stopped bridge shows as stopped."""
  while True:
    await asyncio.sleep(HEARTBEAT_SECONDS)
    if bridge.status.get("state") == "connected":
      try:
        await bridge.deliver_review_completions()
      except Exception as exc:  # a completion check must not take replies offline
        bridge.state.log(outcome="review delivery check failed", detail=str(exc)[:200])
        bridge.state.save()
    await asyncio.to_thread(write_status, bridge.api, bridge, **bridge.status)


async def watch_decisions(bridge: Bridge) -> None:
  """Pass the owner's Allow/Block on to the people waiting for it."""
  while True:
    await asyncio.sleep(DECISION_POLL_SECONDS)
    try:
      await bridge.settle_requests()
    except Exception as exc:  # noqa: BLE001 - try again on the next round
      bridge.state.log(outcome="error", detail=f"settling requests: {str(exc)[:200]}")
    try:
      await bridge.settle_approvals()
    except Exception as exc:  # noqa: BLE001 - try again on the next round
      bridge.state.log(outcome="error", detail=f"settling approvals: {str(exc)[:200]}")


async def run_schedules(bridge: Bridge) -> None:
  """Post each schedule's message when it is due."""
  try:
    await bridge.publish_schedules()
  except Exception:  # noqa: BLE001 - the window's copy refreshes on the next change
    pass
  while True:
    try:
      await bridge.tick_schedules()
    except Exception as exc:  # noqa: BLE001 - try again on the next round
      bridge.state.log(outcome="error", detail=f"schedules: {str(exc)[:200]}")
    await asyncio.sleep(SCHEDULE_TICK_SECONDS)


async def watch_channels(bridge: Bridge) -> None:
  """Keep the channel list, notes and watched channels' looks going."""
  while True:
    try:
      await bridge.tick_watch()
    except Exception as exc:  # noqa: BLE001 - try again on the next round
      bridge.state.log(outcome="error", detail=f"watching: {str(exc)[:200]}")
    await asyncio.sleep(WATCH_TICK_SECONDS)


async def guard(bridge: Bridge, payload: dict, handler=None) -> None:
  try:
    await (handler or bridge.on_event)(payload)
  except Exception as exc:  # noqa: BLE001 - one bad event never ends the bridge
    bridge.state.log(outcome="error", detail=f"{type(exc).__name__}: {str(exc)[:200]}")
    bridge.state.save()


async def run(api: Mobius, state: State, origin: str) -> int:
  bridge = Bridge(api, state, origin=origin)
  retry_at = state.data.get("key_retry_at", 0)
  if time.time() < retry_at:
    # Waiting before asking the vault again; keep the window's status fresh.
    write_status(api, None, **(state.data.get("last_status") or {"state": "needs_keys"}))
    return 0
  try:
    await bridge.whoami()
    await bridge.slack("apps.connections.open", key=APP_KEY)  # proves the app key
  except (VaultDenied, SlackError) as exc:
    status = {
      "state": "needs_keys" if isinstance(exc, VaultDenied) else "error",
      "detail": str(exc)[:200],
    }
    state.data["key_retry_at"] = time.time() + KEY_RETRY_SECONDS
    state.data["last_status"] = status
    state.save()
    write_status(api, None, **status)
    return 0
  state.data.pop("key_retry_at", None)
  state.data.pop("last_status", None)
  state.save()
  bridge.status = {"state": "connecting"}
  write_status(api, bridge, **bridge.status)
  bridge.resume()
  beat = asyncio.create_task(heartbeat(bridge))
  decisions = asyncio.create_task(watch_decisions(bridge))
  scheduled = asyncio.create_task(run_schedules(bridge))
  watching = asyncio.create_task(watch_channels(bridge))
  try:
    await socket_loop(bridge, time.time() + RUN_SECONDS)
  except VaultDenied as exc:
    write_status(api, bridge, state="needs_keys", detail=str(exc)[:200])
  finally:
    beat.cancel()
    decisions.cancel()
    scheduled.cancel()
    watching.cancel()
  if bridge.inflight:  # let requests already taken reach Möbius before handing over
    await asyncio.wait(bridge.inflight, timeout=60)
  write_status(api, bridge, state="restarting",
               detail="Reconnecting with a fresh run; replies in progress continue.")
  for task in [*bridge.watchers.values(), *bridge.schedule_tasks.values(), *bridge.look_tasks.values()]:
    task.cancel()
  state.save()
  return 0


def main() -> int:
  app_id = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("APP_ID", "")
  api = Mobius(os.environ.get("API_BASE_URL", "http://localhost:8000"),
               os.environ["APP_TOKEN"], app_id)
  state_dir = Path(os.environ.get("APP_JOB_STATE_DIR") or ".")
  state = State(state_dir / "bridge-state.json")
  try:
    origin = api.json("GET", f"/api/apps/{app_id}/job-context").get("public_origin", "")
  except Exception:  # noqa: BLE001 - links back are optional
    origin = ""
  return asyncio.run(run(api, state, origin))


if __name__ == "__main__":
  sys.exit(main())
