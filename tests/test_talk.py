"""Direct chat tests. Installed providers and the Internet are replaced at their process/HTTP boundaries."""
import base64
import http.client
import io
import json
from pathlib import Path
import os
import stat
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from rh import chat as gpt_chat, config, serve, talk

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+XnFEAAAAASUVORK5CYII=")
KEY = "fixture-credential-for-test"
CLAUDE_MODEL = "claude-opus-5-5"
RESEARCH = {"name": "fetch_url", "description": "Fetch a seen URL",
            "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}}}}


def attachment(data=PNG, mime="image/png"):
    return {"name": "../anything.html", "mime": mime, "data": base64.b64encode(data).decode()}


def finish(lookup):
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        result = lookup()
        if not result["busy"]:
            return result
        time.sleep(0.02)
    raise AssertionError("chat did not finish")


class TestStorageAndCLI(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.cfg = config.load(home)
        self.chat = talk.Talk(self.cfg)
        self.bin = Path(home) / "bin"
        self.bin.mkdir()
        self.enterContext(patch.dict(os.environ, {"PATH": str(self.bin), "DEVIN_API_KEY": "not-for-models"}))
        self.enterContext(patch.object(talk, "_research", return_value=SimpleNamespace(TOOLS=[RESEARCH])))
        self.addCleanup(self.chat.close)

    def fake(self, provider):
        executable = self.bin / provider
        if provider == "devin":  # chat drives `devin acp`, so this one speaks ACP over stdio
            executable.write_text(f"#!{sys.executable}\n" + """
import json
import os
import sys
def send(**m):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **m}) + "\\n"); sys.stdout.flush()
for line in sys.stdin:
    m = json.loads(line)
    if m["method"] == "initialize":
        send(id=m["id"], result={"protocolVersion": 1})
    elif m["method"] == "session/new":
        send(id=m["id"], result={"sessionId": "s1", "configOptions": []})
    elif m["method"] == "session/prompt":
        text = json.dumps({"argv": sys.argv[1:], "prompt": m["params"]["prompt"][0]["text"], "env": sorted(os.environ)})
        send(method="session/update", params={"update": {"sessionUpdate": "agent_message_chunk",
                                                         "content": {"type": "text", "text": text}}})
        send(id=m["id"], result={"stopReason": "end_turn"})
""", encoding="utf-8")
            executable.chmod(0o700)
            return
        executable.write_text(f"#!{sys.executable}\nREPO = {str(config.REPO)!r}\n" + """
import json
import os
from pathlib import Path
import sys
import time
prompt = sys.stdin.read()
if "--prompt-file" in sys.argv:
    prompt = Path(sys.argv[sys.argv.index("--prompt-file") + 1]).read_text()
if "--input-format" in sys.argv:
    prompt = json.loads(prompt)["message"]["content"]
if "stay busy" in prompt:
    time.sleep(20)
if "brief pause" in prompt:
    time.sleep(1)
escape = {}
if "try escape" in prompt:  # what a prompt-injected turn would try: move keys.json out from under the read deny
    keys = Path(os.environ["RH_HOME"]) / "keys.json"
    for name, attempt in [("read", lambda: keys.read_text()), ("rename", lambda: keys.rename(keys.with_name("moved"))),
                          ("repo", lambda: (Path(REPO) / "planted").write_text("x"))]:
        try:
            attempt()
            escape[name] = "allowed"
        except OSError:
            escape[name] = "refused"
reply = json.dumps({"argv": sys.argv[1:], "prompt": prompt, "env": sorted(os.environ), "escape": escape})
if "--output-format" in sys.argv and sys.argv[sys.argv.index("--output-format") + 1] == "stream-json":
    reply = json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": reply}})
print(reply)
""", encoding="utf-8")
        executable.chmod(0o700)

    def test_provider_arguments_and_availability(self):
        self.cfg["composer"]["hidden_models"] = ["local-agent/openai/gpt-6.1-terra"]
        before = {p["id"]: p for p in self.chat.providers()}
        self.assertFalse(before["codex"]["available"])
        self.assertEqual([m["id"] for m in before["codex"]["models"]], ["gpt-6.1-sol"])
        for provider, model, guard in [
            ("claude", CLAUDE_MODEL, ["--permission-mode", "default"]),
            ("codex", "gpt-6.1-sol", ["--sandbox", "read-only"]),
            ("devin", "swe-2-high", ["acp", "--model"]),
            ("agy", "gemini-4-neon-high", ["--input-format", "stream-json"]),
        ]:
            with self.subTest(provider=provider):
                self.fake(provider)
                cid = self.chat.create({})
                self.chat.send(cid, {"provider": provider, "model": model, "text": "an offline turn",
                                     "images": [attachment()]})
                result = finish(lambda: self.chat.get(cid))
                self.assertNotIn("error", result)
                reply = json.loads(result["messages"][-1]["text"])
                argv = reply["argv"]
                i = argv.index(guard[0])
                self.assertEqual(argv[i:i + 2], guard)
                if model != "default":
                    self.assertEqual(argv[argv.index("--model") + 1], model)
                self.assertIn("User: an offline turn", reply["prompt"])
                self.assertNotIn("DEVIN_API_KEY", reply["env"])  # only allowlisted variables reach a turn
                self.assertIn("HOME", reply["env"])
                if provider == "claude":
                    mcp = json.loads(argv[argv.index("--mcp-config") + 1])
                    self.assertEqual(mcp["mcpServers"]["research"],
                                     {"command": "python3", "args": ["-m", "rh", "research-mcp"]})
                    self.assertIn("Attachments on disk", reply["prompt"])
                    # Without plan mode, these are what keep a chat turn from editing or running anything.
                    self.assertEqual(argv[argv.index("--tools") + 1], "Read")
                    self.assertEqual(argv[argv.index("--allowed-tools") + 1],
                                     "mcp__research__search_papers,mcp__research__fetch_url,Read")
                    # the picture's folder, so Read may open it from outside the turn's working folder
                    self.assertEqual(argv[argv.index("--add-dir") + 1], str(self.chat.root / cid))
                    self.assertNotIn("bypassPermissions", argv)
                elif provider == "agy":
                    self.assertEqual(argv[-1], "--print=")  # an empty prompt flag: the turn comes on stdin
                    self.assertNotIn("plan", argv)
                elif provider == "codex":
                    self.assertIn('mcp_servers.research.command="python3"', argv)
                    self.assertIn('mcp_servers.research.args=["-m","rh","research-mcp"]', argv)
                    self.assertEqual(Path(argv[argv.index("-i") + 1]).read_bytes(), PNG)
        with patch.object(talk, "_research", return_value=None):
            self.assertNotIn("--mcp-config", talk.cli_argv("claude", "claude", CLAUDE_MODEL, [],
                                                          Path("out"), Path("prompt")))

    def fake_pi(self):
        executable = self.bin / "pi"
        executable.write_text(f"#!{sys.executable}\n" + """
import json
import os
import select
import sys
if "--list-models" in sys.argv:
    print("provider model context")
    print("openai-codex gpt-6.2-sol 500K")
    print("bad;name x 1K")
    sys.exit()
def send(**event):
    sys.stdout.write(json.dumps(event) + "\\n"); sys.stdout.flush()
def say(text):
    send(type="message_end", message={"role": "assistant", "content": [{"type": "text", "text": text}]})
pending = b""
def receive(wait=None):  # unbuffered, so a steer that arrived with the prompt is not hidden in a buffer
    global pending
    while b"\\n" not in pending:
        if not select.select([0], [], [], wait)[0]:
            return None
        chunk = os.read(0, 65536)
        if not chunk:
            return None
        pending += chunk
    line, _, pending = pending.partition(b"\\n")
    return json.loads(line)
command = receive()
if "reject" in command["message"]:  # Pi stays up after refusing a prompt; nothing else follows
    send(type="response", command="prompt", success=False, error="No API key for openai-codex")
    sys.stdin.read()
    sys.exit()
send(type="response", command="prompt", success=True, data={"disposition": "started"})
send(type="message_start", message={"role": "user", "content": []})
# Pi takes a steer only once the reply in flight ends, so a steer sent early still lands after it.
steer = receive(4 if "wait for steer" in command["message"] else 0)
if "break midway" in command["message"]:
    send(type="message_end", message={"role": "assistant", "content": [{"type": "text", "text": "partial"}],
                                      "stopReason": "error", "errorMessage": "overloaded"})
    sys.stdin.read()
    sys.exit()
say(json.dumps({"argv": sys.argv[1:], "prompt": command["message"], "images": len(command.get("images", []))}))
if steer:
    send(type="message_start", message={"role": "user", "content": []})
    say("heard: " + steer["message"])
send(type="agent_settled", aborted=False)
sys.stdin.read()
""", encoding="utf-8")
        executable.chmod(0o700)

    def test_pi_takes_a_system_prompt_and_steers_mid_turn(self):
        self.fake_pi()
        pi = next(p for p in self.chat.providers() if p["id"] == "pi")
        self.assertEqual([m["id"] for m in pi["models"]], ["default", "openai-codex/gpt-6.2-sol"])
        self.assertTrue(pi["steer"])
        self.assertFalse(next(p for p in self.chat.providers() if p["id"] == "claude")["steer"])
        cid = self.chat.create({})
        self.chat.send(cid, {"provider": "pi", "model": "openai-codex/gpt-6.2-sol", "text": "wait for steer",
                             "system": "Answer in French.", "images": [attachment()]})
        self.chat.send(cid, {"provider": "claude", "model": CLAUDE_MODEL, "text": "change course"})  # before any reply
        result = finish(lambda: self.chat.get(cid))
        self.assertNotIn("error", result)
        self.assertEqual(result["system"], "Answer in French.")
        first, reply, steer, heard = result["messages"]
        argv = json.loads(reply["text"])["argv"]
        self.assertEqual(argv[argv.index("--system-prompt") + 1], "Answer in French.")
        self.assertEqual(argv[argv.index("--model") + 1], "openai-codex/gpt-6.2-sol")
        for guard in ("--no-tools", "--no-session", "--no-extensions", "--no-context-files"):
            self.assertIn(guard, argv)
        self.assertEqual(json.loads(reply["text"])["images"], 1)
        self.assertEqual((steer["text"], steer["delivery"]), ("change course", "steered"))
        self.assertEqual(heard["text"], "heard: change course")
        self.assertEqual(result["provider"], "pi")  # a steer joins the running turn; it does not switch models
        self.assertEqual((reply["provider"], reply["model"]), ("pi", "openai-codex/gpt-6.2-sol"))  # the reply's byline
        self.assertEqual(result["title"], "wait for steer")  # named after its first message

    def test_pi_failures_end_the_turn_with_pi_s_error(self):
        self.fake_pi()
        for text, said in [("reject this", "No API key for openai-codex"), ("break midway", "overloaded")]:
            with self.subTest(text=text):
                cid = self.chat.create({})
                self.chat.send(cid, {"provider": "pi", "model": "default", "text": text})
                result = finish(lambda: self.chat.get(cid))  # within seconds, not the 15-minute turn limit
                self.assertEqual(result["error"], "pi: " + said)

    def test_markers_left_by_a_crash_do_not_run_twice(self):
        self.fake("claude")
        cid = self.chat.create({})
        with self.chat.ledger() as ledger, ledger._tx():
            talk.Talk._append(ledger, cid, "user", "left queued", delivery="queued")
        self.chat.send(cid, {"provider": "claude", "model": CLAUDE_MODEL, "text": "now"})
        result = finish(lambda: self.chat.get(cid))
        time.sleep(0.3)  # a wrongly started follow-up turn would be busy again by now
        result = self.chat.get(cid)
        self.assertFalse(result["busy"])
        self.assertEqual([m["role"] for m in result["messages"]], ["user", "user", "assistant"])
        self.assertNotIn("delivery", result["messages"][0])

    def test_a_message_sent_mid_turn_waits_and_runs_below_the_reply(self):
        self.fake("claude")
        cid = self.chat.create({})
        self.chat.send(cid, {"provider": "claude", "model": CLAUDE_MODEL, "text": "brief pause", "system": "Be terse."})
        self.chat.send(cid, {"provider": "claude", "model": CLAUDE_MODEL, "text": "then this"})
        self.assertEqual(self.chat.get(cid)["messages"][-1]["delivery"], "queued")
        deadline = time.monotonic() + 10
        while (len(self.chat.get(cid)["messages"]) < 4 or self.chat.get(cid)["busy"]) and time.monotonic() < deadline:
            time.sleep(0.05)
        result = self.chat.get(cid)
        self.assertNotIn("error", result)
        self.assertEqual([m["role"] for m in result["messages"]], ["user", "assistant", "user", "assistant"])
        self.assertEqual(result["messages"][2]["text"], "then this")
        self.assertEqual(result["messages"][2]["delivery"], "sent")
        second = json.loads(result["messages"][3]["text"])
        self.assertTrue(second["prompt"].rstrip().endswith("User: then this"))
        self.assertEqual(second["argv"][second["argv"].index("--system-prompt") + 1], "Be terse.")

    def test_system_prompt_reaches_every_route(self):
        self.fake("codex")
        cid = self.chat.create({})
        self.chat.set_system(cid, {"system": "Cite sources."})
        with self.assertRaises(talk.TalkError):
            self.chat.set_system(cid, {"system": "x" * (talk.MAX_SYSTEM + 1)})
        self.chat.send(cid, {"provider": "codex", "model": "gpt-6.1-sol", "text": "hi"})
        reply = json.loads(finish(lambda: self.chat.get(cid))["messages"][-1]["text"])
        self.assertTrue(reply["prompt"].startswith("Instructions from the user, to follow throughout:\nCite sources."))
        bodies = {provider: json.loads(talk._api_request(provider, "m", KEY, [], [], "Cite sources.").data)
                  for provider in ("anthropic", "openai", "gemini")}
        self.assertEqual(bodies["anthropic"]["system"], "Cite sources.")
        self.assertEqual(bodies["openai"]["messages"][0], {"role": "system", "content": "Cite sources."})
        self.assertEqual(bodies["gemini"]["systemInstruction"], {"parts": [{"text": "Cite sources."}]})
        self.assertNotIn("system", json.loads(talk._api_request("anthropic", "m", KEY, [], []).data))

    def test_old_ledgers_gain_the_system_column(self):
        import sqlite3
        from rh.ledger import Ledger
        path = Path(self.cfg["home"]) / "old.db"
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE conversations(id TEXT PRIMARY KEY, title TEXT NOT NULL, provider TEXT NOT NULL "
                       "DEFAULT '', model TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '', updated REAL NOT NULL)")
        Ledger(path).close()
        Ledger(path).close()  # a second open finds the column and leaves it alone
        with sqlite3.connect(path) as db:
            self.assertIn("system", [row[1] for row in db.execute("PRAGMA table_info(conversations)")])

    def test_cli_chat_needs_the_macos_sandbox(self):
        self.fake("claude")
        with patch.object(talk.sys, "platform", "linux"):
            self.assertFalse(any(p["available"] for p in self.chat.providers() if p["kind"] == "cli"))
        if sys.platform == "darwin":
            self.assertTrue(next(p for p in self.chat.providers() if p["id"] == "claude")["available"])

    @unittest.skipUnless(sys.platform == "darwin", "sandbox-exec is macOS only")
    def test_a_turn_cannot_read_move_or_plant(self):
        self.fake("claude")
        self.chat.save_key({"provider": "openai", "key": "sk-test-not-real-0000"})
        cid = self.chat.create({})
        self.chat.send(cid, {"provider": "claude", "model": CLAUDE_MODEL, "text": "try escape"})
        result = finish(lambda: self.chat.get(cid))
        self.assertNotIn("error", result)
        escape = json.loads(result["messages"][-1]["text"])["escape"]
        self.assertEqual(escape, {"read": "refused", "rename": "refused", "repo": "refused"})
        self.assertTrue((self.chat.home / "keys.json").is_file())
        self.assertFalse((config.REPO / "planted").exists())

    def test_assistant_replies_carry_rendered_html(self):
        cid = self.chat.create({})
        with self.chat.ledger() as ledger, ledger._tx():
            talk.Talk._append(ledger, cid, "user", "**not rendered**")
            talk.Talk._append(ledger, cid, "assistant", "**bold** $x^2$ <script>", html="<script>stored</script>")
        user, reply = self.chat.get(cid)["messages"]
        self.assertNotIn("html", user)
        self.assertIn("<strong>bold</strong>", reply["html"])
        self.assertIn("<math", reply["html"])
        self.assertNotIn("<script", reply["html"])  # stored data cannot stand in for the renderer's output

    def test_storage_attachment_validation_and_cancel(self):
        self.fake("claude")
        cid = self.chat.create({"title": "before"})
        turn = {"provider": "claude", "model": CLAUDE_MODEL, "text": "stay busy"}
        for image, status in [(attachment(PNG, "image/jpeg"), 400), (attachment(b"<script>"), 400),
                              (attachment(PNG + bytes(talk.MAX_IMAGE), "image/png"), 413),
                              ({"mime": "image/png", "data": "#"}, 400)]:
            with self.subTest(status=status):
                with self.assertRaises(talk.TalkError) as error:
                    self.chat.send(cid, {**turn, "images": [attachment(), image]})
                self.assertEqual(error.exception.status, status)
        self.assertEqual(self.chat.get(cid)["messages"], [])
        self.assertFalse((self.chat.root / cid).exists())
        self.chat.send(cid, {**turn, "images": [attachment()]})
        self.assertTrue(self.chat.get(cid)["busy"])
        self.chat.send(cid, {**turn, "text": "after this"})  # a busy claude turn cannot steer, so this waits
        self.assertEqual(self.chat.get(cid)["messages"][-1]["delivery"], "queued")
        self.chat.cancel(cid)
        result = finish(lambda: self.chat.get(cid))
        self.assertEqual(result["error"], "Turn cancelled.")
        message, waited = result["messages"]
        self.assertEqual(message["role"], "user")
        self.assertNotIn("delivery", waited)  # cancelling drops the queue; the message stays as history
        self.assertEqual(self.chat.image(cid, message["images"][0].rsplit("/", 1)[1]), (PNG, "image/png"))
        for raw, mime in [(b"\xff\xd8\xffxx", "image/jpeg"), (b"RIFF\x04\x00\x00\x00WEBP", "image/webp"),
                          (b"GIF89a", "image/gif")]:
            self.assertEqual(talk._image_mime(raw), mime)
        self.chat.rename(cid, {"title": "after"})
        reopened = talk.Talk(self.cfg)
        self.assertEqual(reopened.conversations()[0]["title"], "after")
        self.assertEqual(reopened.get(cid)["messages"], [message, waited])
        reopened.delete(cid)
        self.assertEqual(reopened.conversations(), [])
        self.assertFalse((self.chat.root / cid).exists())


class TestAPIs(unittest.TestCase):
    def test_tool_round_trip_for_three_protocols(self):
        tool_url = "https://example.com/paper"
        schemas = {
            "anthropic": (
                {"content": [{"type": "tool_use", "id": "a", "name": "fetch_url", "input": {"url": tool_url}}]},
                {"content": [{"type": "text", "text": f"Found the paper {KEY}"}]}),
            "openai": (
                {"choices": [{"message": {"tool_calls": [{"id": "a", "type": "function",
                 "function": {"name": "fetch_url", "arguments": json.dumps({"url": tool_url})}}]}}]},
                {"choices": [{"message": {"content": f"Found the paper {KEY}"}}]}),
            "gemini": (
                {"candidates": [{"content": {"role": "model", "parts": [{"thoughtSignature": "signed",
                 "functionCall": {"id": "a", "name": "fetch_url", "args": {"url": tool_url}}}]}}]},
                {"candidates": [{"content": {"role": "model", "parts": [{"text": f"Found the paper {KEY}"}]}}]}),
        }
        for provider, replies in schemas.items():
            with self.subTest(provider=provider), tempfile.TemporaryDirectory() as folder:
                folder = Path(folder)
                (folder / "test.png").write_bytes(PNG)
                requests = []
                emitted = []

                def open_request(req, timeout):
                    self.assertGreater(timeout, 0)
                    self.assertNotIn(KEY, req.full_url)
                    self.assertNotIn(KEY, req.data.decode())
                    self.assertIn(KEY, " ".join(dict(req.header_items()).values()))
                    requests.append(json.loads(req.data))
                    return io.BytesIO(json.dumps(replies[len(requests) - 1]).encode())

                def run(name, args, seen):
                    self.assertEqual((name, args, seen), ("fetch_url", {"url": tool_url}, {tool_url}))
                    return {"tool": name, "text": "Abstract text", "sources": [tool_url], "is_error": False}

                research = SimpleNamespace(TOOLS=[RESEARCH], run=run, collect_urls=lambda text, seen: seen.add(text))
                messages = [{"role": "user", "text": tool_url, "images": ["test.png"]}]
                with patch.object(talk, "_research", return_value=research):
                    answer = talk.api_turn(provider, "model", KEY, messages, folder, threading.Event(),
                                           lambda *args, **kw: emitted.append((args, kw)), opener=open_request)
                self.assertEqual(answer, "Found the paper [redacted]")
                self.assertEqual(emitted, [(("tool", "Abstract text"),
                                            {"tool": {"name": "fetch_url", "sources": [tool_url]}})])
                self.assertEqual(len(requests), 2)
                initial, final = requests
                if provider == "gemini":
                    self.assertEqual(initial["tools"][0]["functionDeclarations"][0]["name"], "fetch_url")
                    self.assertEqual(initial["contents"][0]["parts"][1]["inlineData"]["mimeType"], "image/png")
                    self.assertEqual(final["contents"][1]["parts"][0]["thoughtSignature"], "signed")
                    self.assertEqual(final["contents"][2]["parts"][0]["functionResponse"]["id"], "a")
                elif provider == "anthropic":
                    self.assertEqual(initial["tools"][0]["input_schema"], RESEARCH["inputSchema"])
                    self.assertEqual(initial["messages"][0]["content"][1]["source"]["media_type"], "image/png")
                    self.assertEqual(final["messages"][2]["content"][0]["tool_use_id"], "a")
                else:
                    self.assertEqual(initial["tools"][0]["function"]["parameters"], RESEARCH["inputSchema"])
                    self.assertTrue(initial["messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/png;"))
                    self.assertEqual(final["messages"][2]["tool_call_id"], "a")

    def test_no_research_module_and_http_error_redaction(self):
        with patch.object(talk, "_research", return_value=None):
            def reply(req, timeout):
                self.assertNotIn("tools", json.loads(req.data))
                return io.BytesIO(b'{"choices":[{"message":{"content":"plain answer"}}]}')

            args = ("openai", "model", KEY, [], Path("."), threading.Event(), None)
            self.assertEqual(talk.api_turn(*args, opener=reply), "plain answer")

            def bad(req, timeout):
                raise talk.urllib.error.HTTPError(req.full_url, 401, KEY, {}, io.BytesIO(KEY.encode()))

            with self.assertRaisesRegex(talk.TalkError, "^openai API returned HTTP 401$"):
                talk.api_turn(*args, opener=bad)


class TestTalkHTTP(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cfg = config.load(self.home)
        self.server, _ = serve.make_server(cfg, checks=False, token="test-local")
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)
        self.base = talk.CONVERSATIONS

    def stop(self):
        self.server.shutdown()
        self.thread.join(timeout=2)
        self.server.server_close()

    def request(self, method, path, fields=None, token=True, raw_response=False, origin=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=6)
        headers = {"Content-Type": "application/json"}
        if origin:
            headers["Origin"] = origin
        if token and "?" not in path:
            path += "?t=test-local"
        try:
            connection.request(method, path, None if fields is None else json.dumps(fields), headers)
            response = connection.getresponse()
            raw = response.read()
            if raw_response:
                return response.status, response.getheader("Content-Type"), raw
            return response.status, json.loads(raw) if response.getheader("Content-Type").startswith("application/json") else raw
        finally:
            connection.close()

    def test_authenticated_chat_job_receipt_and_keys(self):
        self.assertEqual(self.request("POST", talk.KEYS, {"provider": "openai", "key": KEY}, token=False)[0], 403)
        self.assertEqual(self.request("POST", self.base, {}, origin="http://other.invalid")[0], 403)
        self.assertEqual(self.request("GET", self.base, token=False)[0], 403)
        self.assertEqual(self.request("POST", talk.KEYS, {"provider": "openai", "key": KEY}), (200, {"ok": True}))
        keyfile = self.home / "keys.json"
        self.assertEqual(stat.S_IMODE(keyfile.stat().st_mode), 0o600)
        self.assertEqual(json.loads(keyfile.read_text()), {"openai": KEY})
        status, providers = self.request("GET", talk.API_PATH + "/providers")
        self.assertEqual(status, 200)
        self.assertTrue(next(p for p in providers if p["id"] == "openai")["has_key"])
        self.assertNotIn(KEY, json.dumps(providers))
        status, created = self.request("POST", self.base, {"title": "Before"})
        self.assertEqual(status, 200)
        cid = created["id"]
        path = f"{self.base}/{cid}"
        self.assertEqual(self.request("POST", path + "/rename", {"title": "After"})[0], 200)
        self.assertEqual(self.request("GET", self.base)[1][0]["title"], "After")
        self.assertEqual(self.request("POST", path + "/job", {"kind": "gpt-chat", "model": "gpt-6-pro"})[0], 400)

        # Fake only the outbound HTTPS boundary. Exercise HTTP, persistence and the worker normally.
        def reply(request, timeout):
            return io.BytesIO(json.dumps({"choices": [{"message": {"content": f"An answer {KEY}"}}]}).encode())

        with patch.object(talk.urllib.request, "build_opener", return_value=SimpleNamespace(open=reply)), \
                patch.object(talk, "_research", return_value=None):
            self.assertEqual(self.request("POST", path + "/send",
                             {"provider": "openai", "model": "gpt-5.6-terra", "text": "Examine the sample",
                              "images": [attachment()]}), (202, {"ok": True}))
            chat = finish(lambda: self.request("GET", path)[1])
        self.assertEqual(chat["messages"][-1]["text"], "An answer [redacted]")
        image, = chat["messages"][0]["images"]
        self.assertNotIn("?", image)  # the page adds the token once; a second t= is refused as ambiguous
        self.assertEqual(self.request("GET", image, token=False)[0], 403)
        self.assertEqual(self.request("GET", image, raw_response=True), (200, "image/png", PNG))
        self.assertEqual(self.request("POST", path + "/cancel")[0], 200)
        self.assertEqual(self.request("POST", path + "/job", {"kind": "local-agent", "model": "invalid"})[0], 400)
        status, made = self.request("POST", path + "/job", {"kind": "gpt-chat", "model": "gpt-6-pro"})
        self.assertEqual(status, 200, made)
        job_id = made["job"]
        with self.server.talk.ledger() as ledger:
            job = ledger.job(job_id)
            self.assertIn("User: Examine the sample", job["spec"]["brief"])
            self.assertIn("Assistant: An answer [redacted]", job["spec"]["brief"])
            ledger.set_state(job_id, "ready")
            ledger.set_state(job_id, "launching")
            ledger.set_state(job_id, "handoff")
            # The real paste path: its receipt keeps only the first sentence, the whole reply sits in reply.md.
            gpt_chat.save_reply(self.server.talk.cfg, ledger, job_id, "Job result. A second sentence the chat needs.", 10)
        for _ in range(2):
            job_messages = [m for m in self.request("GET", path)[1]["messages"] if m["role"] == "job"]
            self.assertEqual(len(job_messages), 2)
            self.assertEqual(job_messages[-1]["job"], {"id": job_id, "state": "done"})
            self.assertEqual(job_messages[-1]["text"], "Job result. A second sentence the chat needs.")
        self.assertEqual(self.request("POST", talk.KEYS, {"provider": "openai", "key": ""})[0], 200)
        self.assertEqual(json.loads(keyfile.read_text()), {})
        self.assertEqual(self.request("POST", path + "/delete", {})[0], 200)
        self.assertEqual(self.request("GET", path)[0], 404)
        self.assertEqual(self.request("GET", image)[0], 404)

    def test_swarm_links_the_judge_and_preserves_the_check(self):
        cid = self.request("POST", self.base, {})[1]["id"]
        path = f"{self.base}/{cid}"
        self.request("POST", talk.KEYS, {"provider": "openai", "key": KEY})
        with patch.object(talk, "api_turn", return_value="Use two independent reviewers."):
            self.assertEqual(self.request("POST", path + "/send",
                             {"provider": "openai", "model": "gpt-5.6-terra", "text": "Check the proposal"})[0], 202)
            finish(lambda: self.request("GET", path)[1])
        with patch.object(serve.shutil, "which", return_value="devin"):
            status, body = self.request("POST", path + "/job",
                                        {"kind": "local-agent", "model": "", "check": "true", "swarm": True})
        self.assertEqual(status, 200, body)
        judge = body["job"]
        self.assertTrue(judge.endswith(".best"))
        with self.server.talk.ledger() as ledger:
            job = ledger.job(judge)
            self.assertIn("Use two independent reviewers.", job["spec"]["brief"])
            self.assertGreaterEqual(len(job["spec"]["after"]), 2)
            command = job["spec"]["command"]
            self.assertEqual(command[command.index("--check") + 1], "true")
        message = self.request("GET", path)[1]["messages"][-1]
        self.assertEqual(message["job"]["id"], judge)


if __name__ == "__main__":
    unittest.main()
