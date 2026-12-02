"""Files an answer delivers are uploaded into the Slack thread after its text.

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
from test_bridge import BOT, FakeApi, ev, fast, settle  # noqa: E402,F401


class FileApi(FakeApi):
  """Also serves delivered files and Slack's three-step upload."""

  def __init__(self, *, scope_missing=False):
    super().__init__()
    self.files = {}        # (chat_id, name) -> bytes
    self.uploaded = []     # (url, bytes)
    self.scope_missing = scope_missing

  def generated_file(self, chat_id, name):
    return self.files[(chat_id, name)]

  def upload_bytes(self, url, data):
    self.uploaded.append((url, data))

  def slack(self, method, params=None, **kw):
    if method == "files.getUploadURLExternal":
      self.calls.append((method, params))
      if self.scope_missing:
        raise bridge.SlackError(f"{method}: missing_scope")
      n = sum(m == method for m, _ in self.calls)
      return {"ok": True, "upload_url": f"https://files.slack.com/upload/v1/{n}", "file_id": f"F{n}"}
    return super().slack(method, params, **kw)

  def deliver(self, chat_id, text, files):
    self.answer(chat_id, text)
    message = self.chats[chat_id]["messages"][-1]
    message["blocks"].append({"type": "generated_files", "files": [
      {"name": name, "size": len(data), "mime_type": "text/csv"} for name, data in files]})
    for name, data in files:
      self.files[(chat_id, name)] = data


def make(tmp_path, **kw):
  api = FileApi(**kw)
  b = bridge.Bridge(api, bridge.State(tmp_path / "s.json"), origin="https://m.example")
  b.bot_user = BOT
  return api, b


def ask(api, b, files, text="Here is the report."):
  async def flow():
    await b.on_event(ev(type="app_mention", user="UANA", text=f"<@{BOT}> export it", ts="1.0", channel="CDEV"))
    api.deliver("chat-1", text, files)
    await settle(b)
  asyncio.run(flow())


def test_a_delivered_file_is_uploaded_into_the_thread_after_the_reply(tmp_path):
  api, b = make(tmp_path)
  ask(api, b, [("report.csv", b"a,b\n1,2\n")])
  assert [p["blocks"][0]["text"] for p in api.posts()] == ["Here is the report."]
  [(method, slot)] = [(m, p) for m, p in api.calls if m == "files.getUploadURLExternal"]
  assert slot == {"filename": "report.csv", "length": 8}
  assert api.uploaded == [("https://files.slack.com/upload/v1/1", b"a,b\n1,2\n")]
  [(_, done)] = [(m, p) for m, p in api.calls if m == "files.completeUploadExternal"]
  assert done["channel_id"] == "CDEV" and done["thread_ts"] == "1.0"
  assert json.loads(done["files"]) == [{"id": "F1", "title": "report.csv"}]
  # The text went first, the files after it.
  order = [m for m, _ in api.calls if m in ("chat.postMessage", "files.completeUploadExternal")]
  assert order == ["chat.postMessage", "files.completeUploadExternal"]


def test_files_past_the_limit_are_named_in_the_thread_not_dropped(tmp_path, monkeypatch):
  monkeypatch.setattr(core, "MAX_FILES_PER_REPLY", 1)
  api, b = make(tmp_path)
  ask(api, b, [("one.csv", b"1"), ("two.csv", b"2")])
  [(_, done)] = [(m, p) for m, p in api.calls if m == "files.completeUploadExternal"]
  assert [f["title"] for f in json.loads(done["files"])] == ["one.csv"]
  assert "two.csv is past the 1-file limit" in api.posts()[-1]["blocks"][0]["text"]


def test_a_file_over_the_size_limit_is_not_uploaded():
  chosen, skipped = core.files_to_upload([{"name": "big.zip", "size": core.MAX_FILE_BYTES + 1}])
  assert chosen == [] and skipped == ["big.zip is over 100 MB"]


def test_without_the_files_scope_the_thread_says_what_the_owner_must_do(tmp_path):
  api, b = make(tmp_path, scope_missing=True)
  ask(api, b, [("report.csv", b"x")])
  note = api.posts()[-1]["blocks"][0]["text"]
  assert "files:write" in note and "Open in Möbius" in note
  assert not any(m == "files.completeUploadExternal" for m, _ in api.calls)


def test_an_answer_without_files_uploads_nothing(tmp_path):
  api, b = make(tmp_path)

  async def flow():
    await b.on_event(ev(type="app_mention", user="UANA", text=f"<@{BOT}> hi", ts="1.0", channel="CDEV"))
    api.answer("chat-1", "Hello.")
    await settle(b)

  asyncio.run(flow())
  assert not any(m.startswith("files.") for m, _ in api.calls)


def test_both_levels_are_told_how_to_share_files():
  for level in core.LEVELS:
    assert "$MOBIUS_GENERATED_DIR" in core.system_prompt("12", level)


def test_every_level_is_told_images_and_documents_from_slack_reach_it():
  for level in core.LEVELS:
    prompt = core.system_prompt("12", level)
    assert "not forwarded" not in prompt
    assert "reach you as attachments" in prompt
    assert "documents (PDF, Word, Excel" in prompt
