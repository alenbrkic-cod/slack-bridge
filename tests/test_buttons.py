"""Approve and Decline buttons: a full-access chat's suggested action, or an
ask-first request, is posted with buttons that only people with Full access
can press.

Run: python3 -m pytest -q tests  (from the app folder)
"""
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bridge  # noqa: E402
import bridge_core as core  # noqa: E402
from test_bridge import BOT, ev, fast, make, settle  # noqa: E402,F401
from test_ask import ANA, ask_block, bridge_with  # noqa: E402

ANA_FULL = {"id": "UANA", "name": "Ana Kovač"}       # FakeApi's member; no level means Full
BEN = {"id": "UBEN", "name": "Ben", "level": "limited"}
ADA = {"id": "UADA", "name": "Ada", "level": "full"}
USERS = {"UBEN": {"id": "UBEN", "name": "ben", "team_id": "T1", "profile": {"display_name": "Ben"}},
         "UADA": {"id": "UADA", "name": "ada", "team_id": "T1", "profile": {"display_name": "Ada"}},
         "UGHO": {"id": "UGHO", "name": "ghost", "team_id": "T1", "profile": {"display_name": "Ghost"}}}


def suggest_block(action="Create a Kanban ticket “Start onboarding” in the Team board.", why="So it isn't forgotten."):
  return f"```mobius-suggest\n{json.dumps({'action': action, 'why': why})}\n```"


def with_ts(api):
  """Slack answers a post with its message ts, as the real API does."""
  real = api.slack
  n = iter(range(100, 1000))

  def slack(method, params=None, **kw):
    out = real(method, params, **kw)
    if method == "chat.postMessage":
      return {**out, "ts": f"{next(n)}.0", "channel": params["channel"]}
    return out
  api.slack = slack


def click(card, user="UADA", verdict="approve"):
  [actions] = [b for b in card["blocks"] if b["type"] == "actions"]
  value = actions["elements"][0 if verdict == "approve" else 1]["value"]
  return {"type": "block_actions", "user": {"id": user},
          "channel": {"id": card["channel"]},
          "container": {"type": "message", "message_ts": card["_ts"], "channel_id": card["channel"]},
          "message": {"ts": card["_ts"], "thread_ts": card.get("thread_ts", "")},
          "actions": [{"action_id": core.APPROVE_ACTION if verdict == "approve" else core.DECLINE_ACTION,
                       "value": value}]}


def cards(api):
  out, n = [], 100
  for method, params in api.calls:
    if method == "chat.postMessage":
      if any(b.get("type") == "actions" for b in params.get("blocks") or []):
        out.append({**params, "_ts": f"{n}.0"})
      n += 1
  return out


def calls(api, method):
  return [p for m, p in api.calls if m == method]


def suggested(tmp_path):
  api, b = make(tmp_path)
  b.bot_user, b.team_id = BOT, "T1"
  with_ts(api)
  api.users.update(USERS)
  api.access = {"allowed": [ANA_FULL, BEN, ADA], "blocked": []}

  async def flow():
    await b.on_event(ev(type="app_mention", user="UANA", text=f"<@{BOT}> what's next for onboarding?",
                        ts="5.0", channel="CDEV"))
    api.answer("chat-1", "Next is a kickoff ticket.\n\n" + suggest_block())
    await settle(b)
  asyncio.run(flow())
  return api, b


# The rules -------------------------------------------------------------------------

def test_only_full_chats_are_told_how_to_suggest():
  assert "mobius-suggest" in core.conversation_prompt("7", core.FULL)
  assert "mobius-suggest" not in core.conversation_prompt("7", core.LIMITED)
  assert "mobius-suggest" not in core.conversation_prompt("7", core.ASK)


def test_chats_that_carry_out_an_approval_are_not_told_to_suggest():
  # run_approved and run_ticket build on system_prompt(FULL): they do the one
  # approved thing, never suggest more or ask for another ticket.
  assert "mobius-suggest" not in core.system_prompt("7", core.FULL)


def test_a_suggestion_block_leaves_the_reply_and_becomes_a_pending_suggestion():
  ids = iter(["s1", "s2", "s3", "s4"])
  text, made = core.apply_suggest_blocks("Shall I?\n\n" + suggest_block() * 4, core.FULL, lambda: next(ids), 9)
  assert [m["id"] for m in made] == ["s1", "s2", "s3"] and "mobius-suggest" not in text
  assert made[0]["status"] == "pending" and made[0]["action"].startswith("Create a Kanban ticket")
  assert "Only 3 suggestions" in text
  text, made = core.apply_suggest_blocks(suggest_block(), core.LIMITED, lambda: "x", 9)
  assert made == [] and "Only chats with full access" in text
  _, made = core.apply_suggest_blocks(suggest_block(action=" "), core.FULL, lambda: "x", 9)
  assert made == []


def test_only_people_with_full_access_may_decide():
  access = {"allowed": [ADA, BEN], "blocked": [{"id": "UGHO"}], "workspace": "limited"}
  assert core.can_decide(USERS["UADA"], access, "T1")
  assert not core.can_decide(USERS["UBEN"], access, "T1")                 # limited
  assert not core.can_decide(USERS["UGHO"], access, "T1")                 # blocked
  assert not core.can_decide({**USERS["UADA"], "is_restricted": True}, access, "T1")  # a guest
  assert not core.can_decide(USERS["UGHO"], {"allowed": [], "workspace": "limited"}, "T1")  # member at Limited


def test_only_the_bridge_own_buttons_are_read_as_clicks():
  item = {"id": "s1", "action": "x"}
  card = {"channel": "C1", "_ts": "9.0", "blocks": core.card_blocks(core.SUGGESTION, item)}
  got = core.parse_click(click(card, user="U1", verdict="decline"))
  assert got == core.Click(user="U1", verdict="decline", kind="s", id="s1", channel="C1",
                           message_ts="9.0", thread_ts="")
  forged = click(card)
  forged["actions"][0]["value"] = "s:../x"
  assert core.parse_click(forged) is None
  assert core.parse_click({**click(card), "type": "view_submission"}) is None
  other = click(card)
  other["actions"][0]["action_id"] = "something_else"
  assert core.parse_click(other) is None


# The flow --------------------------------------------------------------------------

def test_a_suggestion_is_posted_after_the_reply_with_approve_and_decline_buttons(tmp_path):
  api, b = suggested(tmp_path)
  posts = [p for p in calls(api, "chat.postMessage") if p.get("thread_ts") == "5.0"]
  assert "Next is a kickoff ticket." in json.dumps(posts[-2]) and "mobius-suggest" not in json.dumps(posts)
  [card] = cards(api)
  assert "Create a Kanban ticket" in json.dumps(card["blocks"], ensure_ascii=False)
  [item] = b.state.data["suggestions"].values()
  assert item["status"] == "pending" and item["card"]["ts"] == card["_ts"]


def test_someone_without_full_access_pressing_the_button_changes_nothing(tmp_path):
  api, b = suggested(tmp_path)
  [card] = cards(api)
  asyncio.run(b.on_click(click(card, user="UBEN")))
  [note] = calls(api, "chat.postEphemeral")
  assert note["user"] == "UBEN" and note["text"] == core.NOT_FULL
  assert not [1 for m, p, _ in api.mobius if p == "/api/chats/chat-1/messages"]
  assert list(b.state.data["suggestions"].values())[0]["status"] == "pending"


def test_the_person_who_asked_can_approve_when_they_have_full_access(tmp_path):
  api, b = suggested(tmp_path)
  [card] = cards(api)
  asyncio.run(b.on_click(click(card, user="UANA")))
  assert list(b.state.data["suggestions"].values())[0]["status"] == "approved"


def test_approving_sends_the_action_to_the_chat_once_and_follows_the_answer(tmp_path):
  api, b = suggested(tmp_path)
  [card] = cards(api)

  async def flow():
    await b.on_click(click(card))
    await b.on_click(click(card))   # a second press decides nothing more
    api.answer("chat-1", "Created the ticket: TEAM-42.", mid="a2")
    await settle(b)
  asyncio.run(flow())
  [sent] = [body for m, p, body in api.mobius if p == "/api/chats/chat-1/messages" and "Slack Bridge" in body["content"]]
  assert "pressed Approve" in sent["content"] and "Create a Kanban ticket" in sent["content"]
  assert "UADA" in sent["content"] and "full access" in sent["content"]
  [update] = calls(api, "chat.update")
  assert update["ts"] == card["_ts"] and "Approved by Ada" in json.dumps(update["blocks"])
  assert not any(b_["type"] == "actions" for b_ in update["blocks"])
  assert "already approved" in calls(api, "chat.postEphemeral")[0]["text"]
  assert "Created the ticket: TEAM-42." in json.dumps(calls(api, "chat.postMessage")[-1])


def test_declining_tells_the_chat_not_to_do_it(tmp_path):
  api, b = suggested(tmp_path)
  [card] = cards(api)
  asyncio.run(b.on_click(click(card, verdict="decline")))
  [sent] = [body for m, p, body in api.mobius if p == "/api/chats/chat-1/messages" and "Slack Bridge" in body["content"]]
  assert "pressed Decline" in sent["content"] and "Don't do it" in sent["content"]
  assert list(b.state.data["suggestions"].values())[0]["status"] == "declined"


def test_a_press_on_some_other_message_is_refused(tmp_path):
  api, b = suggested(tmp_path)
  [card] = cards(api)
  asyncio.run(b.on_click(click({**card, "_ts": "999.0"})))
  assert "no longer has" in calls(api, "chat.postEphemeral")[0]["text"]
  assert list(b.state.data["suggestions"].values())[0]["status"] == "pending"


def test_pressing_again_after_a_lost_answer_resends_the_same_message_id(tmp_path):
  api, b = suggested(tmp_path)
  [card] = cards(api)
  real, lost = api.json, []

  def accept_then_lose_the_answer(method, path, body=None):
    out = real(method, path, body)     # Möbius took the message ...
    if path.endswith("/messages") and not lost:
      lost.append(1)
      raise TimeoutError("timed out")  # ... but its answer never came back
    return out
  api.json = accept_then_lose_the_answer
  asyncio.run(b.on_click(click(card)))
  assert "press again" in calls(api, "chat.postEphemeral")[0]["text"]
  asyncio.run(b.on_click(click(card, user="UANA")))
  sent = [body for m, p, body in api.mobius if p == "/api/chats/chat-1/messages" and "Slack Bridge" in body["content"]]
  assert len(sent) == 2 and sent[0]["cid"] == sent[1]["cid"]   # Möbius keeps one
  assert list(b.state.data["suggestions"].values())[0]["status"] == "approved"


def lose_first_answer(api):
  """Möbius takes the first message but its answer never comes back."""
  real, lost = api.json, []

  def json_(method, path, body=None):
    out = real(method, path, body)
    if path.endswith("/messages") and not lost:
      lost.append(1)
      raise TimeoutError("timed out")
    return out
  api.json = json_


def test_after_a_lost_approve_a_press_can_only_repeat_approve(tmp_path):
  api, b = suggested(tmp_path)
  [card] = cards(api)
  lose_first_answer(api)
  asyncio.run(b.on_click(click(card)))
  asyncio.run(b.on_click(click(card, verdict="decline")))
  assert "Approve was pressed first" in calls(api, "chat.postEphemeral")[-1]["text"]
  [item] = b.state.data["suggestions"].values()
  assert item["status"] == "pending"
  asyncio.run(b.on_click(click(card)))
  sent = [body for m, p, body in api.mobius if p == "/api/chats/chat-1/messages" and "Slack Bridge" in body["content"]]
  assert len(sent) == 2 and all("pressed Approve" in s_["content"] for s_ in sent)
  assert item["status"] == "approved"


def test_an_answer_given_before_the_press_again_still_reaches_the_thread(tmp_path):
  api, b = suggested(tmp_path)
  [card] = cards(api)
  lose_first_answer(api)
  asyncio.run(b.on_click(click(card)))
  [item] = b.state.data["suggestions"].values()
  item["handoff"]["since"] -= 60_000                 # the first press was a minute ago ...
  api.answer("chat-1", "Created the ticket: TEAM-7.", mid="a2")
  api.chats["chat-1"]["messages"][-1]["ts"] = str(int(item["handoff"]["since"]) + 30_000)  # ... answered since

  async def flow():
    await b.on_click(click(card))
    await settle(b)
  asyncio.run(flow())
  assert "Created the ticket: TEAM-7." in json.dumps(calls(api, "chat.postMessage")[-1])


def test_if_the_presser_cannot_be_looked_up_they_are_told(tmp_path):
  api, b = suggested(tmp_path)
  [card] = cards(api)
  b._users.clear()
  del api.users["UADA"]
  asyncio.run(b.on_click(click(card)))
  assert calls(api, "chat.postEphemeral")[0]["text"] == bridge.CHECK_FAILED
  assert list(b.state.data["suggestions"].values())[0]["status"] == "pending"


def test_if_the_chat_cannot_take_it_the_button_can_be_pressed_again(tmp_path):
  api, b = suggested(tmp_path)
  [card] = cards(api)
  real = api.json

  def refuse(method, path, body=None):
    if path.endswith("/messages"):
      raise RuntimeError("POST -> 503")
    return real(method, path, body)
  api.json = refuse
  asyncio.run(b.on_click(click(card)))
  assert "press again" in calls(api, "chat.postEphemeral")[0]["text"]
  assert list(b.state.data["suggestions"].values())[0]["status"] == "pending"


def test_someone_with_full_access_can_approve_an_ask_first_request_from_slack(tmp_path):
  api, b = bridge_with(tmp_path, {})
  with_ts(api)
  api.users.update(USERS)
  api.access = {"allowed": [ANA, ADA], "blocked": []}

  async def flow():
    await b.on_event(ev(type="app_mention", user="UANA", text=f"<@{BOT}> add me as a reviewer",
                        ts="5.0", channel="CDEV"))
    api.answer("chat-1", "That needs the owner.\n\n" + ask_block())
    await settle(b)
    [card] = cards(api)
    await b.on_click(click(card, user="UANA"))       # ask-first, so not Full
    assert len([1 for m, p, _ in api.mobius if p == "/api/app-chats/start"]) == 1
    await b.on_click(click(card))
    api.answer("chat-2", "Done: Ana is now a reviewer.")
    await settle(b)
  asyncio.run(flow())
  [item] = b.state.data["approvals"].values()
  assert item["status"] == "approved" and item["decided_by"] == "Ada"
  starts = [body for m, p, body in api.mobius if p == "/api/app-chats/start"]
  assert len(starts) == 2 and starts[1]["scope"] == f"approved:{item['id']}"
  assert "approved by Ada in Slack" in starts[1]["content"]
  assert "mobius-suggest" not in starts[1]["system_prompt"]
  assert "✅ Ada approved it." in json.dumps(calls(api, "chat.postMessage"), ensure_ascii=False)
  [update] = calls(api, "chat.update")
  assert "Approved by Ada" in json.dumps(update["blocks"])


def test_an_expired_ask_first_request_cannot_be_approved_from_slack(tmp_path):
  api, b = bridge_with(tmp_path, {})
  with_ts(api)
  api.users.update(USERS)
  api.access = {"allowed": [ANA, ADA], "blocked": []}

  async def flow():
    await b.on_event(ev(type="app_mention", user="UANA", text=f"<@{BOT}> add me", ts="5.0", channel="CDEV"))
    api.answer("chat-1", ask_block())
    await settle(b)
  asyncio.run(flow())
  [card] = cards(api)
  [item] = b.state.data["approvals"].values()
  item["asked_at"] -= core.APPROVAL_EXPIRE_SECONDS + 60
  asyncio.run(b.on_click(click(card)))
  assert "expired" in calls(api, "chat.postEphemeral")[0]["text"]
  assert item["status"] == "expired"
  assert len([1 for m, p, _ in api.mobius if p == "/api/app-chats/start"]) == 1   # only the asker's chat


def test_a_request_decided_in_the_window_closes_its_slack_card(tmp_path):
  decisions = {}
  api, b = bridge_with(tmp_path, decisions)
  with_ts(api)

  async def flow():
    await b.on_event(ev(type="app_mention", user="UANA", text=f"<@{BOT}> add me", ts="5.0", channel="CDEV"))
    api.answer("chat-1", ask_block())
    await settle(b)
  asyncio.run(flow())
  [aid] = b.state.data["approvals"]
  decisions[aid] = "decline"
  asyncio.run(b.settle_approvals())
  [update] = calls(api, "chat.update")
  assert "Declined in Möbius" in json.dumps(update["blocks"], ensure_ascii=False)


# Tickets from reading along --------------------------------------------------------

def test_full_chats_are_told_to_suggest_tickets_for_action_items():
  assert "action item" in core.conversation_prompt("7", core.FULL)
  assert "Kanban ticket" in core.conversation_prompt("7", core.FULL)


def read_along_ticket(tmp_path):
  api, b = make(tmp_path)
  b.bot_user, b.team_id = BOT, "T1"
  with_ts(api)
  api.users.update(USERS)
  api.access = {"allowed": [ANA_FULL, BEN, ADA], "blocked": []}

  async def flow():
    assert await b.suggest_tickets("CDEV", "#dev", [{"reply_to": "95.0", "title": "Fix login", "details": ""}],
                                   [{"ts": "95.0", "thread_ts": "94.0", "user": "UBEN", "text": "login is flaky"}]) == 1
  asyncio.run(flow())
  return api, b


def test_approving_a_read_along_ticket_starts_one_full_chat_that_creates_it(tmp_path):
  api, b = read_along_ticket(tmp_path)
  [card] = cards(api)
  assert card["thread_ts"] == "94.0"

  async def flow():
    await b.on_click(click(card))
    await b.on_click(click(card))
    api.answer("chat-1", "Created “Fix login” on the Team board.")
    await settle(b)
  asyncio.run(flow())
  started = [body for m, p, body in api.mobius if p == "/api/app-chats/start"]
  assert len(started) == 1
  assert "Create a Kanban ticket" in started[0]["content"] and "pressed Approve" in started[0]["content"]
  assert "login is flaky" in started[0]["content"] and "Ben" in started[0]["content"]
  assert core.TICKET_PROMPT in started[0]["system_prompt"]
  assert "mobius-suggest" not in started[0]["system_prompt"]
  assert "Created “Fix login”" in json.dumps(calls(api, "chat.postMessage")[-1], ensure_ascii=False)
  [item] = b.state.data["suggestions"].values()
  assert item["status"] == "approved"


def test_declining_a_read_along_ticket_starts_nothing(tmp_path):
  api, b = read_along_ticket(tmp_path)
  [card] = cards(api)
  asyncio.run(b.on_click(click(card, verdict="decline")))
  assert not [1 for m, p, _ in api.mobius if p == "/api/app-chats/start"]
  [item] = b.state.data["suggestions"].values()
  assert item["status"] == "declined"
  assert "Declined by Ada" in json.dumps(calls(api, "chat.update")[0]["blocks"])


def test_read_along_tickets_keep_only_the_newest_suggestions(tmp_path, monkeypatch):
  monkeypatch.setattr(core, "SUGGESTIONS_KEEP", 2)
  api, b = read_along_ticket(tmp_path)
  for n in range(3):
    asyncio.run(b.suggest_tickets("CDEV", "#dev", [{"reply_to": f"9{n}.5", "title": f"T{n}", "details": ""}],
                                  [{"ts": f"9{n}.5", "user": "UBEN", "text": "x"}]))
  assert len(b.state.data["suggestions"]) == 2
