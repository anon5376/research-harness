"""Turn a finished worker into one typed end state and a receipt.

Cloud: diff -> scratch worktree at the pinned sha -> custody -> RESULT.json -> local acceptance gate.
Local: exit record -> acceptance gate."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from rh import gitx, protocol

MAX_TEXT = 300
_SCANNER = Path(__file__).resolve().parent / "privacy.py"


def receipt(job, route, checks, **extra):
    spec = job["spec"]
    out = {"route": route, "checks": checks, "model_requested": spec.get("model", {}).get("requested"),
           "model_served": None, "ended": None, "external_id": job.get("external_id"),
           "external_url": job.get("external_url"), "pinned_sha": job.get("pinned_sha"), "started": job.get("started")}
    out.update(extra)
    if out.get("duration_s") is None and isinstance(out.get("started"), (int, float)) and isinstance(out.get("ended"), (int, float)):
        out["duration_s"] = round(max(0.0, float(out["ended"]) - float(out["started"])), 3)
    return out


def _usage_from(path: Path) -> dict:
    """Read optional usage.json (turns, input_tokens, output_tokens, cost_usd) if present."""
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out = {}
    for k in ("turns", "input_tokens", "output_tokens"):
        v = raw.get(k)
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            out[k] = v
    cost = raw.get("cost_usd")
    if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0:
        out["cost_usd"] = round(float(cost), 6)
    return out


def _limit_exceeded(spec: dict, usage: dict) -> str:
    mt = spec.get("max_turns")
    if mt is not None and isinstance(usage.get("turns"), int) and usage["turns"] > mt:
        return f"limit exceeded: max_turns ({usage['turns']} > {mt})"
    mb = spec.get("max_budget_usd")
    if mb is not None and isinstance(usage.get("cost_usd"), (int, float)) and usage["cost_usd"] > mb:
        return f"limit exceeded: max_budget_usd (${usage['cost_usd']:.4f} > ${mb:.4f})"
    return ""


def collect_cloud(job, cloud, repo, home, gate_runner=None):
    """Return (state, receipt). Never raises for worker faults; RouteUnavailable from the diff call propagates."""
    spec, sha, jid = job["spec"], job["pinned_sha"], job["id"]
    saved = saved_patch(home, jid)
    diff = saved.read_text(encoding="utf-8") if saved.is_file() else cloud.diff(job["external_id"])
    paths = protocol.diff_paths(diff)
    base = dict(diff_sha256=hashlib.sha256(diff.encode()).hexdigest(), changed_paths=paths, model_served="unknown",
                diff_source="saved patch" if saved.is_file() else "codex cloud diff")
    bad = protocol.custody_violations(paths, [spec["write_root"], *spec["write_paths"]])  # before touching git
    if bad:
        return "failed", receipt(job, "codex-cloud", [], detail=_cut(f"custody: wrote outside its write root: {bad}"),
                                 **base)
    wt = Path(home) / "work" / jid
    try:
        gitx.worktree_at(repo, wt, sha)
        if diff.strip():
            gitx.apply(wt, diff)
    except gitx.GitError as e:
        return "failed", receipt(job, "codex-cloud", [], detail=_cut(f"diff does not apply at the pinned sha: {e}"),
                                 **base)
    base["worktree"] = str(wt)
    allowed = [spec["write_root"], *spec["write_paths"]]
    seen = gitx.staged(wt)
    late = protocol.custody_violations([p for _, p in seen], allowed)
    links = [p for mode, p in seen if mode in ("120000", "160000")]  # a symlink or submodule can point outside
    if late or links:
        return "failed", receipt(job, "codex-cloud", [], detail=_cut(
            f"custody: {'outside the write root: %s' % late if late else ''}"
            f"{'; ' if late and links else ''}{'symlink or submodule: %s' % links if links else ''}"), **base)
    rp = wt / protocol.result_path(jid)
    raw = rp.read_bytes() if rp.is_file() else None
    try:
        res = protocol.parse_result(raw, jid, sha)
    except protocol.ResultError as e:
        if e.refusals:
            return "blocked", receipt(job, "codex-cloud", [], detail=_cut("refused: " + "; ".join(e.refusals)),
                                      refusals=[_cut(r) for r in e.refusals], **base)
        state = "no_result" if e.kind == "missing" else "failed"
        detail = {"missing": "no RESULT.json in the task diff", "stale-input": f"stale input: {e}",
                  "wrong-job": f"RESULT.json names another job: {e}"}.get(e.kind, f"invalid RESULT.json: {e}")
        return state, receipt(job, "codex-cloud", [], detail=_cut(detail), **base)
    try:
        raw_doc = json.loads(raw)
        served = raw_doc.get("model") if isinstance(raw_doc, dict) else None
        usage_raw = raw_doc.get("usage") if isinstance(raw_doc, dict) and isinstance(raw_doc.get("usage"), dict) else {}
    except (ValueError, AttributeError):
        served, usage_raw = None, {}
    base["model_served"] = served or "unknown"
    usage = {}
    for k in ("turns", "input_tokens", "output_tokens"):
        v = usage_raw.get(k)
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            usage[k] = v
    cost = usage_raw.get("cost_usd")
    if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0:
        usage["cost_usd"] = round(float(cost), 6)
    base.update(usage)
    checks = [dict(c, where="cloud") for c in res["checks"]]
    state, detail = res["state"], res["summary"]
    if state == "blocked":
        return "blocked", receipt(job, "codex-cloud", checks, detail=_cut("refused: " + "; ".join(res["refusals"])),
                                  refusals=[_cut(r) for r in res["refusals"]], summary=_cut(res["summary"]), **base)
    if spec.get("permission_mode") == "plan" and any(not p.startswith(spec["write_root"]) for p in paths):
        return "failed", receipt(job, "codex-cloud", checks, detail="plan mode forbids workspace changes", **base)
    over = _limit_exceeded(spec, usage)
    if over:
        return "truncated", receipt(job, "codex-cloud", checks, detail=_cut(over), summary=_cut(res["summary"]),
                                    outputs=res["outputs"], **base)
    if state == "done" and spec.get("accept"):
        code = (gate_runner or run_gate)(spec["accept"], wt)
        checks.append({"cmd": spec["accept"], "exit": code, "where": "local"})
        if code != 0:
            state, detail = "failed", f"acceptance gate exited {code}"
    return state, receipt(job, "codex-cloud", checks, detail=_cut(detail), summary=_cut(res["summary"]),
                          outputs=res["outputs"], **base)


def saved_patch(home, job_id):
    """Where `rh cloud harvest` stores a patch saved from the web view, used instead of `codex cloud diff`."""
    return Path(home) / "diffs" / f"{job_id}.patch"


_AUTH_ERRORS = ("missing bearer or basic authentication", "not signed in", "not logged in", "invalid api key",
                "please run /login")
_LOGIN = {"codex": "run `codex login`", "claude": "open `claude` and enter `/login`",
          "devin": "run `devin auth login`"}


def _sign_in_hint(command, log_tail):
    """Give a sign-in step when a known local agent CLI reports an authentication error."""
    if len(command) < 6 or Path(command[1]).name != "agent.py":
        return ""
    step = _LOGIN.get(command[2])
    text = "\n".join(str(line) for line in log_tail).lower()
    if not step or not any(mark in text for mark in _AUTH_ERRORS):
        return ""
    return f". Agent authentication failed. In a terminal, {step}, then run the job again."


NO_RESULT = 66  # rh/agent.py exits with this when an agent ended cleanly with no answer and no changes


def collect_local(job, exit_code, cwd, log_tail=(), gate_runner=None):
    spec = job["spec"]
    cwd = Path(cwd)
    usage = _usage_from(cwd / "usage.json")
    checks = [{"cmd": " ".join(spec["command"]), "exit": exit_code, "where": "local"}]
    if exit_code == NO_RESULT and any(Path(str(a)).name == "agent.py" for a in spec["command"]):  # an agent's run only
        return "no_result", receipt(job, "local-shell", checks, detail="the agent ended with no answer and no changes",
                                    log_tail=list(log_tail), **usage)
    if exit_code != 0:
        state = "capacity" if exit_code == 75 else "failed"
        detail = f"command exited {exit_code}"
        if state == "failed":
            detail += _sign_in_hint(spec["command"], log_tail)
        return state, receipt(
            job, "local-shell", checks, detail=_cut(detail), log_tail=list(log_tail), **usage)
    if spec.get("permission_mode") == "plan":
        patch = cwd / "changes.patch"
        if patch.is_file() and patch.stat().st_size > 0:
            return "failed", receipt(job, "local-shell", checks, detail="plan mode forbids workspace changes",
                                     log_tail=list(log_tail), **usage)
    over = _limit_exceeded(spec, usage)
    if over:
        return "truncated", receipt(job, "local-shell", checks, detail=_cut(over), log_tail=list(log_tail), **usage)
    if spec.get("accept"):
        code = (gate_runner or run_gate)(spec["accept"], cwd)
        checks.append({"cmd": spec["accept"], "exit": code, "where": "local"})
        if code != 0:
            return "failed", receipt(job, "local-shell", checks, detail=f"acceptance gate exited {code}", **usage)
    return "done", receipt(job, "local-shell", checks, detail="command and gate exited 0", log_tail=list(log_tail),
                           **usage)


def run_gate(command, cwd, timeout=1800):
    """The job author's acceptance command, run like CI: exit code is the verdict."""
    shell = shutil.which("sh") if os.name == "nt" else "sh"
    if shell is None:
        print("acceptance gates need sh (Git for Windows)", file=sys.stderr)
        return 127
    try:
        return subprocess.run([shell, "-c", command], cwd=str(cwd), timeout=timeout).returncode
    except subprocess.TimeoutExpired:
        return 124


def land(job, home):
    """Commit a done cloud job's applied diff on a local branch cloud/<job>. Never pushes."""
    wt = Path(home) / "work" / job["id"]
    if job["state"] != "done":
        raise gitx.GitError(f"{job['id']} is {job['state']}, only done jobs land")
    if not wt.is_dir():
        raise gitx.GitError(f"no worktree for {job['id']}; collect it first")
    # -X utf8: the scanner then prints UTF-8 on Windows too, which is what this side decodes
    scan = subprocess.run([sys.executable, "-I", "-X", "utf8", str(_SCANNER), "--staged", "--repo", str(wt)],
                          capture_output=True, text=True, encoding="utf-8", errors="replace")
    if scan.returncode != 0:
        raise gitx.GitError(f"privacy scan refused {job['id']}: " + (scan.stdout + scan.stderr).strip()[-300:])
    # no task id in the message: the privacy hook treats task ids as private
    return gitx.commit_branch(wt, f"cloud/{job['id']}", f"cloud job {job['id']} at {(job.get('pinned_sha') or '')[:12]}")


def _cut(s):
    s = str(s)
    return s if len(s) <= MAX_TEXT else s[:MAX_TEXT - 1] + "…"
