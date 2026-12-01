"""Scheduled posts: someone allowed asks @mobius in Slack, the agent answers
with a schedule block, and the bridge posts on that schedule.

Run: python3 -m pytest -q tests  (from the app folder)
"""
import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bridge  # noqa: E402
import bridge_core as core  # noqa: E402
from test_bridge import BOT, FakeApi, ev, fast, settle  # noqa: E402,F401  (fast: quick polling)

TZ = "Europe/Berlin"
ORIGIN = core.ScheduleOrigin(channel="CDEV", where="#dev-team", user="UANA", user_name="ana")
DAILY = {"action": "add", "title": "AI releases", "instructions": "List today's AI releases.",
         "days": [1, 2, 3, 4, 5, 6, 7], "time": "09:00", "tz": TZ}


def block(cmd) -> str:
  return f"```mobius-schedule\n{json.dumps(cmd)}\n```"


def at(text: str) -> float:
  return datetime.fromisoformat(text).replace(tzinfo=ZoneInfo(TZ)).timestamp()


def apply(text, schedules=(), now_ms=0):
  ids = iter(["s1", "s2", "s3"])
  return core.apply_schedule_blocks(text, ORIGIN, list(schedules), lambda: next(ids), now_ms)


class ScheduleApi(FakeApi):
  owner_choices = {}

  def request(self, method, path, body=None, **kw):
    if method == "GET" and path.endswith("/" + bridge.SCHEDULE_OWNER_FILE):
      self.mobius.append((method, path, body))
      return 200, {}, json.dumps(self.owner_choices).encode()
    return super().request(method, path, body, **kw)

  def published(self):
    saved = [body for m, p, body in self.mobius if m == "PUT" and p.endswith("/schedules.json")]
    return saved[-1]["schedules"] if saved else None


def make(tmp_path):
  api = ScheduleApi()
  b = bridge.Bridge(api, bridge.State(tmp_path / "s.json"), origin="https://m.example")
  b.bot_user = BOT
  return api, b


def add_schedule(b, **changes):
  item = {**DAILY, **changes}
  _, schedules, _ = apply(block(item), now_ms=int(at("2026-11-30T08:00") * 1000))
  b.state.data["schedules"] = schedules
  return schedules[0]


async def finish_runs(b):
  for task in list(b.schedule_tasks.values()):
    await asyncio.wait_for(task, 3)


# Setting one up -------------------------------------------------------------------

def test_a_schedule_block_becomes_a_schedule_for_the_askers_channel():
  text, schedules, changes = apply(f"On it.\n\n{block(DAILY)}", now_ms=5000)
  [item] = schedules
  assert item["channel"] == "CDEV" and item["where"] == "#dev-team"
  assert item["created_by"] == {"id": "UANA", "name": "ana"} and item["since"] == 5000
  assert [c.kind for c in changes] == ["added"]
  assert "mobius-schedule" not in text
  assert text.startswith("On it.") and "every day at 09:00 (Europe/Berlin)" in text and "`s1`" in text


@pytest.mark.parametrize("change, reason", [
  ({"time": "9am"}, "time must be 24-hour"),
  ({"tz": "Mars/Base"}, "tz must be a time zone"),
  ({"days": [0, 8]}, "days must list weekdays"),
  ({"instructions": " "}, "no instructions"),
])
def test_an_unusable_schedule_is_refused_with_the_reason(change, reason):
  text, schedules, changes = apply(block({**DAILY, **change}))
  assert schedules == [] and changes == []
  assert text.startswith("⚠️ Nothing was scheduled") and reason in text


def test_unreadable_block_is_refused_not_posted_raw():
  text, schedules, _ = apply("```mobius-schedule\n{not json\n```")
  assert schedules == [] and "couldn't be read" in text and "{not json" not in text


def test_schedules_are_capped():
  full = [{"id": str(i), "channel": "C"} for i in range(core.MAX_SCHEDULES)]
  text, schedules, _ = apply(block(DAILY), full)
  assert len(schedules) == core.MAX_SCHEDULES and "remove one first" in text


def test_a_schedule_can_only_be_removed_from_where_it_posts():
  _, schedules, _ = apply(block(DAILY))
  elsewhere = core.ScheduleOrigin(channel="COTHER", where="#random", user="UX", user_name="x")
  text, kept, changes = core.apply_schedule_blocks(
    block({"action": "remove", "id": "s1"}), elsewhere, schedules, lambda: "x", 0)
  assert kept == schedules and changes == [] and "remove it from there" in text
  text, kept, changes = apply(block({"action": "remove", "id": "s1"}), schedules)
  assert kept == [] and [c.kind for c in changes] == ["removed"] and "Stopped" in text


# When it is due ------------------------------------------------------------------------

def test_due_once_at_its_time_on_its_days_only():
  item = {**DAILY, "days": [1], "since": int(at("2026-11-29T00:00") * 1000)}  # Mondays
  monday_9 = at("2026-11-30T09:00")
  assert core.schedule_due(item, 0, at("2026-11-30T08:59")) is None
  assert core.schedule_due(item, 0, at("2026-11-30T09:00:30")) == monday_9
  assert core.schedule_due(item, monday_9, at("2026-11-30T09:01")) is None  # already done
  assert core.schedule_due(item, 0, at("2026-12-01T09:01")) is None  # Tuesday


def test_a_moment_missed_by_long_or_from_before_it_existed_is_skipped():
  item = {**DAILY, "since": int(at("2026-11-30T08:00") * 1000)}
  assert core.schedule_due(item, 0, at("2026-11-30T09:45")) is None
  late = {**item, "since": int(at("2026-11-30T09:10") * 1000)}
  assert core.schedule_due(late, 0, at("2026-11-30T09:15")) is None


# The bridge ------------------------------------------------------------------------------

def test_an_answer_with_a_schedule_saves_it_and_tells_the_owner(tmp_path):
  api, b = make(tmp_path)

  async def flow():
    await b.on_event(ev(type="app_mention", user="UANA", text=f"<@{BOT}> daily AI news here",
                        ts="7.0", channel="CDEV"))
    api.answer("chat-1", f"Done.\n\n{block(DAILY)}")
    await settle(b)

  asyncio.run(flow())
  [start] = [body for m, p, body in api.mobius if p == "/api/app-chats/start"]
  assert "mobius-schedule" in start["system_prompt"] and "/data/apps/7/schedules.json" in start["system_prompt"]
  [post] = api.posts()
  assert "mobius-schedule" not in post["blocks"][0]["text"] and "Scheduled *AI releases*" in post["blocks"][0]["text"]
  [item] = b.schedules
  assert item["channel"] == "CDEV" and item["where"] == "#dev" and item["created_by"]["name"] == "ana"
  assert api.published()[0]["when"] == "every day at 09:00 (Europe/Berlin)"
  assert any(p["title"] == "Slack schedule added" for p in api.pushes())


def test_a_due_schedule_posts_its_answer_as_a_new_channel_message_once(tmp_path):
  api, b = make(tmp_path)
  item = add_schedule(b)

  async def flow():
    await b.tick_schedules(now=at("2026-11-30T09:00:10"))
    await asyncio.sleep(0.02)
    api.answer("chat-1", "*AI today*: a new model shipped.")
    await finish_runs(b)
    await b.tick_schedules(now=at("2026-11-30T09:05"))

  asyncio.run(flow())
  [start] = [body for m, p, body in api.mobius if p == "/api/app-chats/start"]
  assert start["system_prompt"] == core.SCHEDULED_SYSTEM_PROMPT
  assert start["content"].startswith("Write the post for ") and "List today's AI releases." in start["content"]
  [post] = api.posts()
  assert post["channel"] == "CDEV" and "thread_ts" not in post
  assert post["blocks"][0]["text"] == "*AI today*: a new model shipped."
  run = b.state.data["schedule_runs"][item["id"]]
  assert run["last"]["outcome"] == "posted" and run["last_text"].startswith("*AI today*")


def test_the_next_run_sees_the_previous_post(tmp_path):
  api, b = make(tmp_path)
  item = add_schedule(b)
  b.state.data["schedule_runs"][item["id"]] = {"slot": at("2026-11-30T09:00"), "last_text": "Yesterday's news."}

  async def flow():
    await b.tick_schedules(now=at("2026-12-01T09:00:10"))
    await asyncio.sleep(0.02)
    for task in b.schedule_tasks.values():
      task.cancel()

  asyncio.run(flow())
  [start] = [body for m, p, body in api.mobius if p == "/api/app-chats/start"]
  assert start["content"].endswith("Your previous post, for reference:\n\nYesterday's news.")


def test_skip_posts_nothing(tmp_path):
  api, b = make(tmp_path)
  item = add_schedule(b)

  async def flow():
    await b.tick_schedules(now=at("2026-11-30T09:00:10"))
    await asyncio.sleep(0.02)
    api.answer("chat-1", "SKIP: nothing new today")
    await finish_runs(b)

  asyncio.run(flow())
  assert api.posts() == []
  assert b.state.data["schedule_runs"][item["id"]]["last"]["outcome"] == "skipped"
  assert not any("didn't post" in p["title"] for p in api.pushes())


def test_a_question_instead_of_a_post_fails_and_tells_the_owner(tmp_path):
  api, b = make(tmp_path)
  add_schedule(b)

  async def flow():
    await b.tick_schedules(now=at("2026-11-30T09:00:10"))
    await asyncio.sleep(0.02)
    api.answer("chat-1", "Which models?", question=True)
    await finish_runs(b)

  asyncio.run(flow())
  assert api.posts() == []
  assert any(p["title"] == "“AI releases” didn't post" for p in api.pushes())


def test_paused_schedules_wait_and_deleted_ones_are_dropped(tmp_path):
  api, b = make(tmp_path)
  item = add_schedule(b)
  api.owner_choices = {"paused": [item["id"]]}
  asyncio.run(b.tick_schedules(now=at("2026-11-30T09:00:10")))
  assert not b.schedule_tasks and b.schedules
  api.owner_choices = {"deleted": [item["id"]]}
  asyncio.run(b.tick_schedules(now=at("2026-11-30T09:00:20")))
  assert b.schedules == [] and api.published() == []


def stopped_mid_run(tmp_path, stop):
  """A run that is writing its post when ``stop(api, b, item)`` happens."""
  api, b = make(tmp_path)
  item = add_schedule(b)

  async def flow():
    await b.tick_schedules(now=at("2026-11-30T09:00:10"))
    await asyncio.sleep(0.02)
    task = b.schedule_tasks[item["id"]]
    await stop(api, b, item)
    api.answer("chat-1", "A post nobody wants now.")
    try:
      await asyncio.wait_for(task, 3)
    except asyncio.CancelledError:
      pass
    await asyncio.sleep(0)
    return task

  return api, b, item, asyncio.run(flow())


def test_deleting_a_schedule_while_its_post_is_written_posts_nothing(tmp_path):
  async def delete(api, b, item):
    api.owner_choices = {"deleted": [item["id"]]}
    await b.tick_schedules(now=at("2026-11-30T09:00:20"))

  api, b, item, task = stopped_mid_run(tmp_path, delete)
  assert task.cancelled() and api.posts() == [] and b.schedules == []


def test_deleting_just_before_the_post_goes_out_still_posts_nothing(tmp_path):
  async def delete(api, b, item):
    api.owner_choices = {"deleted": [item["id"]]}   # seen only by the check before posting

  api, b, item, _ = stopped_mid_run(tmp_path, delete)
  assert api.posts() == []
  assert b.schedule_run(item["id"])["last"]["outcome"] == "stopped"


def test_pausing_a_schedule_while_its_post_is_written_posts_nothing(tmp_path):
  async def pause(api, b, item):
    api.owner_choices = {"paused": [item["id"]]}

  api, b, item, _ = stopped_mid_run(tmp_path, pause)
  assert api.posts() == []
  last = b.schedule_run(item["id"])["last"]
  assert last["outcome"] == "stopped" and "paused" in last["detail"]
  assert not any("didn't post" in p["title"] for p in api.pushes())


def test_stopping_a_schedule_from_slack_while_its_post_is_written_posts_nothing(tmp_path):
  async def remove(api, b, item):
    thread = {"channel": "CDEV", "where": "#dev-team", "asker": {"id": "UANA", "name": "ana"},
              "level": "full"}
    text = await b.apply_schedule_blocks(thread, block({"action": "remove", "id": item["id"]}))
    assert "Stopped" in text

  api, b, item, task = stopped_mid_run(tmp_path, remove)
  assert task.cancelled() and api.posts() == []


def test_a_post_owed_from_before_a_pause_is_dropped_not_posted_late(tmp_path):
  api, b = make(tmp_path)
  item = add_schedule(b)
  b.schedule_run(item["id"])["pending"] = {"chat_id": "chat-9", "since": 0, "started": 0}
  api.owner_choices = {"paused": [item["id"]]}
  asyncio.run(b.tick_schedules(now=at("2026-11-30T09:20")))
  run = b.schedule_run(item["id"])
  assert "pending" not in run and run["last"]["outcome"] == "stopped" and not b.schedule_tasks


def test_only_its_creator_or_someone_with_full_access_can_stop_a_schedule():
  _, schedules, _ = apply(block(DAILY))         # set up by ana (UANA) in #dev-team
  remove = block({"action": "remove", "id": "s1"})
  ben = core.ScheduleOrigin(channel="CDEV", where="#dev-team", user="UBEN", user_name="ben")
  text, kept, changes = core.apply_schedule_blocks(remove, ben, schedules, lambda: "x", 0)
  assert kept == schedules and changes == [] and "Only ana or someone with full access" in text
  full_ben = core.ScheduleOrigin(channel="CDEV", where="#dev-team", user="UBEN", user_name="ben",
                                 level=core.FULL)
  _, kept, _ = core.apply_schedule_blocks(remove, full_ben, schedules, lambda: "x", 0)
  assert kept == []


def test_unreadable_owner_choices_post_nothing(tmp_path):
  api, b = make(tmp_path)
  add_schedule(b)
  api.owner_choices = None

  def broken(method, path, body=None, **kw):
    return 503, {}, b"{}"
  api.request = broken
  asyncio.run(b.tick_schedules(now=at("2026-11-30T09:00:10")))
  assert not b.schedule_tasks


def test_a_post_being_written_survives_a_new_run_of_the_bridge(tmp_path):
  api, b = make(tmp_path)
  add_schedule(b)

  async def first_run():
    await b.tick_schedules(now=at("2026-11-30T09:00:10"))
    await asyncio.sleep(0.02)
    for task in b.schedule_tasks.values():
      task.cancel()
    await asyncio.sleep(0)

  asyncio.run(first_run())
  b.state.save()
  b2 = bridge.Bridge(api, bridge.State(tmp_path / "s.json"))

  async def second_run():
    await b2.tick_schedules(now=at("2026-11-30T09:20"))
    api.answer("chat-1", "Late but here.")
    await finish_runs(b2)

  asyncio.run(second_run())
  assert len([p for m, p, _ in api.mobius if p == "/api/app-chats/start"]) == 1
  assert [p["blocks"][0]["text"] for p in api.posts()] == ["Late but here."]


def test_a_thread_from_before_schedules_still_names_its_channel(tmp_path):
  api, b = make(tmp_path)
  thread = {"chat_id": "chat-9", "channel": "CDEV", "thread_ts": "1.0"}
  text = asyncio.run(b.apply_schedule_blocks(thread, block(DAILY)))
  [item] = b.schedules
  assert item["where"] == "#dev" and item["created_by"]["name"] == "someone in Slack"
  assert "Scheduled *AI releases*" in text


# Posting in another channel ----------------------------------------------------------------

DM = core.ScheduleOrigin(channel="DUSER", where="a direct message to the Möbius bot",
                         user="UANA", user_name="ana")
DEV = core.ScheduleTarget(channel="CDEV", where="#dev-team")


def test_a_block_naming_another_channel_lists_it_for_checking():
  text = block({**DAILY, "channel": "#dev-team"}) + block(DAILY) + block({"action": "remove", "id": "x", "channel": "#a"})
  assert core.requested_channels(text) == ["#dev-team"]


def test_channel_refs_accept_links_ids_and_names():
  assert core.channel_ref("<#C0ABC123XYZ|dev-team>") == ("id", "C0ABC123XYZ")
  assert core.channel_ref("C0ABC123XYZ") == ("id", "C0ABC123XYZ")
  assert core.channel_ref("#Dev-Team") == ("name", "dev-team")
  assert core.channel_ref("not a channel!") is None


def test_a_confirmed_channel_gets_the_posts_and_remembers_where_it_was_asked():
  text, [item], [change] = core.apply_schedule_blocks(
    block({**DAILY, "channel": "#dev-team"}), DM, [], lambda: "s1", 0, {"#dev-team": DEV})
  assert item["channel"] == "CDEV" and item["where"] == "#dev-team"
  assert item["asked_in"] == "DUSER" and change.elsewhere
  assert "posting in #dev-team" in text


def test_an_unconfirmed_channel_is_refused_with_the_reason():
  text, schedules, changes = core.apply_schedule_blocks(
    block({**DAILY, "channel": "#secret"}), DM, [], lambda: "s1", 0,
    {"#secret": "you're not a member of #secret"})
  assert schedules == [] and changes == [] and "not a member of #secret" in text
  text, schedules, _ = core.apply_schedule_blocks(
    block({**DAILY, "channel": "#unchecked"}), DM, [], lambda: "s1", 0)
  assert schedules == [] and "couldn't be checked" in text


def test_a_schedule_set_up_elsewhere_can_be_removed_from_either_place():
  _, schedules, _ = core.apply_schedule_blocks(
    block({**DAILY, "channel": "#dev-team"}), DM, [], lambda: "s1", 0, {"#dev-team": DEV})
  remove = block({"action": "remove", "id": "s1"})
  for where in (DM, ORIGIN):  # the DM it was set up in, and #dev-team where it posts
    _, kept, changes = core.apply_schedule_blocks(remove, where, schedules, lambda: "x", 0)
    assert kept == [] and changes[0].kind == "removed"
  other = core.ScheduleOrigin(channel="COTHER", where="#random", user="UX", user_name="x")
  _, kept, _ = core.apply_schedule_blocks(remove, other, schedules, lambda: "x", 0)
  assert kept == schedules


class ChannelsApi(ScheduleApi):
  bot_in = {"CDEV": "dev-team", "CPRIV": "secret"}
  members = {"CDEV": ["UANA", "UBOB"], "CPRIV": ["UBOB"]}

  def slack(self, method, params=None, **kw):
    if method == "users.conversations":
      self.calls.append((method, params or {}))
      return {"ok": True, "channels": [{"id": i, "name": n} for i, n in self.bot_in.items()]}
    if method == "conversations.members":
      self.calls.append((method, params or {}))
      return {"ok": True, "members": self.members.get(params["channel"], [])}
    return super().slack(method, params, **kw)


def channels_bridge(tmp_path):
  api = ChannelsApi()
  b = bridge.Bridge(api, bridge.State(tmp_path / "s.json"), origin="https://m.example")
  b.bot_user = BOT
  return api, b


def test_the_bridge_checks_bot_and_asker_membership_with_slack(tmp_path):
  _, b = channels_bridge(tmp_path)

  async def check():
    return [await b.schedule_target(raw, "UANA")
            for raw in ("#dev-team", "<#CDEV|dev-team>", "#secret", "#elsewhere", "<#CNOPE|x>")]

  ok, ok_link, not_member, bot_absent, bot_absent_id = asyncio.run(check())
  assert ok == ok_link == DEV
  assert "not a member of #secret" in not_member
  assert "isn't in #elsewhere" in bot_absent and "isn't in" in bot_absent_id


def test_a_dm_schedule_for_a_channel_saves_quietly_and_tells_only_the_owner(tmp_path):
  api, b = channels_bridge(tmp_path)
  thread = {"channel": "DUSER", "where": "a direct message to the Möbius bot",
            "asker": {"id": "UANA", "name": "ana"}}

  text = asyncio.run(b.apply_schedule_blocks(thread, block({**DAILY, "channel": "#dev-team"})))
  assert "posting in #dev-team" in text
  [item] = b.schedules
  assert item["channel"] == "CDEV" and item["asked_in"] == "DUSER"
  assert api.posts() == []  # nothing is announced in the channel it posts in
  [push] = [p for p in api.pushes() if p["title"] == "Slack schedule added"]
  assert "from a direct message" in push["body"]
