"""One SQLite ledger: jobs with typed states, append-only events, receipts, owned stops, the operator inbox and
route backoff. It is the only status source; `rh status` reads nothing else."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

TERMINAL = frozenset({"done", "failed", "blocked", "capacity", "truncated", "aborted", "no_result", "cancelled"})
_PRE = {"ready", "waiting", "held", "cancelled"}
TRANSITIONS = {
    "draft": _PRE,
    "waiting": _PRE,
    "held": _PRE,
    "ready": _PRE | {"launching"},
    "launching": {"running", "ready", "held", "handoff", "failed", "blocked", "cancelled"},
    "handoff": {"launching", "cancelled", "done"},  # only a chat job's saved reply takes it to done
    "running": {"running", "stalled", "collecting"} | TERMINAL,
    "stalled": {"running", "stalled", "collecting"} | TERMINAL,
    "collecting": {"collecting"} | TERMINAL,
}
STATES = frozenset(TRANSITIONS) | TERMINAL
LIVE = frozenset({"launching", "handoff", "running", "stalled", "collecting"})
RECEIPT_KEYS = ("route", "checks", "model_requested", "model_served", "ended")
BACKOFF = (60, 120, 240, 300)  # seconds after the 1st..4th consecutive route failure, then every 5 min

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs(
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, state TEXT NOT NULL, spec TEXT NOT NULL,
  revision INTEGER NOT NULL DEFAULT 1, write_root TEXT, route TEXT, external_id TEXT, external_url TEXT,
  pinned_sha TEXT, detail TEXT NOT NULL DEFAULT '', heartbeat REAL, started REAL, created REAL NOT NULL,
  updated REAL NOT NULL, parent_id TEXT NOT NULL DEFAULT '', relation TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS events(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, job TEXT, kind TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS receipts(job TEXT PRIMARY KEY, state TEXT NOT NULL, data TEXT NOT NULL, ts REAL NOT NULL);
CREATE TABLE IF NOT EXISTS stops(
  id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('stop', 'pause')),
  owner TEXT NOT NULL, reason TEXT NOT NULL, created REAL NOT NULL, lifted REAL, lifted_by TEXT);
CREATE TABLE IF NOT EXISTS inbox(
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, job TEXT, action TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT '', created REAL NOT NULL, resolved REAL, resolution TEXT);
CREATE TABLE IF NOT EXISTS routes(
  route TEXT PRIMARY KEY, healthy INTEGER NOT NULL, failures INTEGER NOT NULL, next_try REAL NOT NULL,
  last_status TEXT NOT NULL, retry_after REAL, updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS conversations(
  id TEXT PRIMARY KEY, title TEXT NOT NULL, provider TEXT NOT NULL DEFAULT '',
  model TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '', updated REAL NOT NULL,
  system TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY, conversation TEXT NOT NULL, role TEXT NOT NULL,
  text TEXT NOT NULL, data TEXT NOT NULL, ts REAL NOT NULL, pending_job TEXT);
CREATE INDEX IF NOT EXISTS messages_conversation ON messages(conversation, id);
"""
_JOB_FIELDS = {"route", "external_id", "external_url", "pinned_sha", "heartbeat", "started"}


class LedgerError(Exception):
    pass


class Ledger:
    def __init__(self, path, clock=time.time):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self.db = sqlite3.connect(str(self.path), timeout=10, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=10000")
        self.db.executescript(_SCHEMA)
        # Chat ledgers made before custom system prompts lack the column; CREATE TABLE IF NOT EXISTS won't add it.
        if "system" not in {row[1] for row in self.db.execute("PRAGMA table_info(conversations)")}:
            try:
                self.db.execute("ALTER TABLE conversations ADD COLUMN system TEXT NOT NULL DEFAULT ''")
            except sqlite3.OperationalError:  # fine only if another process added it first
                if "system" not in {row[1] for row in self.db.execute("PRAGMA table_info(conversations)")}:
                    raise
        # Job ledgers created before fork/resume lineage lack parent_id and relation columns.
        job_cols = {row[1] for row in self.db.execute("PRAGMA table_info(jobs)")}
        for col in ("parent_id", "relation"):
            if col not in job_cols:
                try:
                    self.db.execute(f"ALTER TABLE jobs ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
                except sqlite3.OperationalError:
                    if col not in {row[1] for row in self.db.execute("PRAGMA table_info(jobs)")}:
                        raise
        # Older "Run again" revisions recorded their local parent only in the contract.
        if self.db.execute("PRAGMA user_version").fetchone()[0] == 0:
            with self._tx():
                rows = self.db.execute("SELECT id, spec FROM jobs WHERE parent_id='' AND revision>1")
                for row in rows:
                    prior = self._revision_parent(json.loads(row["spec"]))
                    if prior:
                        self.db.execute("UPDATE jobs SET parent_id=?, relation=coalesce(nullif(relation,''),'revision')"
                                        " WHERE id=?", (prior, row["id"]))
                self.db.execute("PRAGMA user_version=1")

    def close(self):
        self.db.close()

    def version(self) -> int:
        return self.db.execute("PRAGMA data_version").fetchone()[0]

    def _tx(self):
        return _Tx(self.db)

    # jobs
    def _revision_parent(self, spec):
        prior = spec.get("prior")
        if spec.get("revision", 1) > 1 and isinstance(prior, str) and prior and prior != spec["id"]:
            if self.db.execute("SELECT 1 FROM jobs WHERE id=?", (prior,)).fetchone():
                return prior
        return ""

    def add_job(self, spec, pinned_sha=None, parent_id="", relation=""):
        now = self.clock()
        with self._tx():
            if self.db.execute("SELECT 1 FROM jobs WHERE id=?", (spec["id"],)).fetchone():
                raise LedgerError(f"job {spec['id']} already exists; a new attempt needs a new revision id")
            if not parent_id:
                parent_id = self._revision_parent(spec)
                if parent_id:
                    relation = relation or "revision"
            self.db.execute(
                "INSERT INTO jobs(id, kind, state, spec, revision, write_root, pinned_sha, created, updated, parent_id, relation)"
                " VALUES(?, ?, 'draft', ?, ?, ?, ?, ?, ?, ?, ?)",
                (spec["id"], spec["kind"], json.dumps(spec, sort_keys=True), spec.get("revision", 1),
                 spec.get("write_root"), pinned_sha, now, now, str(parent_id or ""), str(relation or "")))
            ev = {"kind": spec["kind"]}
            if parent_id:
                ev["parent_id"] = str(parent_id)
            if relation:
                ev["relation"] = str(relation)
            self._event("job-added", spec["id"], ev, now)

    def job(self, job_id):
        row = self.db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return _job(row) if row else None

    def children(self, job_id):
        rows = self.db.execute("SELECT * FROM jobs WHERE parent_id=? ORDER BY created, id", (job_id,)).fetchall()
        return [_job(r) for r in rows]

    def jobs(self, states=None):
        rows = self.db.execute("SELECT * FROM jobs ORDER BY created, id").fetchall()
        return [_job(r) for r in rows if states is None or r["state"] in states]

    def set_state(self, job_id, state, detail="", **fields):
        if state in TERMINAL:
            raise LedgerError(f"{state} is terminal: use finish() with a receipt")
        with self._tx():
            self._move(job_id, state, detail, fields)

    def finish(self, job_id, state, receipt, also=None):
        """End a job with its receipt. also(), if given, runs last inside the same write transaction: the job ends
        only if it returns, and it runs only if the job could end, so two callers racing never both run it."""
        if state not in TERMINAL:
            raise LedgerError(f"{state} is not a terminal state")
        missing = [k for k in RECEIPT_KEYS if k not in receipt]
        if missing:
            raise LedgerError(f"receipt for {job_id} lacks {', '.join(missing)}")
        rec = dict(receipt)
        if rec.get("duration_s") is None and isinstance(rec.get("started"), (int, float)) and isinstance(rec.get("ended"), (int, float)):
            rec["duration_s"] = round(max(0.0, float(rec["ended"]) - float(rec["started"])), 3)
        with self._tx():
            self._move(job_id, state, rec.get("detail", ""), {})
            self.db.execute("INSERT INTO receipts(job, state, data, ts) VALUES(?, ?, ?, ?)",
                            (job_id, state, json.dumps(rec, sort_keys=True), self.clock()))
            if also is not None:
                also()

    def receipt(self, job_id):
        row = self.db.execute("SELECT data FROM receipts WHERE job=?", (job_id,)).fetchone()
        return json.loads(row["data"]) if row else None

    def heartbeat(self, job_id):
        now = self.clock()
        self.db.execute("UPDATE jobs SET heartbeat=?, updated=? WHERE id=?", (now, now, job_id))

    def _move(self, job_id, state, detail, fields):
        row = self.db.execute("SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise LedgerError(f"no job {job_id}")
        old = row["state"]
        if state not in TRANSITIONS.get(old, ()):
            raise LedgerError(f"{job_id}: {old} -> {state} is not allowed")
        bad = set(fields) - _JOB_FIELDS
        if bad:
            raise LedgerError(f"unknown job fields {sorted(bad)}")
        now = self.clock()
        sets = ", ".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE jobs SET state=?, detail=?, updated=?{', ' + sets if sets else ''} WHERE id=?",
                        (state, detail, now, *fields.values(), job_id))
        if old != state:
            self._event("state", job_id, {"from": old, "to": state, "detail": detail}, now)

    # events
    def event(self, kind, job=None, **data):
        self._event(kind, job, data, self.clock())

    def _event(self, kind, job, data, ts):
        self.db.execute("INSERT INTO events(ts, job, kind, data) VALUES(?, ?, ?, ?)",
                        (ts, job, kind, json.dumps(data, sort_keys=True)))

    def events(self, job=None, since=0, limit=200):
        q, args = "SELECT * FROM events WHERE seq>?", [since]
        if job is not None:
            q, args = q + " AND job=?", args + [job]
        rows = self.db.execute(q + " ORDER BY seq LIMIT ?", (*args, limit)).fetchall()
        return [{**dict(r), "data": json.loads(r["data"])} for r in rows]

    def launches_since(self, route_prefix: str, since: float) -> list[float]:
        rows = self.db.execute(
            "SELECT e.ts, e.data, j.route FROM events e JOIN jobs j ON j.id=e.job "
            "WHERE e.kind='state' AND e.ts>=? ORDER BY e.ts, e.seq", (since,))
        return [r["ts"] for r in rows if (r["route"] or "").startswith(route_prefix)
                and json.loads(r["data"]).get("to") == "running"]

    # owned stops and pauses: scope is "*", "job:<id>" or "route:<name>"; only the owner lifts its own entries
    def stop(self, owner, reason, scope="*", kind="stop"):
        if not owner.strip() or not reason.strip():
            raise LedgerError("a stop or pause needs an owner and a reason")
        now = self.clock()
        with self._tx():
            cur = self.db.execute("INSERT INTO stops(scope, kind, owner, reason, created) VALUES(?, ?, ?, ?, ?)",
                                  (scope, kind, owner, reason, now))
            self._event(kind, None, {"scope": scope, "owner": owner, "reason": reason}, now)
        return cur.lastrowid

    def lift(self, owner, scope="*", kind=None):
        now = self.clock()
        q = "UPDATE stops SET lifted=?, lifted_by=? WHERE lifted IS NULL AND owner=? AND scope=?"
        args = [now, owner, owner, scope]
        if kind:
            q, args = q + " AND kind=?", args + [kind]
        with self._tx():
            n = self.db.execute(q, args).rowcount
            if n:
                self._event("lift", None, {"scope": scope, "owner": owner, "count": n}, now)
        return n

    def active_stops(self):
        rows = self.db.execute("SELECT * FROM stops WHERE lifted IS NULL ORDER BY id").fetchall()
        return [dict(r) for r in rows]

    def blocking(self, kind, job=None, route=None):
        """The first active stop or pause of `kind` that applies globally, to the job, or to its route."""
        scopes = {"*"} | ({f"job:{job}"} if job else set()) | ({f"route:{route}"} if route else set())
        for s in self.active_stops():
            if s["kind"] == kind and s["scope"] in scopes:
                return s
        return None

    # operator inbox
    def inbox_add(self, kind, action, job=None, detail=""):
        """Return (id, created). An open item with the same kind, action and job is reused, not duplicated."""
        with self._tx():
            row = self.db.execute(
                "SELECT id FROM inbox WHERE resolved IS NULL AND kind=? AND action=? AND job IS ?",
                (kind, action, job)).fetchone()
            if row:
                return row["id"], False
            now = self.clock()
            cur = self.db.execute("INSERT INTO inbox(kind, job, action, detail, created) VALUES(?, ?, ?, ?, ?)",
                                  (kind, job, action, detail, now))
            self._event("inbox", job, {"kind": kind, "action": action}, now)
        return cur.lastrowid, True

    def inbox(self, open_only=True):
        q = "SELECT * FROM inbox" + (" WHERE resolved IS NULL" if open_only else "") + " ORDER BY id"
        return [dict(r) for r in self.db.execute(q).fetchall()]

    def inbox_resolve(self, item_id, resolution):
        with self._tx():
            n = self.db.execute("UPDATE inbox SET resolved=?, resolution=? WHERE id=? AND resolved IS NULL",
                                (self.clock(), resolution, item_id)).rowcount
            if not n:
                raise LedgerError(f"no open inbox item {item_id}")
            self._event("inbox-resolved", None, {"id": item_id, "resolution": resolution}, self.clock())

    # routes: backoff and limits; an event only when health flips, so one failure episode is one line
    def route(self, name):
        row = self.db.execute("SELECT * FROM routes WHERE route=?", (name,)).fetchone()
        return dict(row) if row else {"route": name, "healthy": 1, "failures": 0, "next_try": 0.0,
                                      "last_status": "", "retry_after": None, "updated": 0.0}

    def route_fail(self, name, status, retry_after=None):
        now = self.clock()
        with self._tx():
            r = self.route(name)
            failures = r["failures"] + 1
            wait = BACKOFF[min(failures, len(BACKOFF)) - 1]
            if retry_after:
                wait = max(wait, float(retry_after))
            self.db.execute(
                "INSERT OR REPLACE INTO routes(route, healthy, failures, next_try, last_status, retry_after, updated)"
                " VALUES(?, 0, ?, ?, ?, ?, ?)", (name, failures, now + wait, status, retry_after, now))
            if r["healthy"]:
                self._event("route-down", None, {"route": name, "status": status}, now)
        return self.route(name)

    def route_ok(self, name):
        now = self.clock()
        with self._tx():
            r = self.route(name)
            self.db.execute(
                "INSERT OR REPLACE INTO routes(route, healthy, failures, next_try, last_status, retry_after, updated)"
                " VALUES(?, 1, 0, 0, 'ok', NULL, ?)", (name, now))
            if not r["healthy"]:
                self._event("route-up", None, {"route": name, "after_failures": r["failures"]}, now)

    def routes(self):
        return [dict(r) for r in self.db.execute("SELECT * FROM routes ORDER BY route").fetchall()]


class _Tx:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        self.db.execute("BEGIN IMMEDIATE")

    def __exit__(self, exc_type, *_):
        self.db.execute("ROLLBACK" if exc_type else "COMMIT")


def _job(row):
    d = dict(row)
    d["spec"] = json.loads(d["spec"])
    return d
