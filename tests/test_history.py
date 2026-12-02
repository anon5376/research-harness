import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from rh import config, talk


class HistoryImportTest(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.base / "home"
        self.chat = talk.Talk(config.load(self.home))

    def run_import(self, source, *paths):
        return subprocess.run([sys.executable, "-m", "rh", "chat", "import", source, *paths],
                              cwd=config.REPO, env={**os.environ, "RH_HOME": str(self.home)},
                              capture_output=True, text=True)

    def test_legacy_sessions_and_t3_export_open_as_separate_conversations(self):
        legacy = self.base / "workspace.sqlite"
        with sqlite3.connect(legacy) as db:
            db.execute("CREATE TABLE workspace (id INTEGER PRIMARY KEY, state TEXT)")
            sessions = [{"id": "source-id", "messages": ["A legacy question", {
                "role": "assistant", "text": "**A reply**", "modelName": "Original model"}]},
                        {"id": "empty", "name": "Empty chat", "messages": []},
                        {"id": "trash", "deleted": True, "messages": ["Trashed"]}]
            db.execute("INSERT INTO workspace VALUES (1, ?)", (json.dumps({"sessions": sessions}),))
        exported = self.base / "thread.json"
        exported.write_text(json.dumps({"thread": {"threadId": "source-id", "title": "Saved thread",
                                                   "updatedAt": "2024-01-01T00:00:00Z"},
                                        "messages": [{"role": "user", "text": "First"},
                                                     {"role": "assistant", "text": "Second"}],
                                        "error": None}), encoding="utf-8")
        for source, path in (("v01", legacy), ("t3", exported)):
            result = self.run_import(source, path)
            self.assertEqual(result.returncode, 0, result.stderr)
        chats = {c["title"]: self.chat.get(c["id"]) for c in self.chat.conversations()}
        self.assertEqual(set(chats), {"A legacy question", "Empty chat", "Saved thread"})
        messages = chats["A legacy question"]["messages"]
        self.assertEqual([(m["role"], m["text"]) for m in messages],
                         [("user", "A legacy question"), ("assistant", "**A reply**")])
        self.assertEqual(messages[1]["model"], "Original model")
        self.assertIn("<strong>A reply</strong>", messages[1]["html"])
        self.assertEqual(chats["Empty chat"]["messages"], [])
        thread = chats["Saved thread"]
        updated = next(c["updated"] for c in self.chat.conversations() if c["id"] == thread["id"])
        self.assertEqual(updated, 1704067200)
        self.assertEqual([m["text"] for m in thread["messages"]], ["First", "Second"])
        self.chat.rename(thread["id"], {"title": "My local title"})
        result = self.run_import("t3", exported)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.chat.conversations()), 3)
        local = self.chat.get(thread["id"])
        self.assertEqual(local["title"], "My local title")
        self.assertEqual(local["messages"], thread["messages"])

    def test_invalid_export_rolls_back_the_batch(self):
        path = self.base / "thread.json"
        path.write_text(json.dumps({"thread": {"threadId": "one", "title": "One"},
                                    "messages": [{"role": "assistant", "text": "Body"}]}), encoding="utf-8")
        invalid = self.base / "bad.json"
        invalid.write_text(json.dumps({"thread": {"threadId": "two", "title": "Two"},
                                       "messages": [{"role": "user", "text": {}}]}), encoding="utf-8")
        result = self.run_import("t3", path, invalid)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.chat.conversations(), [])
