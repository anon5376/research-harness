"""Regression tests for Slice 1: shared status/duration/diff formatters, lifecycle hooks,
permission modes, and turn/token/cost receipt accounting."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from rh import collect, contract, goals


class FormatTests(unittest.TestCase):
    def test_canonical_status_pills_cover_all_ledger_states(self):
        from rh import format as fmt
        from rh.ledger import STATES

        valid_pills = {"queued", "running", "blocked", "passed", "failed"}
        for state in STATES:
            pill = fmt.status_pill(state)
            self.assertIn(pill, valid_pills, f"unexpected pill for {state}: {pill}")
        self.assertEqual(fmt.status_pill("draft"), "queued")
        self.assertEqual(fmt.status_pill("ready"), "queued")
        self.assertEqual(fmt.status_pill("waiting"), "queued")
        self.assertEqual(fmt.status_pill("launching"), "queued")
        self.assertEqual(fmt.status_pill("running"), "running")
        self.assertEqual(fmt.status_pill("collecting"), "running")
        self.assertEqual(fmt.status_pill("handoff"), "running")
        self.assertEqual(fmt.status_pill("held"), "blocked")
        self.assertEqual(fmt.status_pill("blocked"), "blocked")
        self.assertEqual(fmt.status_pill("stalled"), "blocked")
        self.assertEqual(fmt.status_pill("capacity"), "blocked")
        self.assertEqual(fmt.status_pill("done"), "passed")
        self.assertEqual(fmt.status_pill("failed"), "failed")
        self.assertEqual(fmt.status_pill("no_result"), "failed")
        self.assertEqual(fmt.status_pill("cancelled"), "failed")

    def test_format_duration_and_usage(self):
        from rh import format as fmt

        self.assertEqual(fmt.format_duration(0), "0s")
        self.assertEqual(fmt.format_duration(42), "42s")
        self.assertEqual(fmt.format_duration(125), "2m 5s")
        self.assertEqual(fmt.format_duration(3665), "1h 1m")
        self.assertEqual(fmt.format_usage({}), "")
        self.assertEqual(
            fmt.format_usage({"turns": 4, "input_tokens": 1500, "output_tokens": 320, "cost_usd": 0.042}),
            "4 turns · 1.5k/320 tok · $0.042",
        )
        self.assertEqual(fmt.format_usage({"turns": 1}), "1 turn")

    def test_parse_diff_files_handles_multi_file_and_binary(self):
        from rh import format as fmt

        patch = (
            "diff --git a/rh/foo.py b/rh/foo.py\n"
            "index 1111111..2222222 100644\n"
            "--- a/rh/foo.py\n"
            "+++ b/rh/foo.py\n"
            "@@ -1,2 +1,3 @@\n"
            " line1\n"
            "-old\n"
            "+new1\n"
            "+new2\n"
            "diff --git a/img.png b/img.png\n"
            "Binary files /dev/null and b/img.png differ\n"
        )
        files = fmt.parse_diff_files(patch)
        self.assertEqual(len(files), 2)
        self.assertEqual(files[0]["path"], "rh/foo.py")
        self.assertEqual(files[0]["added"], 2)
        self.assertEqual(files[0]["deleted"], 1)
        self.assertFalse(files[0]["binary"])
        self.assertIn("+new1", files[0]["body"])
        self.assertEqual(files[1]["path"], "img.png")
        self.assertTrue(files[1]["binary"])


class HooksTests(unittest.TestCase):
    def _write_hooks(self, home: Path, toml_text: str):
        (home / "hooks.toml").write_text(toml_text, encoding="utf-8")

    def test_hook_allow_and_exit2_veto_and_matcher(self):
        from rh import hooks

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            py = sys.executable
            veto_code = "import json,sys; d=json.load(sys.stdin); sys.stderr.write('policy blocked ' + d['job']); sys.exit(2)"
            allow_code = 'import json; print(json.dumps({"note": "ok"}))'
            self._write_hooks(
                home,
                f'[[hooks]]\nevent = "pre_launch"\nmatch = "local-shell"\n'
                f'command = {json.dumps([py, "-c", veto_code])}\n'
                f'[[hooks]]\nevent = "pre_launch"\nmatch = "codex-cloud"\n'
                f'command = {json.dumps([py, "-c", allow_code])}\n',
            )
            res = hooks.run(home, "pre_launch", {"job": "j1", "kind": "local-shell"}, match_value="local-shell")
            self.assertFalse(res.allowed)
            self.assertIn("policy blocked j1", res.reason)
            self.assertEqual(len(res.records), 1)
            self.assertEqual(res.records[0]["exit"], 2)

            res2 = hooks.run(home, "pre_launch", {"job": "j2", "kind": "codex-cloud"}, match_value="codex-cloud")
            self.assertTrue(res2.allowed)
            self.assertEqual(res2.records[0]["note"], "ok")

    def test_no_hooks_bypass_and_strict_error(self):
        from rh import hooks

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            py = sys.executable
            err_code = "import sys; sys.stderr.write('boom'); sys.exit(1)"
            self._write_hooks(
                home,
                f'[[hooks]]\nevent = "pre_launch"\nstrict = true\n'
                f'command = {json.dumps([py, "-c", err_code])}\n',
            )
            res = hooks.run(home, "pre_launch", {"job": "j1"})
            self.assertFalse(res.allowed)
            self.assertIn("boom", res.reason)

            # Disabled bypass skips hooks cleanly
            bypassed = hooks.run(home, "pre_launch", {"job": "j1"}, disabled=True)
            self.assertTrue(bypassed.allowed)
            self.assertEqual(bypassed.records, [])

            with mock.patch.dict(os.environ, {"RH_NO_HOOKS": "1"}):
                env_bypass = hooks.run(home, "pre_launch", {"job": "j1"})
                self.assertTrue(env_bypass.allowed)
                self.assertEqual(env_bypass.records, [])


class PermissionModeAndAccountingTests(unittest.TestCase):
    def test_contract_validates_permission_mode_and_limits(self):
        spec = contract.normalize({
            "id": "j1",
            "kind": "local-shell",
            "brief": "Inspect repository",
            "command": ["echo", "ok"],
            "permission_mode": "plan",
            "max_turns": 5,
            "max_budget_usd": 0.5,
        })
        self.assertEqual(spec["permission_mode"], "plan")
        self.assertEqual(spec["max_turns"], 5)
        self.assertEqual(spec["max_budget_usd"], 0.5)

        with self.assertRaises(contract.ContractError):
            contract.normalize({
                "id": "j2", "kind": "local-shell", "brief": "bad",
                "command": ["echo", "ok"], "permission_mode": "yolo",
            })
        with self.assertRaises(contract.ContractError):
            contract.normalize({
                "id": "j3", "kind": "local-shell", "brief": "bad",
                "command": ["echo", "ok"], "max_turns": 0,
            })
        with self.assertRaises(contract.ContractError):
            contract.normalize({
                "id": "j4", "kind": "local-shell", "brief": "bad",
                "command": ["echo", "ok"], "max_budget_usd": -1,
            })

    def test_collect_local_plan_mode_rejects_patch_and_records_usage_and_caps(self):
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            # Plan mode rejects a non-empty changes.patch
            (cwd / "changes.patch").write_text("diff --git a/x b/x\n+hi\n", encoding="utf-8")
            job = {
                "id": "j-plan",
                "started": 100.0,
                "spec": contract.normalize({
                    "id": "j-plan", "kind": "local-shell", "brief": "Read only",
                    "command": ["echo", "ok"], "permission_mode": "plan",
                }),
            }
            state, rec = collect.collect_local(job, 0, cwd)
            self.assertEqual(state, "failed")
            self.assertIn("plan mode", rec["detail"])

            # Usage accounting and max_turns cap -> truncated
            (cwd / "changes.patch").unlink()
            (cwd / "usage.json").write_text(json.dumps({
                "turns": 7, "input_tokens": 1000, "output_tokens": 250, "cost_usd": 0.08,
            }), encoding="utf-8")
            job2 = {
                "id": "j-cap",
                "started": 100.0,
                "spec": contract.normalize({
                    "id": "j-cap", "kind": "local-shell", "brief": "Work",
                    "command": ["echo", "ok"], "max_turns": 5,
                }),
            }
            state2, rec2 = collect.collect_local(job2, 0, cwd)
            self.assertEqual(state2, "truncated")
            self.assertIn("max_turns", rec2["detail"])
            self.assertEqual(rec2["turns"], 7)
            self.assertEqual(rec2["cost_usd"], 0.08)

    def test_goals_rollup_aggregates_usage(self):
        jobs = [
            {"id": "g.a", "state": "done", "revision": 1, "detail": "", "spec": {"goal": "g"},
             "receipt": {"duration_s": 12.0, "turns": 2, "cost_usd": 0.03}},
            {"id": "g.b", "state": "done", "revision": 1, "detail": "", "spec": {"goal": "g"},
             "receipt": {"duration_s": 8.0, "turns": 3, "cost_usd": 0.05}},
        ]
        rolled = goals.rollup("g", jobs)
        self.assertEqual(rolled["totals"]["turns"], 5)
        self.assertAlmostEqual(rolled["totals"]["cost_usd"], 0.08)
        self.assertAlmostEqual(rolled["totals"]["duration_s"], 20.0)


if __name__ == "__main__":
    unittest.main()
