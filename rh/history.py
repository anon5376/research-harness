"""Copy visible transcript text into the dashboard's Chat ledger."""
from contextlib import closing
from datetime import datetime
import json
import sqlite3
import uuid

from rh.talk import Talk


def _sessions(source, path):
    if source == "t3":
        export = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(export, dict) or export.get("error") or not isinstance(export.get("thread"), dict):
            raise ValueError("expected a t3 thread show --json export")
        thread = export["thread"]
        updated = thread.get("updatedAt")
        if updated is not None:
            try:
                updated = datetime.fromisoformat(updated).timestamp()
            except (TypeError, ValueError, OverflowError) as error:
                raise ValueError("invalid T3 thread update time") from error
        yield thread.get("threadId"), thread.get("title"), export.get("messages"), updated
        return

    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT state FROM workspace WHERE id=1").fetchone()
    except sqlite3.Error as error:
        raise ValueError("could not read the v0.1 workspace database") from error
    if row is None:  # A new v0.1 workspace has no state row until its first save.
        return
    state = json.loads(row[0])
    if not isinstance(state, dict) or not isinstance(state.get("sessions"), list):
        raise ValueError("expected v0.1 workspace sessions")
    for session in reversed(state["sessions"]):  # v0.1 keeps its newest session first
        if not isinstance(session, dict):
            raise ValueError("invalid v0.1 session")
        if session.get("deleted"):
            continue
        title = session.get("name")
        messages = session.get("messages")
        if not title and isinstance(messages, list):
            first = messages[0] if messages else ""
            text = first.get("text", "") if isinstance(first, dict) else first
            if isinstance(text, str):
                title = " ".join(text.split())[:70]
                if not title:
                    title = "Picture" if isinstance(first, dict) and first.get("images") else "New session"
        if session.get("archived") and isinstance(title, str):
            title = "[Archived] " + title
        yield session.get("id"), title, messages, None


def import_files(ledger, source, paths):
    added = existing = 0
    with ledger._tx():
        for path in paths:
            for source_id, title, messages, updated in _sessions(source, path):
                if (not isinstance(source_id, str) or not source_id or not isinstance(title, str)
                        or not isinstance(messages, list)):
                    raise ValueError("invalid conversation header or message list")
                # Keep the same local conversation across retries, including if the user has renamed or continued it.
                cid = uuid.uuid5(uuid.NAMESPACE_URL, f"research-harness:{source}:{source_id}").hex
                inserted = ledger.db.execute("INSERT INTO conversations(id,title,updated) VALUES (?,?,?) "
                                             "ON CONFLICT(id) DO NOTHING", (cid, title, ledger.clock()))
                if not inserted.rowcount:
                    existing += 1
                    continue
                for message in messages:
                    if source == "v01" and isinstance(message, str):
                        message = {"role": "user", "text": message}
                    if (not isinstance(message, dict) or message.get("role") not in ("user", "assistant")
                            or not isinstance(message.get("text"), str)):
                        raise ValueError("invalid transcript message")
                    body = message["text"]
                    if source == "v01" and (message.get("images") or message.get("videos")):
                        body += "\n[Media attachment in the original v0.1 workspace]"
                    model = message.get("modelName") if source == "v01" else None
                    Talk._append(ledger, cid, message["role"], body,
                                 **({"model": model} if isinstance(model, str) else {}))
                if updated is not None:
                    ledger.db.execute("UPDATE conversations SET updated=? WHERE id=?", (updated, cid))
                added += 1
    return added, existing
