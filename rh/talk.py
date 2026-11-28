"""Persistent direct chat, using installed CLIs or explicitly configured API keys."""
from __future__ import annotations

import base64
import binascii
import contextlib
import importlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid

from rh import chat, config, contract, markdown
from rh.ledger import Ledger, TERMINAL

API_PATH = "/talk/api"
CONVERSATIONS = API_PATH + "/conversations"
KEYS = API_PATH + "/keys"
POSTS = (CONVERSATIONS, KEYS)
ACTION = re.compile(CONVERSATIONS + r"/([0-9a-f]{32})/(send|cancel|rename|delete|job)")
ID = re.compile(r"[0-9a-f]{32}")
FILE = re.compile(r"[0-9a-f]{32}\.(png|jpg|webp|gif)")
MAX_IMAGE = 10 * 1024 * 1024
MAX_REPLY = 4 * 1024 * 1024
CLI_MODELS = {"claude": ("Claude", "claude-local"), "codex": ("Codex", "codex-cloud"),
              "devin": ("Devin", "devin-local"), "agy": ("Antigravity", None)}
AGY_MODELS = ("default", "gemini-4-neon-high", "gemini-4-neon-medium", "gemini-4-carbon-medium",
              "gemini-4-argon-medium", "gemini-4-hydrogen-medium")
API_MODELS = {"anthropic": ("Anthropic", ()), "openai": ("OpenAI", ("gpt-5.6-terra",)),
              "gemini": ("Gemini", ("gemini-3.1-pro-preview", "gemini-2.5-flash"))}
MIMES = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif"}


class TalkError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _string(fields, name, default=""):
    value = fields.get(name, default)
    if not isinstance(value, str) or "\x00" in value:
        raise TalkError(f"{name} must be text")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise TalkError(f"{name} must be valid Unicode") from None
    return value


def _image_mime(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _attachments(fields):
    images = fields.get("images", [])
    if not isinstance(images, list):
        raise TalkError("images must be a list")
    decoded = []
    for image in images:
        if not isinstance(image, dict):
            raise TalkError("each image must be an object")
        encoded = _string(image, "data")
        if len(encoded) > 4 * ((MAX_IMAGE + 2) // 3):
            raise TalkError("each image must be at most 10 MB", 413)
        try:
            data = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            raise TalkError("invalid base64 image") from None
        if len(data) > MAX_IMAGE:
            raise TalkError("each image must be at most 10 MB", 413)
        mime = _image_mime(data)
        if mime is None or mime != _string(image, "mime"):
            raise TalkError("image bytes must match PNG, JPEG, WebP or GIF")
        decoded.append((f"{uuid.uuid4().hex}.{MIMES[mime]}", data))
    return decoded


def _transcript(messages, folder=None):
    parts = []
    for message in messages:
        text = message["text"]
        if folder is not None and message["images"]:
            text += "\nAttachments on disk:\n" + "\n".join(str(folder / name) for name in message["images"])
        parts.append(f'{message["role"].capitalize()}: {text}')
    return "\n\n".join(parts)


class Talk:
    def __init__(self, cfg):
        self.cfg = cfg
        self.home = Path(cfg["home"])
        self.root = self.home / "talk"
        self.lock = threading.RLock()
        self.turns = {}

    @contextlib.contextmanager
    def ledger(self):
        ledger = Ledger(self.home / "ledger.db")
        try:
            yield ledger
        finally:
            ledger.close()

    def _keys(self):
        try:
            fd = os.open(self.home / "keys.json", os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK)
        except FileNotFoundError:
            return {}
        with os.fdopen(fd, encoding="utf-8") as file:
            mode = os.fstat(file.fileno()).st_mode
            if not stat.S_ISREG(mode) or stat.S_IMODE(mode) != 0o600:
                raise TalkError("keys.json must be a regular file with mode 0600", 503)
            try:
                keys = json.load(file)
            except (UnicodeError, ValueError):
                raise TalkError("keys.json is invalid", 503) from None
        if not isinstance(keys, dict) or any(not isinstance(key, str) for key in keys.values()):
            raise TalkError("keys.json is invalid", 503)
        return keys

    def save_key(self, fields):
        provider = _string(fields, "provider")
        key = _string(fields, "key").strip()
        if provider not in API_MODELS or len(key) > 4096 or (key and (not key.isascii() or not key.isprintable())):
            raise TalkError("invalid API provider or key")
        with self.lock:
            keys = self._keys()
            if key:
                keys[provider] = key
            else:
                keys.pop(provider, None)
            fd, name = tempfile.mkstemp(prefix=".talk-keys-", dir=self.home)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as file:
                    os.fchmod(file.fileno(), 0o600)
                    json.dump(keys, file)
                os.replace(name, self.home / "keys.json")
            finally:
                Path(name).unlink(missing_ok=True)

    def providers(self):
        policy = contract.load_policy(config.REPO / "policy.toml")
        hidden = set(self.cfg.get("composer", {}).get("hidden_models", []))
        keys = self._keys()
        providers = []
        for provider, (label, table) in CLI_MODELS.items():
            names = policy.get(table, {}).get("models", AGY_MODELS if provider == "agy" else ())
            providers.append({"id": provider, "label": label, "kind": "cli",
                              # Only macOS's sandbox keeps a CLI turn away from keys.json and the repo.
                              "available": sys.platform == "darwin" and shutil.which(provider) is not None,
                              "models": self._models(names, hidden, provider)})
        for provider, (label, names) in API_MODELS.items():
            catalog = policy.get("claude-local", {}).get("models", []) if provider == "anthropic" else names
            has_key = bool(keys.get(provider))
            providers.append({"id": provider, "label": label, "kind": "api", "available": has_key,
                              "has_key": has_key, "models": self._models(catalog, hidden, provider)})
        return providers

    @staticmethod
    def _models(names, hidden, provider):
        route = {"anthropic": "claude", "codex": "openai"}.get(provider, provider)
        return [{"id": model, "label": "CLI default" if model == "default" else model}
                for model in names if not any(item == model or item.endswith(f"/{route}/{model}") for item in hidden)]

    def create(self, fields):
        title = _string(fields, "title", "New conversation").strip() or "New conversation"
        cid = uuid.uuid4().hex
        with self.ledger() as ledger:
            ledger.db.execute("INSERT INTO conversations(id, title, updated) VALUES (?, ?, ?)",
                              (cid, title, ledger.clock()))
        return cid

    def conversations(self):
        with self.ledger() as ledger:
            return [dict(row) for row in ledger.db.execute(
                "SELECT id, title, updated FROM conversations ORDER BY updated DESC, id")]

    @staticmethod
    def _row(ledger, cid):
        row = ledger.db.execute("SELECT * FROM conversations WHERE id=?", (cid,)).fetchone()
        if row is None:
            raise TalkError("conversation not found", 404)
        return dict(row)

    @staticmethod
    def _messages(ledger, cid):
        return [{"id": row["id"], "role": row["role"], "text": row["text"], "ts": row["ts"],
                 **json.loads(row["data"])} for row in ledger.db.execute(
                     "SELECT * FROM messages WHERE conversation=? ORDER BY id", (cid,))]

    @staticmethod
    def _append(ledger, cid, role, text, *, images=(), pending_job=None, **data):
        now = ledger.clock()
        ledger.db.execute("INSERT INTO messages(conversation, role, text, data, ts, pending_job) VALUES (?, ?, ?, ?, ?, ?)",
                          (cid, role, text, json.dumps({"images": images, **data}), now, pending_job))
        ledger.db.execute("UPDATE conversations SET updated=? WHERE id=?", (now, cid))

    def get(self, cid, image_query=""):
        with self.lock, self.ledger() as ledger, ledger._tx():
            row = self._row(ledger, cid)
            self._job_results(ledger, cid)
            messages = self._messages(ledger, cid)
            for message in messages:
                message["images"] = [f"/talk/image/{cid}/{name}{image_query}" for name in message["images"]]
                message.pop("html", None)  # only the renderer below writes html; stored data never does
                if message["role"] == "assistant":
                    message["html"] = markdown.render(message["text"])
            result = {key: row[key] for key in ("id", "title", "provider", "model")}
            return {**result, "busy": cid in self.turns, "messages": messages,
                    **({"error": row["error"]} if row["error"] else {})}

    def rename(self, cid, fields):
        title = _string(fields, "title").strip()
        if not title:
            raise TalkError("title is required")
        with self.ledger() as ledger, ledger._tx():
            self._row(ledger, cid)
            ledger.db.execute("UPDATE conversations SET title=?, updated=? WHERE id=?", (title, ledger.clock(), cid))

    def delete(self, cid):
        with self.lock, self.ledger() as ledger, ledger._tx():
            self._row(ledger, cid)
            if cid in self.turns:
                raise TalkError("cancel the current turn before deleting", 409)
            folder = self.root / cid
            if folder.exists():
                shutil.rmtree(folder)
            ledger.db.execute("DELETE FROM messages WHERE conversation=?", (cid,))
            ledger.db.execute("DELETE FROM conversations WHERE id=?", (cid,))

    def image(self, cid, name):
        if not ID.fullmatch(cid) or not FILE.fullmatch(name):
            raise TalkError("image not found", 404)
        path = self.root / cid / name
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as file:
                if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                    raise TalkError("image not found", 404)
                data = file.read(MAX_IMAGE + 1)
        except OSError:
            raise TalkError("image not found", 404) from None
        mime = _image_mime(data)
        if mime is None or len(data) > MAX_IMAGE:
            raise TalkError("image not found", 404)
        return data, mime

    def send(self, cid, fields):
        provider, model = _string(fields, "provider"), _string(fields, "model")
        text = _string(fields, "text").strip()
        with self.lock, self.ledger() as ledger:
            self._row(ledger, cid)
            if cid in self.turns:
                raise TalkError("a turn is already running", 409)
            route = next((route for route in self.providers() if route["id"] == provider), None)
            if route is None or not route["available"]:
                raise TalkError("provider unavailable", 409)
            if not any(choice["id"] == model for choice in route["models"]):
                raise TalkError("model is unavailable for this provider")
            images = _attachments(fields)
            if not text and not images:
                raise TalkError("enter a message or add an image")
            binary = shutil.which(provider) if provider in CLI_MODELS else None
            key = self._keys().get(provider)
            folder = self.root / cid
            files = []
            try:
                with ledger._tx():
                    self._job_results(ledger, cid)
                    if images:
                        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
                    for name, data in images:
                        fd = os.open(folder / name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                        with os.fdopen(fd, "wb") as image:
                            files.append(name)
                            image.write(data)
                    self._append(ledger, cid, "user", text, images=files)
                    ledger.db.execute("UPDATE conversations SET provider=?, model=?, error='' WHERE id=?",
                                      (provider, model, cid))
                    messages = self._messages(ledger, cid)
            except Exception:
                for name in files:
                    (folder / name).unlink(missing_ok=True)
                raise
            cancelled = self.turns[cid] = threading.Event()
            worker = threading.Thread(target=self._turn, args=(cid, provider, model, binary, key, messages, cancelled),
                                      daemon=True)
            try:
                worker.start()
            except RuntimeError:
                del self.turns[cid]
                raise TalkError("could not start the chat turn", 503) from None

    def cancel(self, cid):
        with self.lock, self.ledger() as ledger:
            self._row(ledger, cid)
            if cid in self.turns:
                self.turns[cid].set()

    def close(self):
        with self.lock:
            for turn in self.turns.values():
                turn.set()

    def _turn(self, cid, provider, model, binary, key, messages, cancelled):
        def append(role, text, **data):
            with self.lock, self.ledger() as ledger, ledger._tx():
                if not cancelled.is_set():
                    self._append(ledger, cid, role, text, **data)

        error = ""
        try:
            if provider in CLI_MODELS:
                if not binary:
                    raise TalkError("CLI executable is no longer available")
                answer = self._cli(cid, provider, model, binary, messages, cancelled)
            else:
                answer = api_turn(provider, model, key, messages, self.root / cid, cancelled, append)
            if not cancelled.is_set():
                if not answer.strip():
                    raise TalkError("model returned an empty reply")
                append("assistant", answer.strip())
        except TalkError as failure:
            error = str(failure)
        except Exception:
            error = "chat turn failed"
        finally:
            with self.lock:
                try:
                    with self.ledger() as ledger:
                        ledger.db.execute("UPDATE conversations SET error=? WHERE id=?",
                                          ("Turn cancelled." if cancelled.is_set() else error, cid))
                finally:
                    del self.turns[cid]

    def _cli(self, cid, provider, model, binary, messages, cancelled):
        folder = self.root / cid
        files = [str(folder / name) for message in messages for name in message["images"]]
        prompt = "Continue this conversation. Reply to the final user message.\n\n" + _transcript(
            messages, folder if provider in ("claude", "codex") else None)
        # An allowlist, not a denylist: no other secret in the server's environment reaches a model's turn.
        env = {name: value for name, value in os.environ.items()
               if name in CLI_ENV or name.startswith(("LC_", "XDG_"))}
        env["RH_HOME"] = str(self.home)
        env["PYTHONPATH"] = str(config.REPO)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="cli-", dir=self.root) as work:
            last = Path(work) / "reply.txt"
            prompt_file = Path(work) / "prompt.txt"
            if provider == "devin":
                prompt_file.write_text(prompt, encoding="utf-8")
                prompt = ""
            elif provider == "agy":
                prompt = json.dumps({"event": "user", "message": {"content": prompt}}) + "\n"
            argv = cli_argv(provider, binary, model, files, last, prompt_file)
            # On macOS also enforce repo write protection and keep stored API keys outside the CLI's readable files.
            if sys.platform == "darwin":
                home = self.home.resolve()
                repos = {str(config.REPO.resolve()), str(Path(self.cfg["repo"]["path"]).resolve()), str(home)}
                # Renaming keys.json, or a folder above it, would move it out from under the read deny below.
                above = sorted({str(parent) for parent in home.parents})
                deny_write = " ".join([*(f"(subpath {json.dumps(path, ensure_ascii=False)})" for path in sorted(repos)),
                                       *(f"(literal {json.dumps(path, ensure_ascii=False)})" for path in above)])
                allow_work = f"(allow file-write* (subpath {json.dumps(str(Path(work).resolve()), ensure_ascii=False)}))"
                key_path = json.dumps(str(self.home / "keys.json"), ensure_ascii=False)
                temp_key = json.dumps("^" + re.escape(str(self.home / ".talk-keys-")), ensure_ascii=False)
                profile = (f"(version 1)(allow default)(deny file-write* {deny_write}){allow_work}"
                           f"(deny file-read-data (literal {key_path}) (regex {temp_key}))")
                argv = ["/usr/bin/sandbox-exec", "-p", profile, *argv]
            if cancelled.is_set():
                return ""
            with subprocess.Popen(argv, cwd=work, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
                                  start_new_session=os.name == "posix") as proc:
                try:
                    output, _ = _wait_cli(proc, prompt, cancelled)
                finally:
                    if proc.poll() is None:
                        _kill_cli(proc)
                if cancelled.is_set():
                    return ""
                if proc.returncode:
                    raise TalkError(f"{provider} CLI exited with status {proc.returncode}")
            if provider == "agy":
                results = [event["result"] for line in output.splitlines()
                           if (event := json.loads(line)).get("event") == "result"]
                if not results or results[-1].get("status") != "SUCCESS":
                    raise TalkError("agy did not return a successful result")
                return results[-1]["response"]
            return last.read_text(encoding="utf-8", errors="replace") if last.is_file() else output

    def job_brief(self, cid):
        with self.lock, self.ledger() as ledger, ledger._tx():
            self._row(ledger, cid)
            self._job_results(ledger, cid)
            messages = self._messages(ledger, cid)
        last_user = next((message["text"] for message in reversed(messages) if message["role"] == "user"), "")
        if not messages:
            raise TalkError("add a message before creating a job")
        return _transcript(messages), last_user

    def link_job(self, cid, job_id):
        with self.ledger() as ledger, ledger._tx():
            self._row(ledger, cid)
            job = ledger.job(job_id)
            self._append(ledger, cid, "job", f"Created job {job_id}.", pending_job=job_id,
                         job={"id": job_id, "state": job["state"]})

    def _job_results(self, ledger, cid):
        pending = ledger.db.execute("SELECT id, pending_job FROM messages WHERE conversation=? AND pending_job IS NOT NULL",
                                    (cid,)).fetchall()
        for link in pending:
            jid = link["pending_job"]
            job = ledger.job(jid)
            if job is None or job["state"] not in TERMINAL:
                continue
            receipt = ledger.receipt(jid) or {}
            summary = receipt.get("summary") or receipt.get("detail") or job["detail"] or job["state"]
            # A GPT Pro reply is saved whole beside the job; its receipt keeps only the first sentence.
            if job["kind"] == "gpt-chat" and job["state"] == "done":
                summary = (chat.read_reply(self.cfg, jid, 16000) or "").strip() or summary
            # Local agent answers live in their run directory, outside the receipt.
            elif job["kind"] == "local-shell" and job["state"] == "done" and not receipt.get("summary"):
                root = (self.home / "runs" / jid).resolve()
                path = root / "answer.md"
                if root.is_relative_to((self.home / "runs").resolve()) and path.is_file() and not path.is_symlink():
                    with contextlib.suppress(OSError), path.open(encoding="utf-8", errors="replace") as answer:
                        summary = answer.read(16000).strip() or summary
            self._append(ledger, cid, "job", summary, job={"id": jid, "state": job["state"]})
            ledger.db.execute("UPDATE messages SET pending_job=NULL WHERE id=?", (link["id"],))


def _wait_cli(proc, prompt, cancelled):
    until = time.monotonic() + 300
    while not cancelled.is_set() and time.monotonic() < until:
        try:
            return proc.communicate(prompt, timeout=0.2)
        except subprocess.TimeoutExpired:
            prompt = None  # communicate keeps the original input and resumes writing it
    _kill_cli(proc)
    if not cancelled.is_set():
        raise TalkError("CLI turn timed out")
    return "", None


def _kill_cli(proc):
    with contextlib.suppress(ProcessLookupError):
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    proc.wait()


def _research():
    try:
        return importlib.import_module("rh.research")
    except ModuleNotFoundError as error:
        if error.name != "rh.research":
            raise
        return None


DEVIN_BRIDGE = """import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from rh import agent
binary, model, prompt, answer = sys.argv[2:6]
extra = [] if model == "default" else ["--model", model]
sys.exit(agent._devin(binary, Path.cwd(), Path(prompt).read_text(encoding="utf-8"), extra, Path(answer)))
"""
CLI_ENV = {"PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG", "TERM", "TZ",
           "CLAUDE_CONFIG_DIR", "CODEX_HOME"}


def cli_argv(provider, binary, model, images, last, prompt_file):
    extra = ["--model", model] if model != "default" else []
    research = _research() is not None if provider in ("codex", "claude") else False
    if provider == "codex":
        mcp = (["-c", 'mcp_servers.research.command="python3"',
                "-c", 'mcp_servers.research.args=["-m","rh","research-mcp"]'] if research else [])
        pictures = [item for path in images for item in ("-i", path)]
        return [binary, "-a", "never", "exec", "--sandbox", "read-only", "--skip-git-repo-check", "--ephemeral",
                "--ignore-user-config", "--ignore-rules", "-c", 'service_tier="default"',
                "-c", 'forced_login_method="chatgpt"', "-c", "features.shell_tool=false", "-c", 'web_search="disabled"',
                "--output-last-message", str(last), *extra, *mcp, *pictures, "-"]
    if provider == "claude":
        allowed = [*(["mcp__research__search_papers", "mcp__research__fetch_url"] if research else []),
                   *(["Read"] if images else [])]
        mcp = (["--mcp-config", json.dumps({"mcpServers": {"research": {
            "command": "python3", "args": ["-m", "rh", "research-mcp"]}}})] if research else [])
        # Pictures sit in the conversation's folder, outside the turn's working folder, where Read is refused.
        folders = sorted({str(Path(path).parent) for path in images})
        return [binary, "-p", *extra, "--permission-mode", "default", "--output-format", "text",
                "--no-session-persistence", "--setting-sources", "", "--strict-mcp-config", *mcp,
                *(["--allowed-tools", ",".join(allowed)] if allowed else []),
                *(item for folder in folders for item in ("--add-dir", folder)),
                "--tools", "Read" if images else ""]
    if provider == "devin":
        # `devin --print` refuses any folder not trusted interactively, and every turn gets a new one. `devin acp`
        # does not ask, and the harness's ACP driver allows reads and only edits inside the turn's folder.
        return [sys.executable, "-I", "-c", DEVIN_BRIDGE, str(config.REPO), binary, model, str(prompt_file), str(last)]
    # --print takes the prompt as its value; empty, it reads the stream-json turn from stdin. Plan mode is left out:
    # in it agy writes a plan instead of answering. The sandbox around every CLI turn still holds.
    return [binary, *extra, "--sandbox", "--disable-slash-commands",
            "--input-format", "stream-json", "--output-format", "stream-json", "--print="]


def _api_history(provider, messages, folder):
    history = []
    for message in messages:
        role = message["role"]
        text = message["text"]
        if role in ("tool", "job"):
            text, role = f"{role.capitalize()} output:\n{text}", "user"
        parts = []
        if text:
            parts.append({"text": text} if provider == "gemini" else {"type": "text", "text": text})
        for name in message["images"]:
            data = (folder / name).read_bytes()
            mime = _image_mime(data)
            payload = base64.b64encode(data).decode("ascii")
            if provider == "anthropic":
                parts.append({"type": "image", "source": {"type": "base64", "media_type": mime, "data": payload}})
            elif provider == "openai":
                parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{payload}"}})
            else:
                parts.append({"inlineData": {"mimeType": mime, "data": payload}})
        if provider == "gemini":
            history.append({"role": "model" if role == "assistant" else role, "parts": parts})
        else:
            history.append({"role": role, "content": parts})
    return history


def _api_request(provider, model, key, history, tools):
    headers = {"Content-Type": "application/json"}
    if provider == "anthropic":
        url = "https://api.anthropic.com/v1/messages"
        headers.update({"x-api-key": key, "anthropic-version": "2023-06-01"})
        body = {"model": model, "messages": history, "max_tokens": 4096}
        if tools:
            body["tools"] = [{"name": tool["name"], "description": tool["description"],
                              "input_schema": tool["inputSchema"]} for tool in tools]
    elif provider == "openai":
        url = "https://api.openai.com/v1/chat/completions"
        headers["Authorization"] = f"Bearer {key}"
        body = {"model": model, "messages": history, "max_completion_tokens": 4096}
        if tools:
            body["tools"] = [{"type": "function", "function": {"name": tool["name"],
                              "description": tool["description"], "parameters": tool["inputSchema"]}}
                             for tool in tools]
    else:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        headers["x-goog-api-key"] = key
        body = {"contents": history, "generationConfig": {"maxOutputTokens": 4096}}
        if tools:
            body["tools"] = [{"functionDeclarations": [{"name": tool["name"], "description": tool["description"],
                                                        "parametersJsonSchema": tool["inputSchema"]} for tool in tools]}]
    return urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers)


def _api_reply(provider, response):
    if provider == "anthropic":
        parts = response["content"]
        text = "\n".join(part["text"] for part in parts if part["type"] == "text")
        calls = [(part["id"], part["name"], part["input"]) for part in parts if part["type"] == "tool_use"]
        return text, {"role": "assistant", "content": parts}, calls
    if provider == "openai":
        message = response["choices"][0]["message"]
        calls = [(call["id"], call["function"]["name"], call["function"]["arguments"])
                 for call in message.get("tool_calls") or []]
        saved = {name: message[name] for name in ("content", "tool_calls") if name in message}
        return message.get("content") or message.get("refusal") or "", {"role": "assistant", **saved}, calls
    message = response["candidates"][0]["content"]
    parts = message["parts"]
    text = "\n".join(part["text"] for part in parts if "text" in part and not part.get("thought"))
    calls = [(call.get("id"), call["name"], call.get("args", {}))
             for part in parts if (call := part.get("functionCall"))]
    return text, message, calls


def _api_tool_messages(provider, results):
    if provider == "anthropic":
        return [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": cid,
                 "content": result["text"], "is_error": result["is_error"]} for cid, _, result in results]}]
    if provider == "openai":
        return [{"role": "tool", "tool_call_id": cid, "content": result["text"]} for cid, _, result in results]
    return [{"role": "user", "parts": [{"functionResponse": {
        **({"id": cid} if cid else {}), "name": name,
        "response": {"output": result["text"], "is_error": result["is_error"]}}} for cid, name, result in results]}]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # An API credential must never follow a redirect to a different host.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _redact(value, key):
    if isinstance(value, str):
        return value.replace(key, "[redacted]")
    if isinstance(value, list):
        return [_redact(item, key) for item in value]
    if isinstance(value, dict):
        return {_redact(name, key): _redact(item, key) for name, item in value.items()}
    return value


def api_turn(provider, model, key, messages, folder, cancelled, append, opener=None):
    if not key:
        raise TalkError("API key is missing")
    research = _research()
    tools = research.TOOLS if research else []
    names = {tool["name"] for tool in tools}
    seen = set()
    if research:
        for message in messages:
            if message["role"] == "user":
                research.collect_urls(message["text"], seen)
    history = _api_history(provider, messages, folder)
    open_request = opener or urllib.request.build_opener(_NoRedirect()).open
    for _ in range(9):
        if cancelled.is_set():
            return ""
        try:
            with open_request(_api_request(provider, model, key, history, tools), timeout=30) as response:
                raw = response.read(MAX_REPLY + 1)
                if len(raw) > MAX_REPLY:
                    raise TalkError("provider response is too large")
                text, reply, calls = _api_reply(provider, json.loads(raw))
        except urllib.error.HTTPError as error:
            error.close()
            raise TalkError(f"{provider} API returned HTTP {error.code}") from None
        except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError) as error:
            if isinstance(error, TalkError):
                raise
            raise TalkError(f"{provider} API returned no usable reply") from None
        if not calls:
            return _redact(text, key)
        history.append(reply)
        results = []
        for call_id, name, args in calls:
            if cancelled.is_set():
                return ""
            try:
                args = json.loads(args) if isinstance(args, str) else args
            except ValueError:
                args = None
            if name in names and isinstance(args, dict):
                result = research.run(name, _redact(args, key), seen)
            else:
                result = {"text": "Unknown tool or invalid arguments.", "sources": [], "is_error": True}
            safe = _redact(result, key)
            append("tool", safe["text"], tool={"name": _redact(name, key), "sources": safe["sources"]})
            results.append((call_id, name, safe))
        history.extend(_api_tool_messages(provider, results))
    raise TalkError("model exceeded the tool round limit")
