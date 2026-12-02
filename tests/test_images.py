"""Images and documents people send the bot reach the agent as files attached to their message.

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
PDF = b"%PDF-1.7\n" + b"0" * 32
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

  files_info = None   # what files.info answers: a Slack file object, by id

  def slack(self, method, params=None, **kw):
    if method == "files.info":
      self.calls.append((method, params))
      return {"ok": True, "file": (self.files_info or {})[params["file"]]}
    return super().slack(method, params, **kw)

  def slack_file(self, path, mimetype):
    self.downloads.append(path)
    if self.download_denied:
      raise bridge.VaultDenied("the owner hasn't allowed the bot token to download Slack files yet")
    return (mimetype if mimetype in core.DOCUMENT_TYPES else "image/png"), PNG

  def upload_to_chat(self, chat_id, image):
    self.uploads.append((chat_id, image["name"]))
    return {"name": image["name"], "size": len(image["data"]), "mime_type": image["mime_type"],
            "path": f"/data/chats/{chat_id}/uploads/{image['name']}"}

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


def test_images_and_documents_within_the_limits_are_fetched_and_the_rest_are_named():
  files = [image(fid=f"F{i}", name=f"{i}.png") for i in range(6)]
  files += [{"id": "FP", "name": "notes.pdf", "mimetype": "application/pdf", "size": 9},
            {"id": "FZ", "name": "build.zip", "mimetype": "application/zip", "size": 9},
            {"id": "FB", "name": "huge.jpg", "mimetype": "image/jpeg", "size": core.MAX_INCOMING_BYTES + 1}]
  chosen, skipped = core.files_to_fetch(files)
  assert [c["name"] for c in chosen] == ["0.png", "1.png", "2.png", "3.png", "4.png", "notes.pdf"]
  assert skipped == ["5.png (only 5 images a message)", "build.zip (this kind of file isn't passed on)",
                     "huge.jpg (over 20 MB)"]


def test_at_most_ten_files_a_message_are_passed_on():
  files = [{"id": f"F{i}", "name": f"{i}.csv", "mimetype": "text/csv", "size": 9} for i in range(11)]
  chosen, skipped = core.files_to_fetch(files)
  assert len(chosen) == 10 and skipped == ["10.csv (only 10 files a message)"]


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
  assert api.uploads == [(chat_id, "shot.png")]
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
  # Confinement is settled before anything is downloaded.
  assert api.sent() == [] and api.uploads == [] and api.downloads == []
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
  assert path.endswith("/messages") and api.uploads == [] and "attachments" not in body
  assert "shot.png (couldn't download it: the owner hasn't allowed" in body["content"]
  assert "They attached" not in body["content"]
  assert b.state.data["activity"][-1]["outcome"] == "file not passed on"


# What Slack documents for a Slack Connect file in a file_share event: an id
# and nothing to choose by (no name, type, size or address).
CHECK_FILE_INFO = {"id": "F1", "mode": "hosted", "file_access": "check_file_info",
                   "created": 1700000000, "timestamp": 1700000000, "user": "UANA"}


def test_a_slack_connect_file_is_looked_up_before_it_is_chosen(tmp_path):
  api, b = make(tmp_path)
  api.files_info = {"F1": image()}
  dm(api, b, files=(CHECK_FILE_INFO,))
  assert ("files.info", {"file": "F1"}) in api.calls
  assert api.downloads == ["/files-pri/T1-F1/download/shot.png"]
  [(_, body)] = api.sent()
  assert body["attachments"][0]["name"] == "shot.png"


def test_a_slack_connect_file_gets_the_limits_of_what_it_really_is(tmp_path):
  api, b = make(tmp_path)
  api.files_info = {"F1": {"id": "F1", "name": "build.zip", "mimetype": "application/zip", "size": 9},
                    "F2": image(fid="F2", name="huge.jpg", mimetype="image/jpeg",
                                size=core.MAX_INCOMING_BYTES + 1)}
  dm(api, b, files=(CHECK_FILE_INFO, {**CHECK_FILE_INFO, "id": "F2"}))
  assert api.downloads == []
  [(_, body)] = api.sent()
  assert "build.zip (this kind of file isn't passed on)" in body["content"]
  assert "huge.jpg (over 20 MB)" in body["content"]


def test_a_failed_lookup_is_named_and_the_text_still_goes(tmp_path):
  api, b = make(tmp_path)
  api.files_info = {}   # files.info breaks (KeyError here)
  dm(api, b, files=(CHECK_FILE_INFO,))
  [(path, body)] = api.sent()
  assert path == "/api/app-chats/start"
  assert "file (couldn't look it up:" in body["content"]


def test_a_broken_download_is_named_and_the_text_still_goes(tmp_path):
  import http.client
  api, b = make(tmp_path)

  def truncated(path, mimetype):
    raise http.client.IncompleteRead(b"partial", 1000)  # not an OSError
  api.slack_file = truncated
  dm(api, b)
  [(path, body)] = api.sent()
  assert path.endswith("/messages") and "attachments" not in body
  assert "what is this?" in body["content"]
  assert "shot.png (couldn't download it: IncompleteRead" in body["content"]
  assert b.state.threads


def test_each_image_is_uploaded_on_its_own(tmp_path):
  # Möbius refuses request bodies over 64 MiB; five 20 MB images in one would be.
  api, b = make(tmp_path)
  dm(api, b, files=(image(fid="F1", name="a.png"), image(fid="F2", name="b.png")))
  assert [name for _, name in api.uploads] == ["a.png", "b.png"]
  [(_, body)] = api.sent()
  assert [a["name"] for a in body["attachments"]] == ["a.png", "b.png"]
  assert "They attached 2 images" in body["content"]


def test_a_failed_upload_still_sends_the_text_and_says_so(tmp_path):
  api, b = make(tmp_path)

  def refuse(chat_id, image):
    if image["name"] == "b.png":
      raise RuntimeError("POST uploads -> 413")
    return {"name": image["name"], "size": len(image["data"]), "mime_type": image["mime_type"]}
  api.upload_to_chat = refuse
  dm(api, b, files=(image(fid="F1", name="a.png"), image(fid="F2", name="b.png")))
  [(path, body)] = api.sent()
  assert [a["name"] for a in body["attachments"]] == ["a.png"]
  assert "b.png (Möbius couldn't save it)" in body["content"]


def test_an_image_alone_is_enough_to_start_a_chat(tmp_path):
  api, b = make(tmp_path)
  dm(api, b, text="")
  created = [b_ for m, p, b_ in api.mobius if p == "/api/app-chats"][0]
  assert created["title"] == "Slack: image"
  [(_, body)] = api.sent()
  assert "(no text)" in body["content"] and body["attachments"]


def test_upload_to_chat_sends_one_image_through_the_chat_session(monkeypatch):
  api = bridge.Mobius("http://m", "app-token", "7")
  monkeypatch.setattr(api, "_session", lambda chat_id: ("session", "inst"))
  seen = {}

  def request(method, path, body=None, raw=None, content_type="", timeout=30, bearer=None, headers=None):
    seen.update(method=method, path=path, raw=raw, ctype=content_type, bearer=bearer, headers=headers)
    return 200, {}, b'[{"name": "shot.png", "size": 40, "mime_type": "image/png"}]'
  monkeypatch.setattr(api, "request", request)
  saved = api.upload_to_chat("c1", {"name": 'sh"ot.png', "mime_type": "image/png", "data": PNG})
  assert saved["name"] == "shot.png"
  assert seen["path"] == "/api/chats/c1/uploads" and seen["bearer"] == "session"
  assert seen["headers"] == {"X-Mobius-Embed-Instance": "inst"}
  assert seen["ctype"].startswith("multipart/form-data; boundary=")
  assert seen["raw"].count(b"Content-Disposition") == 1 and seen["raw"].endswith(b"--\r\n")
  assert b'name="files"; filename="sh_ot.png"' in seen["raw"] and PNG in seen["raw"]


def test_slack_file_refuses_anything_but_the_file_slack_described(monkeypatch):
  api = bridge.Mobius("http://m", "app-token", "7")
  answers = iter([
    (200, {"Content-Type": "image/png"}, PNG),
    (200, {"Content-Type": "text/html; charset=utf-8"}, b"<html>sign in</html>"),
    (403, {"X-Vault-Denied": "1"}, b"{}"),
    (302, {"X-Vault-Location": "https://slack.com/signin"}, b""),
    (200, {"Content-Type": "application/octet-stream"}, PDF),
    (200, {"Content-Type": "text/plain"}, b"<!DOCTYPE html><title>sign in</title>"),
  ])
  paths = []

  def request(method, path, **kw):
    paths.append(path)
    return next(answers)
  monkeypatch.setattr(api, "request", request)
  assert api.slack_file("/files-pri/a", "image/png") == ("image/png", PNG)
  assert paths == ["/api/keys/use/slack-bot-token/files.slack.com/files-pri/a"]
  try:
    api.slack_file("/files-pri/a", "image/png")
    raise AssertionError("an HTML page was taken for an image")
  except bridge.SlackError as exc:
    assert "files:read" in str(exc)
  try:
    api.slack_file("/files-pri/a", "image/png")
    raise AssertionError("a vault refusal was ignored")
  except bridge.VaultDenied:
    pass
  try:
    api.slack_file("/files-pri/a", "image/png")
    raise AssertionError("a redirect was taken for the file")
  except bridge.SlackError as exc:
    assert "files:read" in str(exc)
  # A document keeps the type Slack described, however its download is served.
  assert api.slack_file("/files-pri/a", "application/pdf") == ("application/pdf", PDF)
  try:
    api.slack_file("/files-pri/a", "text/csv")
    raise AssertionError("a sign-in page was taken for a CSV")
  except bridge.SlackError as exc:
    assert "files:read" in str(exc)


def test_a_download_must_be_the_kind_of_file_slack_described():
  xlsx = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
  assert core.download_is(xlsx, "application/octet-stream", b"PK\x03\x04rest")
  assert not core.download_is(xlsx, "application/octet-stream", b"not a zip")
  assert core.download_is("application/pdf", "application/pdf", PDF)
  assert not core.download_is("application/pdf", "application/pdf", b"<html>sign in</html>")
  assert core.download_is("text/csv", "text/csv", b"a,b\n1,2\n")
  assert not core.download_is("text/csv", "text/html", b"a,b\n1,2\n")
  assert not core.download_is("text/csv", "text/csv", b"  <HTML><body>sign in")
  assert not core.download_is("application/zip", "application/zip", b"PK\x03\x04")
  assert not core.download_is("image/png", "text/html", PNG)


def document(fid="FD", name="report.pdf", mimetype="application/pdf"):
  return {"id": fid, "name": name, "mimetype": mimetype, "size": len(PDF),
          "url_private_download": f"https://files.slack.com/files-pri/T1-{fid}/download/{name}"}


def test_a_document_is_attached_and_the_agent_is_told_where_to_open_it(tmp_path):
  api, b = make(tmp_path)
  dm(api, b, text="summarise this", files=(document(),))
  assert api.downloads == ["/files-pri/T1-FD/download/report.pdf"]
  [(path, body)] = api.sent()
  assert body["attachments"] == [{"name": "report.pdf", "size": len(PNG), "mime_type": "application/pdf"}]
  assert "They attached a document in Slack; it is attached" in body["content"]
  assert "from its path in the file list" in body["content"]


def test_images_and_documents_together_are_both_named(tmp_path):
  api, b = make(tmp_path)
  dm(api, b, files=(image(), document(), document(fid="FX", name="q4.xlsx",
                    mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")))
  [(_, body)] = api.sent()
  assert [a["name"] for a in body["attachments"]] == ["shot.png", "report.pdf", "q4.xlsx"]
  assert "They attached an image and 2 documents in Slack; they are attached" in body["content"]


def test_a_document_alone_starts_a_chat_titled_as_a_file(tmp_path):
  api, b = make(tmp_path)
  dm(api, b, text="", files=(document(),))
  created = [b_ for m, p, b_ in api.mobius if p == "/api/app-chats"][0]
  assert created["title"] == "Slack: file"


def test_a_limited_chat_gets_documents_too(tmp_path):
  api, b = make(tmp_path)
  api.access = {"allowed": [{"id": "UANA", "name": "Ana", "level": core.LIMITED}], "blocked": []}
  dm(api, b, files=(document(),))
  created = [b_ for m, p, b_ in api.mobius if p == "/api/app-chats"][0]
  assert created["agent_access"] == core.LIMITED_ACCESS
  assert [name for _, name in api.uploads] == ["report.pdf"]
