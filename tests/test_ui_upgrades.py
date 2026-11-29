"""Regression tests for Slice 3: canonical status pills, inline / filter, RESULT.json card,
per-file collapsible diff viewer, timeline durations & hooks, scoped approval cards,
searchable ? shortcuts, and POST /job/kill + /job/fork."""
import json
import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from rh import contract, dashboard, ledger, serve
from rh.supervisor import Supervisor

NOW = 1_760_000_000.0
TOKEN = "test-token-slice3"


def _base_view(**extra):
    v = {
        "supervisor": {"pid": 123, "age_s": 5},
        "stops": [],
        "routes": [],
        "live": [],
        "not_started": [],
        "inbox": [],
        "last_24h": {},
        "recent": [],
        "meta": {},
        "settled": [],
        "can_add": True,
        "seats": [],
        "theme": "plain",
    }
    v.update(extra)
    return v


class DashboardUpgradeTests(unittest.TestCase):
    def test_sidebar_has_inline_filter_and_rows_carry_canonical_pill(self):
        v = _base_view(
            live=[{"id": "j-run", "state": "running", "pill": "running", "paused": False, "detail": "working", "external_id": "1"}],
            not_started=[{"id": "j-hold", "state": "held", "pill": "blocked", "paused": False, "detail": "needs card", "external_id": None}],
            recent=[{"id": "j-done", "state": "done", "pill": "passed", "paused": False, "detail": "ok", "external_id": None}],
            meta={
                "j-run": {"brief": "Run benchmarks", "kind": "local-shell", "created": NOW - 60},
                "j-hold": {"brief": "Deploy check", "kind": "local-shell", "created": NOW - 120},
                "j-done": {"brief": "Fix tests", "kind": "local-shell", "created": NOW - 300},
            },
        )
        html = dashboard.render(v, NOW, token=TOKEN)
        self.assertIn('data-lane-filter', html)
        self.assertIn('data-pill="running"', html)
        self.assertIn('data-pill="blocked"', html)
        self.assertIn('data-pill="passed"', html)

    def test_job_detail_renders_result_card_per_file_diff_timeline_deltas_and_hooks(self):
        job = {
            "id": "j-cloud",
            "kind": "codex-cloud",
            "state": "blocked",
            "revision": 2,
            "parent_id": "j-prev",
            "relation": "fork",
            "pinned_sha": "a" * 40,
            "detail": "refused: policy denied",
            "started": NOW - 125,
            "created": NOW - 150,
            "updated": NOW - 10,
            "spec": {
                "id": "j-cloud",
                "kind": "codex-cloud",
                "brief": "Audit settings",
                "permission_mode": "plan",
                "write_root": "runs/j-cloud/",
                "write_paths": [],
                "prior": "j-prev",
                "changed": "forked to plan mode",
            },
        }
        receipt = {
            "route": "codex-cloud",
            "checks": [{"cmd": "pytest -q", "exit": 0, "where": "cloud"}],
            "model_requested": "gpt-6.1-sol",
            "model_served": "gpt-6.1-sol",
            "started": NOW - 125,
            "ended": NOW - 10,
            "duration_s": 115.0,
            "turns": 3,
            "input_tokens": 1200,
            "output_tokens": 400,
            "cost_usd": 0.03,
            "refusals": ["policy refused write"],
        }
        diff_files = [
            {"path": "rh/a.py", "added": 2, "deleted": 1, "binary": False, "lines": 5, "truncated": False,
             "body": "diff --git a/rh/a.py b/rh/a.py\n@@ -1 +1,2 @@\n-x\n+y\n+z"},
            {"path": "rh/b.py", "added": 1, "deleted": 0, "binary": False, "lines": 3, "truncated": False,
             "body": "diff --git a/rh/b.py b/rh/b.py\n@@ -1 +1 @@\n+w"},
        ]
        result_doc = {
            "job": "j-cloud",
            "state": "blocked",
            "head": "a" * 40,
            "summary": "Stopped at refusal",
            "checks": [{"cmd": "pytest -q", "exit": 0}],
            "outputs": ["runs/j-cloud/RESULT.json"],
            "refusals": ["policy refused write"],
        }
        events = [
            {"seq": 1, "ts": NOW - 150, "job": "j-cloud", "kind": "job-added", "data": {"kind": "codex-cloud"}},
            {"seq": 2, "ts": NOW - 140, "job": "j-cloud", "kind": "hook",
             "data": {"event": "pre_launch", "hook": "guard", "ok": True, "exit": 0, "note": "checked"}},
            {"seq": 3, "ts": NOW - 125, "job": "j-cloud", "kind": "state",
             "data": {"from": "ready", "to": "running", "detail": "launched"}},
            {"seq": 4, "ts": NOW - 10, "job": "j-cloud", "kind": "state",
             "data": {"from": "running", "to": "blocked", "detail": "refused"}},
        ]
        v = _base_view(
            recent=[{"id": "j-cloud", "state": "blocked", "pill": "blocked", "paused": False, "detail": "refused", "external_id": None}],
            meta={"j-cloud": {"brief": "Audit settings", "kind": "codex-cloud", "created": NOW - 150}},
            open={
                "job": job,
                "receipt": receipt,
                "events": events,
                "result_doc": result_doc,
                "diff_files": diff_files,
                "children": ["j-child"],
                "log": "",
                "log_cut": False,
            },
        )
        html = dashboard.render(v, NOW, token=TOKEN)
        # Canonical pill badge
        self.assertIn('class="pill pill-blocked"', html)
        # Structured RESULT.json card with refusal callout and head match
        self.assertIn('data-region="j-result-doc"', html)
        self.assertIn("policy refused write", html)
        self.assertIn("Pinned head matches", html)
        # Per-file collapsible inline diff viewer with jump targets
        self.assertIn('data-region="j-diff"', html)
        self.assertIn("rh/a.py", html)
        self.assertIn("rh/b.py", html)
        self.assertIn('data-jump', html)
        # Usage accounting and lineage in properties/receipt
        self.assertIn("3 turns", html)
        self.assertIn("j-prev", html)
        self.assertIn("j-child", html)
        self.assertIn("plan", html)
        # Hook verdict + elapsed phase delta in timeline
        self.assertIn("Hook pre_launch", html)
        self.assertIn("+15s", html)

    def test_running_local_job_has_scoped_kill_approval_card_and_shortcuts_searchable(self):
        job = {
            "id": "j-live",
            "kind": "local-shell",
            "state": "running",
            "route": "local-shell",
            "external_id": "4242",
            "revision": 1,
            "started": NOW - 30,
            "created": NOW - 35,
            "updated": NOW - 5,
            "detail": "pid 4242",
            "spec": {"id": "j-live", "kind": "local-shell", "brief": "Run long task", "command": ["sleep", "60"]},
        }
        v = _base_view(
            live=[{"id": "j-live", "state": "running", "pill": "running", "paused": False, "detail": "pid 4242", "external_id": "4242"}],
            meta={"j-live": {"brief": "Run long task", "kind": "local-shell", "created": NOW - 35}},
            open={"job": job, "receipt": None, "events": [], "log": "working\n", "log_cut": False},
        )
        html = dashboard.render(v, NOW, token=TOKEN)
        self.assertIn('action="/job/kill"', html)
        self.assertIn("SIGTERM", html)
        # Searchable ? shortcuts dialog includes / and [ / ]
        self.assertIn('data-keys-filter', html)
        self.assertIn("<kbd>/</kbd>", html)
        self.assertIn("<kbd>[ / ]</kbd>", html)

    def test_plain_css_respects_200_line_ceiling_and_dark_mode(self):
        css = (Path(__file__).resolve().parents[1] / "rh" / "web" / "plain.css").read_text(encoding="utf-8")
        self.assertLessEqual(css.count("\n"), 200)
        self.assertIn("prefers-color-scheme: dark", css)
        for bad in ("url(", "gradient", "blur", "animation", "@keyframes", "@font-face", "transition", "backdrop"):
            self.assertNotIn(bad, css)


class ServeKillAndForkEndpointTests(unittest.TestCase):
    def test_post_job_kill_and_fork_endpoints(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            cfg = {
                "home": str(home),
                "repo": {"path": str(Path(__file__).resolve().parents[1])},
                "cloud": {"env_id": "", "branch": "main", "codex": "codex", "route": "cli",
                          "launches_per_tick": 1, "probe_timeout": 60, "changes_ttl_min": 120,
                          "min_gap_s": 60, "max_per_hour": 20},
                "lease": {"lock": str(home / "leases" / "heavy.lock"), "max_load": 100.0, "max_wait": 5},
                "notify": {"command": []},
                "supervisor": {"interval": 60},
                "appearance": {"theme": "plain"},
                "composer": {"hidden_models": []},
                "swarm": {"models": [], "judge": "", "check": ""},
            }
            led = ledger.Ledger(home / "ledger.db")
            spec = contract.normalize({
                "id": "web-sleeper",
                "kind": "local-shell",
                "brief": "Wait until killed",
                "command": [sys.executable, "-c", "import time; time.sleep(30)"],
            })
            led.add_job(spec)
            sup = Supervisor(led, cfg)
            sup.tick()
            self.assertEqual(led.job("web-sleeper")["state"], "running")
            led.close()

            tok = "slice3-http-token"
            srv, url = serve.make_server(cfg, port=0, token=tok, checks=False)
            import threading
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base = url.split("?", 1)[0].rstrip("/")
                # Kill via POST /job/kill
                body = urlencode({"t": tok, "job": "web-sleeper", "reason": "stopped in browser"}).encode()
                req = Request(f"{base}/job/kill", data=body, method="POST",
                              headers={"Origin": base, "Content-Type": "application/x-www-form-urlencoded"})
                with urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)

                # Fork via POST /job/fork
                body2 = urlencode({"t": tok, "job": "web-sleeper", "changed": "retry from web"}).encode()
                req2 = Request(f"{base}/job/fork", data=body2, method="POST",
                               headers={"Origin": base, "Content-Type": "application/x-www-form-urlencoded"})
                with urlopen(req2, timeout=5) as resp2:
                    self.assertEqual(resp2.status, 200)

                led = ledger.Ledger(home / "ledger.db")
                self.assertEqual(led.job("web-sleeper")["state"], "cancelled")
                kids = led.children("web-sleeper")
                self.assertEqual(len(kids), 1)
                self.assertEqual(kids[0]["relation"], "fork")
                led.close()
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
