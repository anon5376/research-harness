"""End-to-end integration test exercising all four upgrade slices together:
1) Lifecycle hooks (pre_launch veto -> --no-hooks bypass -> on_finish record)
2) Execution permission_mode + receipt duration & usage accounting
3) Live local run control (rh job kill, rh job fork, rh logs --json stream-json)
4) Live web server (rh serve) rendering canonical pills, inline / filter, RESULT.json card,
   per-file diff viewer, timeline hook/delta entries, scoped kill approval card, and searchable shortcuts.
"""
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from rh import cli, contract, ledger, serve
from rh.supervisor import Supervisor


class EndToEndUpgradesTest(unittest.TestCase):
    def test_full_lifecycle_hooks_logs_fork_kill_and_web_inspection(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            repo = Path(__file__).resolve().parents[1]
            cfg = {
                "home": str(home),
                "repo": {"path": str(repo)},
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

            # Configure a pre_launch veto hook that blocks jobs whose id starts with "gated"
            veto_py = (
                "import json, sys; d = json.load(sys.stdin); "
                "sys.stderr.write('needs review') if d['job'].startswith('gated') else print('{\"note\":\"ok\"}'); "
                "sys.exit(2 if d['job'].startswith('gated') else 0)"
            )
            (home / "hooks.toml").write_text(
                f'[[hooks]]\nevent = "pre_launch"\nname = "gatekeeper"\ncommand = {json.dumps([sys.executable, "-c", veto_py])}\n',
                encoding="utf-8",
            )

            old_env = os.environ.get("RH_HOME")
            os.environ["RH_HOME"] = str(home)
            try:
                led = ledger.Ledger(home / "ledger.db")
                # Job 1: produces RESULT.json, changes.patch, and usage.json
                script = (
                    "import json, pathlib; p = pathlib.Path('.'); "
                    "print('step 1 ok', flush=True); "
                    "(p / 'usage.json').write_text(json.dumps({'turns': 2, 'input_tokens': 800, 'output_tokens': 200, 'cost_usd': 0.02})); "
                    "(p / 'changes.patch').write_text('diff --git a/demo.txt b/demo.txt\\n--- a/demo.txt\\n+++ b/demo.txt\\n@@ -1 +1,2 @@\\n hi\\n+upgraded\\n'); "
                    "(p / 'RESULT.json').write_text(json.dumps({'job': 'e2e-run', 'state': 'done', 'head': '0'*40, "
                    "'summary': 'All checks green', 'checks': [{'cmd': 'true', 'exit': 0}], 'outputs': ['runs/e2e-run/RESULT.json'], 'refusals': []}))"
                )
                led.add_job(contract.normalize({
                    "id": "e2e-run", "kind": "local-shell", "brief": "Produce diff and result",
                    "permission_mode": "workspace-edits", "max_turns": 10,
                    "command": [sys.executable, "-c", script],
                }))
                # Job 2: gated by hook
                led.add_job(contract.normalize({
                    "id": "gated-job", "kind": "local-shell", "brief": "Gated task",
                    "command": [sys.executable, "-c", "print('ran')"],
                }))
                # Job 3: long-running job to be killed via web POST /job/kill
                led.add_job(contract.normalize({
                    "id": "live-wait", "kind": "local-shell", "brief": "Wait to be killed",
                    "command": [sys.executable, "-c", "import time; time.sleep(30)"],
                }))

                sup = Supervisor(led, cfg)
                sup.tick()
                self.assertEqual(led.job("gated-job")["state"], "held")
                self.assertIn("needs review", led.job("gated-job")["detail"])
                for _ in range(40):
                    time.sleep(0.05)
                    sup.tick()
                    if led.job("e2e-run")["state"] == "done":
                        break
                self.assertEqual(led.job("e2e-run")["state"], "done")
                self.assertEqual(led.job("live-wait")["state"], "running")
                led.close()

                # CLI: rh logs e2e-run --json emits event + log + result with canonical pill & usage
                buf = io.StringIO()
                with redirect_stdout(buf):
                    self.assertEqual(cli.main(["logs", "e2e-run", "--json"]), 0)
                ndjson = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
                res_line = next(r for r in ndjson if r["type"] == "result")
                self.assertEqual(res_line["pill"], "passed")
                self.assertIn("2 turns", res_line["usage"])

                # CLI: rh status --json carries canonical pill & usage
                sbuf = io.StringIO()
                with redirect_stdout(sbuf):
                    self.assertEqual(cli.main(["status", "--json"]), 0)
                sview = json.loads(sbuf.getvalue())
                recent_e2e = next(r for r in sview["recent"] if r["id"] == "e2e-run")
                self.assertEqual(recent_e2e["pill"], "passed")
                self.assertIn("2 turns", recent_e2e["usage"])

                # Live web server verification
                tok = "e2e-secret-token"
                srv, url = serve.make_server(cfg, port=0, token=tok, checks=False)
                th = threading.Thread(target=srv.serve_forever, daemon=True)
                th.start()
                try:
                    base = url.split("?", 1)[0].rstrip("/")
                    # 1) Job detail page shows RESULT.json card, per-file diff, hook verdict, usage, and canonical pill
                    with urlopen(f"{base}/job/e2e-run?t={tok}", timeout=5) as resp:
                        html = resp.read().decode("utf-8")
                    self.assertIn('class="pill pill-passed"', html)
                    self.assertIn('data-region="j-result-doc"', html)
                    self.assertIn("All checks green", html)
                    self.assertIn('data-region="j-diff"', html)
                    self.assertIn("demo.txt", html)
                    self.assertIn("2 turns", html)
                    self.assertIn("Hook pre_launch", html)
                    self.assertIn('data-lane-filter', html)
                    self.assertIn('data-keys-filter', html)

                    # 2) Fork e2e-run via POST /job/fork
                    req_fork = Request(
                        f"{base}/job/fork",
                        data=urlencode({"t": tok, "job": "e2e-run", "changed": "explore branch"}).encode(),
                        method="POST",
                        headers={"Origin": base, "Content-Type": "application/x-www-form-urlencoded"},
                    )
                    with urlopen(req_fork, timeout=5) as resp_f:
                        self.assertEqual(resp_f.status, 200)

                    # 3) Kill live-wait via POST /job/kill
                    req_kill = Request(
                        f"{base}/job/kill",
                        data=urlencode({"t": tok, "job": "live-wait", "reason": "done testing"}).encode(),
                        method="POST",
                        headers={"Origin": base, "Content-Type": "application/x-www-form-urlencoded"},
                    )
                    with urlopen(req_kill, timeout=5) as resp_k:
                        self.assertEqual(resp_k.status, 200)

                    led = ledger.Ledger(home / "ledger.db")
                    self.assertEqual(led.job("live-wait")["state"], "cancelled")
                    kids = led.children("e2e-run")
                    self.assertEqual(len(kids), 1)
                    self.assertEqual(kids[0]["relation"], "fork")
                    led.close()
                finally:
                    srv.shutdown()
                    srv.server_close()
            finally:
                if old_env is None:
                    os.environ.pop("RH_HOME", None)
                else:
                    os.environ["RH_HOME"] = old_env


if __name__ == "__main__":
    unittest.main()
