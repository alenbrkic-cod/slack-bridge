"""Images people send the bot reach the agent as files attached to their message.

Run: python3 -m pytest -q tests  (from the app folder)
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bridge  # noqa: E402
import bridge_core as core  # noqa: E402
from test_bridge import BOT, FakeApi, ev, fast, settle  # noqa: E402,F401

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32
URL = "https://files.slack.com/files-pri/T1-F1/download/shot.png"


def image(fid="F1", name="shot.png", mimetype="image/png", url=URL, **extra):
  return {"id": fid, "name": name, "mimetype": mimetype, "size": len(PNG),
          "url_private_download": url, **extra}


class ImageApi(FakeApi):
  """Also serves Slack's private files and Möbius's chat uploads."""

  def __init__(self, *, download_denied=False):
    super().__init__()
    self.downloads = []   # vault paths fetched
    self.uploads = []     # (chat_id, [names])
    self.download_denied = download_denied

  def json(self, method, path, body=None):
    if path == "/api/app-chats":
      created = super().json(method, path, body)
      self.chats[created["id"]] = {"running": False, "messages": []}
      return created
    if path.endswith("/messages"):
      self.chats[path.split("/")[3]]["running"] = True
    return super().json(method, path, body)

  def slack(self, method, params=None, **kw):
    if method == "files.info":
      self.calls.append((method, params))
      return {"ok": True, "file": {"url_private_download": URL}}
    return super().slack(method, params, **kw)

  def slack_file(self, path):
    self.downloads.append(path)
    if self.download_denied:
      raise bridge.VaultDenied("the owner hasn't allowed the bot token to download Slack files yet")
    return "image/png", PNG

  def upload_to_chat(self, chat_id, images):
    self.uploads.append((chat_id, [i["name"] for i in images]))
    return [{"name": i["name"], "size": len(i["data"]), "mime_type": i["mime_type"],
             "path": f"/data/chats/{chat_id}/uploads/{i['name']}"} for i in images]

  def sent(self):
    return [(p, b) for m, p, b in self.mobius if p.endswith("/messages") or p == "/api/app-chats/start"]


def make(tmp_path, **kw):
  api = ImageApi(**kw)
  b = bridge.Bridge(api, bridge.State(tmp_path / "s.json"), origin="https://m.example")
  b.bot_user = BOT
  return api, b


def dm(api, b, *, text="what is this?", files=(image(),), ts="1.0", thread_ts=None, answer=True):
  async def flow():
    event = dict(type="message", channel_type="im", user="UANA", text=text, ts=ts,
                 channel="DANA", subtype="file_share", files=list(files))
    if thread_ts:
      event["thread_ts"] = thread_ts
    await b.on_event(ev(**event))
    if answer:
      chat_id = next(iter(b.state.threads.values()))["chat_id"]
      api.answer(chat_id, "A cat.", mid=f"a-{ts}")
    await settle(b)
  asyncio.run(flow())


def test_slack_events_carry_their_files():
  msg = core.parse_event(ev(type="message", channel_type="im", user="UANA", text="",
                            ts="1.0", channel="DANA", subtype="file_share",
                            files=[image(), {"id": "F2", "name": "notes.pdf", "mimetype": "application/pdf"}]),
                         BOT)
  assert [f["id"] for f in msg.files] == ["F1", "F2"]
  assert msg.files[0] == {"id": "F1", "name": "shot.png", "mimetype": "image/png",
                          "size": len(PNG), "url": URL}


def test_only_images_within_the_limits_are_fetched_and_the_rest_are_named():
  files = [image(fid=f"F{i}", name=f"{i}.png") for i in range(6)]
  files += [{"id": "FP", "name": "notes.pdf", "mimetype": "application/pdf", "size": 9},
            {"id": "FB", "name": "huge.jpg", "mimetype": "image/jpeg", "size": core.MAX_IMAGE_BYTES + 1}]
  chosen, skipped = core.images_to_fetch(files)
  assert [c["name"] for c in chosen] == ["0.png", "1.png", "2.png", "3.png", "4.png"]
  assert skipped == ["5.png (only 5 images a message)", "notes.pdf (only images are passed on)",
                     "huge.jpg (over 20 MB)"]


def test_the_bot_token_only_goes_to_slacks_private_file_host():
  assert core.slack_file_path(URL) == "/files-pri/T1-F1/download/shot.png"
  assert core.slack_file_path(URL + "?origin_team=T1") == "/files-pri/T1-F1/download/shot.png?origin_team=T1"
  for bad in ("http://files.slack.com/files-pri/x", "https://files.slack.com.evil.io/files-pri/x",
              "https://evil.io/files-pri/x", "https://files.slack.com/api/x",
              "https://u@files.slack.com/files-pri/x", "https://files.slack.com:8443/files-pri/x", ""):
    assert core.slack_file_path(bad) is None, bad


def test_an_image_in_a_new_thread_is_attached_to_its_first_turn(tmp_path):
  api, b = make(tmp_path)
  dm(api, b)
  assert api.downloads == ["/files-pri/T1-F1/download/shot.png"]
  # No one-shot start: the chat is created empty, then the first turn carries the file.
  assert not [p for p, _ in api.sent() if p == "/api/app-chats/start"]
  [(path, body)] = api.sent()
  chat_id = path.split("/")[3]
  assert api.uploads == [(chat_id, ["shot.png"])]
  assert body["attachments"] == [{"name": "shot.png", "size": len(PNG), "mime_type": "image/png"}]
  assert body["content"].index("what is this?") < body["content"].index("They attached an image")
  created = [b_ for m, p, b_ in api.mobius if p == "/api/app-chats"][0]
  assert created["title"] == "Slack: what is this?" and "content" not in created
  assert b.state.threads[next(iter(b.state.threads))]["chat_id"] == chat_id
  assert [p["blocks"][0]["text"] for p in api.posts()] == ["A cat."]


def test_a_limited_new_thread_with_an_image_stays_confined(tmp_path):
  api, b = make(tmp_path)
  api.access = {"allowed": [{"id": "UANA", "name": "Ana", "level": core.LIMITED}], "blocked": []}
  dm(api, b)
  created = [b_ for m, p, b_ in api.mobius if p == "/api/app-chats"][0]
  assert created["agent_access"] == core.LIMITED_ACCESS
  assert len(api.uploads) == 1


def test_an_older_moebius_gets_no_limited_turn_even_with_an_image(tmp_path):
  api, b = make(tmp_path)
  api.old_moebius = True
  api.access = {"allowed": [{"id": "UANA", "name": "Ana", "level": core.LIMITED}], "blocked": []}
  dm(api, b, answer=False)
  assert api.sent() == [] and api.uploads == []
  assert api.posts()[-1]["text"] == core.fallback_text(bridge.LIMIT_UNAVAILABLE)


def test_an_image_in_a_follow_up_is_attached_to_that_message(tmp_path):
  api, b = make(tmp_path)
  dm(api, b, text="hello", files=())
  dm(api, b, text="and this one?", ts="2.0", thread_ts="1.0")
  first, second = api.sent()
  assert first[0] == "/api/app-chats/start" and "attachments" not in first[1]
  assert second[0].endswith("/messages")
  assert second[1]["attachments"][0]["name"] == "shot.png"
  assert "and this one?" in second[1]["content"]


def test_an_image_slack_wont_hand_over_is_named_and_the_text_still_goes(tmp_path):
  api, b = make(tmp_path, download_denied=True)
  dm(api, b)
  [(path, body)] = api.sent()
  assert path == "/api/app-chats/start" and api.uploads == []
  assert "shot.png (couldn't download it: the owner hasn't allowed" in body["content"]
  assert "They attached" not in body["content"]
  assert b.state.data["activity"][-1]["outcome"] == "image not passed on"


def test_a_file_sent_without_an_address_is_looked_up_first(tmp_path):
  api, b = make(tmp_path)
  dm(api, b, files=(image(url="", file_access="check_file_info"),))
  assert ("files.info", {"file": "F1"}) in api.calls
  assert api.downloads == ["/files-pri/T1-F1/download/shot.png"]


def test_a_failed_upload_still_sends_the_text_and_says_so(tmp_path):
  api, b = make(tmp_path)

  def refuse(chat_id, images):
    raise RuntimeError("POST uploads -> 413")
  api.upload_to_chat = refuse
  dm(api, b)
  [(path, body)] = api.sent()
  assert "attachments" not in body
  assert "shot.png (Möbius couldn't save it)" in body["content"]


def test_an_image_alone_is_enough_to_start_a_chat(tmp_path):
  api, b = make(tmp_path)
  dm(api, b, text="")
  created = [b_ for m, p, b_ in api.mobius if p == "/api/app-chats"][0]
  assert created["title"] == "Slack: image"
  [(_, body)] = api.sent()
  assert "(no text)" in body["content"] and body["attachments"]


def test_upload_to_chat_sends_one_multipart_request_through_the_chat_session(monkeypatch):
  api = bridge.Mobius("http://m", "app-token", "7")
  monkeypatch.setattr(api, "_session", lambda chat_id: ("session", "inst"))
  seen = {}

  def request(method, path, body=None, raw=None, content_type="", timeout=30, bearer=None, headers=None):
    seen.update(method=method, path=path, raw=raw, ctype=content_type, bearer=bearer, headers=headers)
    return 200, {}, b'[{"name": "shot.png", "size": 40, "mime_type": "image/png"}]'
  monkeypatch.setattr(api, "request", request)
  saved = api.upload_to_chat("c1", [{"name": 'sh"ot.png', "mime_type": "image/png", "data": PNG}])
  assert saved[0]["name"] == "shot.png"
  assert seen["path"] == "/api/chats/c1/uploads" and seen["bearer"] == "session"
  assert seen["headers"] == {"X-Mobius-Embed-Instance": "inst"}
  assert seen["ctype"].startswith("multipart/form-data; boundary=")
  assert b'name="files"; filename="sh_ot.png"' in seen["raw"] and PNG in seen["raw"]


def test_slack_file_refuses_anything_but_an_image(monkeypatch):
  api = bridge.Mobius("http://m", "app-token", "7")
  answers = iter([
    (200, {"Content-Type": "image/png"}, PNG),
    (200, {"Content-Type": "text/html; charset=utf-8"}, b"<html>sign in</html>"),
    (403, {"X-Vault-Denied": "1"}, b"{}"),
  ])
  paths = []

  def request(method, path, **kw):
    paths.append(path)
    return next(answers)
  monkeypatch.setattr(api, "request", request)
  assert api.slack_file("/files-pri/a") == ("image/png", PNG)
  assert paths == ["/api/keys/use/slack-bot-token/files.slack.com/files-pri/a"]
  try:
    api.slack_file("/files-pri/a")
    raise AssertionError("an HTML page was taken for an image")
  except bridge.SlackError as exc:
    assert "files:read" in str(exc)
  try:
    api.slack_file("/files-pri/a")
    raise AssertionError("a vault refusal was ignored")
  except bridge.VaultDenied:
    pass
