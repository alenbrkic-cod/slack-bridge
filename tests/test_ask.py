"""Ask-first access: a confined chat that can hand one task to the owner, which
runs with full access only after the owner approves that exact task.

Run: python3 -m pytest -q tests  (from the app folder)
"""
import asyncio
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bridge_core as core  # noqa: E402
from test_bridge import BOT, ev, fast, make, settle  # noqa: E402,F401

ANA = {"id": "UANA", "name": "Ana Kovač", "level": "ask"}
ORIGIN = {"person": {"id": "UANA", "name": "ana"}, "where": "#dev", "channel": "CDEV", "thread_ts": "1.0"}


def ask_block(task="Add Ana to the Review Bot reviewers list.", why="She reviews design PRs now."):
  return f"```mobius-ask-owner\n{json.dumps({'task': task, 'why': why})}\n```"


def counter():
  n = iter(range(1, 100))
  return lambda: f"a{next(n)}"


# The level ---------------------------------------------------------------------

def test_ask_first_is_confined_like_limited_in_its_own_chat():
  assert core.start_access(core.ASK) == {"agent_access": core.LIMITED_ACCESS}
  assert core.thread_key("slack:T1:C:1.0", core.ASK) == "slack:T1:C:1.0:ask"
  assert core.thread_key("slack:T1:C:1.0", core.LIMITED) == "slack:T1:C:1.0:limited"
  assert core.level_of({"allowed": [ANA]}, "UANA") == core.ASK
  prompt = core.system_prompt("7", core.ASK)
  assert "mobius-ask-owner" in prompt and "/data/apps/7" not in prompt
  assert "mobius-ask-owner" not in core.system_prompt("7", core.LIMITED)


def test_an_ask_block_becomes_one_pending_request_and_a_note_for_the_thread():
  text, made = core.apply_ask_blocks(f"I need the owner for that.\n\n{ask_block()}", core.ASK, 0,
                                     counter(), 100, ORIGIN)
  assert "asked the Möbius owner to approve this" in text and "mobius-ask-owner" not in text
  [item] = made
  assert item["id"] == "a1" and item["status"] == "pending" and item["task"].startswith("Add Ana")
  assert item["why"] == "She reviews design PRs now." and item["channel"] == "CDEV"


def test_only_ask_first_chats_can_ask_and_waiting_requests_are_capped():
  text, made = core.apply_ask_blocks(ask_block(), core.LIMITED, 0, counter(), 1, ORIGIN)
  assert made == [] and "Only people with ask-first access" in text
  text, made = core.apply_ask_blocks(ask_block(), core.ASK, core.MAX_PENDING_PER_PERSON, counter(), 1, ORIGIN)
  assert made == [] and "already have" in text
  _, made = core.apply_ask_blocks(ask_block(task="  "), core.ASK, 0, counter(), 1, ORIGIN)
  assert made == []


def test_requests_expire_after_a_day():
  item = {"status": "pending", "asked_at": 1000}
  assert not core.approval_expired(item, 1000 + core.APPROVAL_EXPIRE_SECONDS - 1)
  assert core.approval_expired(item, 1000 + core.APPROVAL_EXPIRE_SECONDS + 1)
  assert not core.approval_expired({**item, "status": "approved"}, 10**12)


# The flow ------------------------------------------------------------------------

def bridge_with(tmp_path, decisions):
  api, b = make(tmp_path)
  b.bot_user, b.team_id = BOT, "T1"
  api.access = {"allowed": [ANA], "blocked": []}
  request = api.request

  def fake_request(method, path, body=None, **kw):
    if method == "GET" and path.endswith("/approvals-owner.json"):
      api.mobius.append((method, path, body))
      return 200, {}, json.dumps({"decisions": decisions}).encode()
    return request(method, path, body, **kw)

  api.request = fake_request
  return api, b


def starts(api):
  return [body for m, p, body in api.mobius if p == "/api/app-chats/start"]


def thread_posts(api, ts="5.0"):
  return [json.dumps(p, ensure_ascii=False) for m, p in api.calls
          if m == "chat.postMessage" and p.get("thread_ts") == ts]


def ask(api, b):
  async def flow():
    await b.on_event(ev(type="app_mention", user="UANA", text=f"<@{BOT}> add me as a reviewer",
                        ts="5.0", channel="CDEV"))
    api.answer("chat-1", "That needs the owner.\n\n" + ask_block())
    await settle(b)
  asyncio.run(flow())


def test_an_ask_first_request_waits_for_the_owner_and_runs_nothing_more(tmp_path):
  api, b = bridge_with(tmp_path, {})
  ask(api, b)
  [start] = starts(api)
  assert start["agent_access"] == core.LIMITED_ACCESS and start["scope"].endswith(":ask")
  *_, note, card = thread_posts(api)
  assert "asked the Möbius owner" in note and "mobius_approve" in card
  [push] = [p for p in api.pushes() if "needs your OK" in p["title"]]
  assert "Add Ana to the Review Bot reviewers list." in push["body"]
  published = [body for m, p, body in api.mobius if m == "PUT" and p.endswith("/approvals.json")][-1]
  assert published["approvals"][0]["status"] == "pending"
  asyncio.run(b.settle_approvals())   # the owner hasn't answered
  assert len(starts(api)) == 1


def only_id(b):
  [aid] = b.state.data["approvals"]
  return aid


def test_an_approved_task_runs_once_with_full_access_and_answers_in_the_thread(tmp_path):
  decisions = {}
  api, b = bridge_with(tmp_path, decisions)
  ask(api, b)
  aid = only_id(b)
  decisions[aid] = "approve"

  async def flow():
    await b.settle_approvals()
    await b.settle_approvals()          # decided once
    api.answer("chat-2", "Done: Ana is now a reviewer.")
    await settle(b)

  asyncio.run(flow())
  first, approved = starts(api)
  assert "agent_access" not in approved and approved["scope"] == f"approved:{aid}"
  assert approved["content"].startswith("Approved task, asked by ana in #dev")
  assert "Do exactly that task and nothing more" in approved["system_prompt"]
  posts = thread_posts(api)
  assert any("approved it" in p for p in posts) and "Done: Ana is now a reviewer." in posts[-1]
  assert b.state.data["approvals"][aid]["status"] == "approved"


def test_a_new_request_never_inherits_an_old_decision_after_a_reset(tmp_path):
  # The owner's answers outlive the job's own state; ids must never repeat.
  api, b = bridge_with(tmp_path, {"a1": "approve", "a2": "approve"})
  ask(api, b)
  asyncio.run(b.settle_approvals())
  assert len(starts(api)) == 1 and b.state.data["approvals"][only_id(b)]["status"] == "pending"


def test_an_approved_task_that_cannot_start_says_so_in_the_thread(tmp_path):
  decisions = {}
  api, b = bridge_with(tmp_path, decisions)
  ask(api, b)
  decisions[only_id(b)] = "approve"

  async def refuse(*_a, **_k):
    raise RuntimeError("POST /api/app-chats/start -> 503")

  b.start_chat = refuse
  asyncio.run(b.settle_approvals())
  assert "couldn't start the task" in thread_posts(api)[-1]
  assert "503" in b.state.data["approvals"][only_id(b)]["problem"]


def test_a_declined_or_expired_request_is_said_in_the_thread_and_never_runs(tmp_path):
  decisions = {}
  api, b = bridge_with(tmp_path, decisions)
  ask(api, b)
  decisions[only_id(b)] = "decline"
  asyncio.run(b.settle_approvals())
  assert len(starts(api)) == 1 and "didn't approve" in thread_posts(api)[-1]

  (tmp_path / "later").mkdir()
  api2, b2 = bridge_with(tmp_path / "later", {})
  ask(api2, b2)
  asyncio.run(b2.settle_approvals(now=time.time() + core.APPROVAL_EXPIRE_SECONDS + 60))
  assert len(starts(api2)) == 1 and "expired" in thread_posts(api2)[-1]
  assert b2.state.data["approvals"][only_id(b2)]["status"] == "expired"
