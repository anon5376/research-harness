"""Regression tests for Slice 2: ledger lineage migration, local_shell.terminate,
rh job kill, rh logs --json (stream-json), rh job fork/resume, and supervisor lifecycle hooks."""
import io
import json
import os
import signal
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from rh import cli, contract, ledger
from rh.adapters import local_shell
from rh.supervisor import Supervisor
from tests.test_lease import wait_for


def _cfg(home: Path, repo: Path):
    return {
        "home": str(home),
        "repo": {"path": str(repo)},
        "cloud": {"env_id": "", "branch": "main", "codex": "codex", "route": "cli",
                  "launches_per_tick": 1, "probe_timeout": 60, "changes_ttl_min": 120,
                  "min_gap_s": 60, "max_per_hour": 20},
        "lease": {"lock": str(home / "leases" / "heavy.lock"), "max_load": 100.0, "max_wait": 5},
        "notify": {"command": []},
        "supervisor": {"interval": 60},
    }


class LedgerMigrationTests(unittest.TestCase):
    def test_older_ledger_migrates_parent_id_and_relation_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "ledger.db"
            conn = sqlite3.connect(str(db_path))
            conn.executescript("""
                CREATE TABLE jobs(
                  id TEXT PRIMARY KEY, kind TEXT NOT NULL, state TEXT NOT NULL, spec TEXT NOT NULL,
                  revision INTEGER NOT NULL DEFAULT 1, write_root TEXT, route TEXT, external_id TEXT,
                  external_url TEXT, pinned_sha TEXT, detail TEXT NOT NULL DEFAULT '',
                  heartbeat REAL, started REAL, created REAL NOT NULL, updated REAL NOT NULL);
            """)
            conn.close()

            led = ledger.Ledger(db_path)
            try:
                cols = {r[1] for r in led.db.execute("PRAGMA table_info(jobs)")}
                self.assertIn("parent_id", cols)
                self.assertIn("relation", cols)
                spec1 = contract.normalize({"id": "j1", "kind": "local-shell", "brief": "parent", "command": ["true"]})
                spec2 = contract.normalize({"id": "j2", "kind": "local-shell", "brief": "child", "command": ["true"]})
                led.add_job(spec1)
                led.add_job(spec2, parent_id="j1", relation="fork")
                self.assertEqual(led.job("j2")["parent_id"], "j1")
                self.assertEqual(led.job("j2")["relation"], "fork")
                self.assertEqual([c["id"] for c in led.children("j1")], ["j2"])
            finally:
                led.close()


class RunControlAndLogsTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "POSIX process groups")
    def test_refused_group_signal_stops_without_a_pid_fallback(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(local_shell, "_alive", return_value=True), \
                patch.object(os, "killpg", side_effect=PermissionError("denied")) as group_signal, \
                patch.object(os, "kill") as pid_signal:
            with self.assertRaises(PermissionError):
                local_shell.terminate(Path(tmp), 123, grace=0)
            group_signal.assert_called_once_with(123, signal.SIGTERM)
            pid_signal.assert_not_called()
            self.assertFalse((Path(tmp) / "exit").exists())

    @unittest.skipIf(os.name == "nt", "POSIX process groups")
    def test_terminate_waits_for_a_child_that_ignores_term(self):
        import fcntl

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cmd = [sys.executable, "-c",
                   "import fcntl, signal, time; from pathlib import Path; "
                   "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                   "f = open('writing', 'w'); fcntl.flock(f, fcntl.LOCK_EX); "
                   "Path('ready').touch(); end = time.monotonic() + 10\n"
                   "while not Path('release').exists() and time.monotonic() < end: time.sleep(.02)"]
            pid = local_shell.start(root, root, cmd)
            try:
                self.assertTrue(wait_for((root / "ready").is_file, 5))
                self.assertTrue(local_shell.terminate(root, pid, grace=0.1)["killed"])
                with (root / "writing").open() as handle:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                (root / "release").touch()
                wait_for(lambda: local_shell.poll(root, pid)["state"] in ("exited", "vanished"), 5)

    def test_kill_terminates_live_local_job_and_records_cancelled_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            old_env = os.environ.get("RH_HOME")
            os.environ["RH_HOME"] = str(home)
            try:
                led = ledger.Ledger(home / "ledger.db")
                spec = contract.normalize({
                    "id": "sleeper",
                    "kind": "local-shell",
                    "brief": "Long running sleep",
                    "command": [sys.executable, "-c", "import time; print('tick', flush=True); time.sleep(30)"],
                })
                led.add_job(spec)
                led.close()

                cfg = _cfg(home, Path(tmp))
                led = ledger.Ledger(home / "ledger.db")
                sup = Supervisor(led, cfg)
                sup.tick()
                j = led.job("sleeper")
                self.assertEqual(j["state"], "running")
                pid = int(j["external_id"])
                self.assertTrue(wait_for(lambda: "tick" in local_shell.tail(home / "jobs" / "sleeper"), 5))
                terminate = local_shell.terminate

                def stop_while_polling(*args):
                    outcome = terminate(*args)
                    # The independent supervisor polls after the signal but before the CLI saves its receipt.
                    sup.tick()
                    return outcome

                buf = io.StringIO()
                with redirect_stdout(buf), patch.object(local_shell, "terminate", side_effect=stop_while_polling):
                    rc = cli.main(["job", "kill", "sleeper", "--reason", "stop runaway"])
                self.assertEqual(rc, 0)
                self.assertIn("killed sleeper", buf.getvalue())

                j2 = led.job("sleeper")
                rec = led.receipt("sleeper")
                self.assertEqual(led.inbox(), [])
                led.close()
                self.assertEqual(j2["state"], "cancelled")
                self.assertTrue(rec.get("killed"))
                self.assertFalse(local_shell._alive(pid))
            finally:
                if old_env is None:
                    os.environ.pop("RH_HOME", None)
                else:
                    os.environ["RH_HOME"] = old_env

    def test_logs_stream_json_and_fork_and_resume_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            old_env = os.environ.get("RH_HOME")
            os.environ["RH_HOME"] = str(home)
            try:
                led = ledger.Ledger(home / "ledger.db")
                spec = contract.normalize({
                    "id": "demo",
                    "kind": "local-shell",
                    "brief": "Say hello",
                    "command": [sys.executable, "-c", "print('line-1'); print('line-2')"],
                })
                led.add_job(spec)
                sup = Supervisor(led, _cfg(home, Path(tmp)))
                sup.tick()
                for _ in range(30):
                    time.sleep(0.05)
                    sup.tick()
                    if led.job("demo")["state"] == "done":
                        break
                self.assertEqual(led.job("demo")["state"], "done")
                led.close()

                # rh logs demo --json (stream-json NDJSON)
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli.main(["logs", "demo", "--json"])
                self.assertEqual(rc, 0)
                records = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
                types = {r["type"] for r in records}
                self.assertIn("event", types)
                self.assertIn("log", types)
                self.assertIn("result", types)
                log_lines = [r["line"] for r in records if r["type"] == "log"]
                self.assertIn("line-1", log_lines)
                self.assertIn("line-2", log_lines)
                result_rec = next(r for r in records if r["type"] == "result")
                self.assertEqual(result_rec["pill"], "passed")

                # rh job fork demo --id demo-fork --changed "try branch"
                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    rc2 = cli.main(["job", "fork", "demo", "--id", "demo-fork", "--changed", "try branch"])
                self.assertEqual(rc2, 0)

                # rh job resume demo --id demo-resume --changed "continue"
                buf3 = io.StringIO()
                with redirect_stdout(buf3):
                    rc3 = cli.main(["job", "resume", "demo", "--id", "demo-resume", "--changed", "continue"])
                self.assertEqual(rc3, 0)

                led = ledger.Ledger(home / "ledger.db")
                fjob = led.job("demo-fork")
                rjob = led.job("demo-resume")
                led.close()
                self.assertEqual(fjob["parent_id"], "demo")
                self.assertEqual(fjob["relation"], "fork")
                self.assertEqual(fjob["revision"], 2)
                self.assertEqual(fjob["spec"]["prior"], "demo")
                self.assertEqual(rjob["parent_id"], "demo")
                self.assertEqual(rjob["relation"], "resume")
            finally:
                if old_env is None:
                    os.environ.pop("RH_HOME", None)
                else:
                    os.environ["RH_HOME"] = old_env

    def test_supervisor_pre_launch_hook_veto_holds_job_and_no_hooks_bypasses(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            veto = "import sys; sys.stderr.write('blocked by pre_launch guard'); sys.exit(2)"
            (home / "hooks.toml").write_text(
                f'[[hooks]]\nevent = "pre_launch"\ncommand = {json.dumps([sys.executable, "-c", veto])}\n',
                encoding="utf-8",
            )
            led = ledger.Ledger(home / "ledger.db")
            spec = contract.normalize({
                "id": "guarded", "kind": "local-shell", "brief": "Run gated work",
                "command": [sys.executable, "-c", "print('ok')"],
            })
            led.add_job(spec)
            sup = Supervisor(led, _cfg(home, Path(tmp)))
            sup.tick()
            j = led.job("guarded")
            self.assertEqual(j["state"], "held")
            self.assertIn("blocked by pre_launch guard", j["detail"])
            self.assertTrue(any(e["kind"] == "hook" for e in led.events("guarded")))

            # With no_hooks=True, it bypasses the hook and launches
            sup_bypass = Supervisor(led, _cfg(home, Path(tmp)), no_hooks=True)
            sup_bypass.tick()
            j2 = led.job("guarded")
            self.assertEqual(j2["state"], "running")
            led.close()


if __name__ == "__main__":
    unittest.main()
