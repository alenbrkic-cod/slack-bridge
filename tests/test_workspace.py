"""Workspace access: with it on, every member of the bot's own workspace can
use the bot at Limited without asking; the owner still raises or blocks people.

Run: python3 -m pytest -q tests  (from the app folder)
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bridge_core as core  # noqa: E402
from test_bridge import BOT, ev, fast, make, said_anything, settle  # noqa: E402,F401

COLLEAGUE = {"id": "UCOL", "team_id": "T1", "profile": {"display_name": "col", "real_name": "Col League"}}
PARTNER_ORG = {"id": "UEXT", "team_id": "T9", "profile": {"display_name": "ext"}}
STRANGER = {"id": "USTR", "team_id": "T1", "is_stranger": True, "profile": {"display_name": "str"}}
GUEST = {"id": "UGUE", "team_id": "T1", "is_restricted": True, "profile": {"display_name": "gue"}}
OPEN = {"workspace": "limited", "allowed": [], "blocked": []}


def starts(api):
  return [body for m, p, body in api.mobius if p == "/api/app-chats/start"]


def published(api):
  saved = [body for m, p, body in api.mobius if m == "PUT" and p.endswith("/requests.json")]
  return saved[-1] if saved else {}


def workspace_bridge(tmp_path, access):
  api, b = make(tmp_path)
  b.bot_user, b.team_id = BOT, "T1"
  api.users.update({u["id"]: u for u in (COLLEAGUE, PARTNER_ORG, STRANGER, GUEST)})
  api.access = access
  return api, b


def test_workspace_access_is_off_unless_the_owner_turned_it_on():
  assert not core.workspace_open({})
  assert not core.workspace_open(None)
  assert not core.workspace_open({"workspace": "full"})  # never a way to hand out Full
  assert core.workspace_open(OPEN)


def test_a_colleague_gets_a_limited_chat_without_asking(tmp_path):
  api, b = workspace_bridge(tmp_path, OPEN)

  async def flow():
    await b.on_event(ev(type="app_mention", user="UCOL", text=f"<@{BOT}> summarise this page", ts="1.0", channel="CDEV"))
    api.answer("chat-1", "Here it is.")
    await settle(b)

  asyncio.run(flow())
  [start] = starts(api)
  assert start["agent_access"] == core.LIMITED_ACCESS and start["scope"].endswith(":limited")
  assert api.pushes() == []                      # no access request to answer
  [member] = published(api)["members"]
  assert member["id"] == "UCOL" and member["count"] == 1 and member["where"] == "#dev"
  assert published(api)["requests"] == []


def test_people_from_other_workspaces_guests_and_blocked_people_stay_out(tmp_path):
  api, b = workspace_bridge(tmp_path, {**OPEN, "blocked": [{"id": "UCOL"}]})

  async def flow():
    for i, uid in enumerate(["UEXT", "USTR", "UGUE", "UCOL"]):
      await b.on_event(ev(type="app_mention", user=uid, text=f"<@{BOT}> hi", ts=f"2.{i}", channel="CDEV"))

  asyncio.run(flow())
  assert starts(api) == []
  outcomes = {a["user"]: a["detail"] for a in b.state.data["activity"]}
  assert outcomes == {"UEXT": "asked for access", "USTR": "asked for access",
                      "UGUE": "guest", "UCOL": "blocked"}
  # Someone from a partner organisation still has to be allowed by name.
  assert {r["id"] for r in published(api)["requests"]} == {"UEXT", "USTR"}


def test_named_people_keep_their_own_level(tmp_path):
  api, b = workspace_bridge(tmp_path, {**OPEN, "allowed": [{"id": "UCOL", "level": "full"}]})

  async def flow():
    await b.on_event(ev(type="message", channel_type="im", user="UCOL", text="deploy", ts="3.0", channel="DCOL"))
    api.answer("chat-1", "Done.")
    await settle(b)

  asyncio.run(flow())
  [start] = starts(api)
  assert "agent_access" not in start
  assert "members" not in published(api) or published(api)["members"] == []


def test_turning_it_on_lets_in_colleagues_already_waiting(tmp_path):
  api, b = workspace_bridge(tmp_path, {"allowed": [], "blocked": []})
  asyncio.run(b.on_event(ev(type="app_mention", user="UCOL", text=f"<@{BOT}> hi", ts="4.0", channel="CDEV")))
  asyncio.run(b.on_event(ev(type="app_mention", user="UEXT", text=f"<@{BOT}> hi", ts="4.1", channel="CDEV")))
  assert not said_anything(api) and len(published(api)["requests"]) == 2

  api.access = OPEN
  asyncio.run(b.settle_requests())
  notices = [p for m, p in api.calls if m == "chat.postMessage"]
  assert notices == [{"channel": "UCOL", "text": core.ACCESS_GRANTED}]
  assert [r["id"] for r in published(api)["requests"]] == ["UEXT"]   # still the owner's call
