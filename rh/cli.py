"""rh: the research-harness command line. Every view reads the ledger; nothing else is a status source."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path

from rh import __version__, bundle, chat, collect, config, contract, envspec, format as fmt, gitx, lease, protocol, seats
from rh.adapters import local_shell
from rh.ledger import LIVE, TERMINAL, Ledger, LedgerError

# legacy CLI task ids (task_e_...) and the UUIDs the new environment system shows in its task URLs
TASK_RE = re.compile(r"^(task_[a-z]_[0-9a-f]{8,}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="rh", description="research-harness: typed jobs, one ledger, one supervisor")
    ap.add_argument("--version", action="version", version=f"rh {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("job", help="add, show, kill, fork, resume or cancel jobs")
    js = p.add_subparsers(dest="job_cmd", required=True)
    a = js.add_parser("add", help="add a job from a TOML contract")
    a.add_argument("file", type=Path)
    a.add_argument("--sha", help="cloud jobs: commit to pin (default: HEAD of the repo)")
    s = js.add_parser("show", help="one job with its events and receipt")
    s.add_argument("id")
    c = js.add_parser("cancel", help="cancel a job that has not started, or a stalled one")
    c.add_argument("id")
    c.add_argument("--reason", required=True)
    k = js.add_parser("kill", help="terminate a running local job and record a cancelled receipt")
    k.add_argument("id")
    k.add_argument("--reason", required=True)
    for rel_cmd, rel_help in (("fork", "branch an independent continuation from an existing job"),
                              ("resume", "continue a stopped, blocked or finished job with preserved context")):
        f = js.add_parser(rel_cmd, help=rel_help)
        f.add_argument("id")
        f.add_argument("--id", dest="new_id", help="new job id (default: derived from parent id)")
        f.add_argument("--changed", default="", help="what changed or the follow-up instruction")

    lg = sub.add_parser("logs", help="print or stream a job's output and lifecycle events")
    lg.add_argument("id")
    lg.add_argument("--tail", type=int, default=0, help="show only the last N log lines")
    lg.add_argument("-f", "--follow", action="store_true", help="keep streaming until the job ends")
    lg.add_argument("--json", action="store_true", help="emit NDJSON stream-json event/log/result records")

    p = sub.add_parser("status", help="one view over every job, stop, route and the inbox")
    p.add_argument("--json", action="store_true")
    p.add_argument("--html", type=Path, help="also write a static dashboard page to this path")

    sub.add_parser("seats", help="standing seats with their task ids and busy jobs")

    p = sub.add_parser("goal", help="a research goal: one acceptance card over a set of role-based jobs")
    gs = p.add_subparsers(dest="goal_cmd", required=True)
    g = gs.add_parser("add", help="add every job a goal file expands to")
    g.add_argument("file", type=Path)
    g = gs.add_parser("show", help="the goal's jobs and their rolled-up state")
    g.add_argument("id")

    p = sub.add_parser("inbox", help="operator steps, refusals and decisions")
    p.add_argument("--all", action="store_true")
    ins = p.add_subparsers(dest="inbox_cmd")
    r = ins.add_parser("resolve")
    r.add_argument("id", type=int)
    r.add_argument("note")

    for name in ("stop", "resume"):
        p = sub.add_parser(name, help=f"{name} launches (owned: only the owner resumes its own stop)")
        p.add_argument("--owner", required=True)
        if name == "stop":
            p.add_argument("--reason", required=True)
        g = p.add_mutually_exclusive_group()
        g.add_argument("--job")
        g.add_argument("--route")
        p.add_argument("--pause", action="store_true", help="pause (running work continues; never counted stalled)")

    p = sub.add_parser("serve", help="the dashboard and everyday actions as a local web page (127.0.0.1 only)")
    p.add_argument("--port", type=int, default=0, help="0 picks a free port")
    p.add_argument("--no-open", action="store_true", help="print the URL without opening a browser")

    p = sub.add_parser("supervise", help="run the supervisor (one instance per RH_HOME)")
    p.add_argument("--once", action="store_true")
    p.add_argument("--ticks", type=int)
    p.add_argument("--interval", type=float)
    p.add_argument("--no-hooks", action="store_true", help="skip $RH_HOME/hooks.toml for this run")

    p = sub.add_parser("cloud", help="web-route helpers")
    cs = p.add_subparsers(dest="cloud_cmd", required=True)
    c = cs.add_parser("prompt", help="print the exact prompt to submit for a handoff job")
    c.add_argument("id")
    c.add_argument("--bundle-export", action="store_true",
                   help="print the follow-up that makes a finished task print its staged work as a bundle")
    c = cs.add_parser("harvest", help="hand the supervisor a patch saved from the web view, or a printed bundle")
    c.add_argument("id")
    src = c.add_mutually_exclusive_group(required=True)
    src.add_argument("patch", type=Path, nargs="?")
    src.add_argument("--bundle", type=Path, metavar="PARTS",
                     help="a saved bundle reply, or a directory of them (read in name order)")
    c = cs.add_parser("handoff", help="launch a ready cloud job by hand in the web composer instead of the CLI")
    c.add_argument("id")
    c = cs.add_parser("attach", help="record the task id of a job launched in the web composer")
    c.add_argument("id")
    c.add_argument("task_id", nargs="?")

    p = sub.add_parser("chat", help="prompts and replies for GPT Pro jobs handed to a person")
    cs = p.add_subparsers(dest="chat_cmd", required=True)
    c = cs.add_parser("prompt", help="print the brief to paste into ChatGPT")
    c.add_argument("id")
    c = cs.add_parser("reply", help="save ChatGPT's reply as the job's result")
    c.add_argument("id")
    c.add_argument("file", help="a UTF-8 reply file, or - for stdin")

    p = sub.add_parser("mcp", help="MCP server over stdio so GPT Pro in ChatGPT can read and answer gpt-chat jobs; "
                       "run it through OpenAI's tunnel-client (docs/gpt-pro-mcp.md)")
    p.add_argument("--tunnel", action="store_true", help="run tunnel-client with this server as its stdio command")

    sub.add_parser("research-mcp", help="MCP server over stdio for paper search and public page reading")

    p = sub.add_parser("land", help="commit a done cloud job's diff on local branch cloud/<job> (never pushes)")
    p.add_argument("id")

    p = sub.add_parser("env", help="cloud environment")
    es = p.add_subparsers(dest="env_cmd", required=True)
    es.add_parser("spec", help="print what the operator enters to create the environment")

    sub.add_parser("doctor", help="health of every surface the harness depends on")

    p = sub.add_parser("lease", help="heavy-step lease")
    ls = p.add_subparsers(dest="lease_cmd", required=True)
    lr = ls.add_parser("run", help="run CMD holding the heavy lease, after host admission")
    lr.add_argument("--what", default="step")
    lr.add_argument("--max-wait", type=float)
    lr.add_argument("cmd", nargs=argparse.REMAINDER)
    ls.add_parser("status")

    p = sub.add_parser("service", help="launchd service file for the supervisor (written, never loaded)")
    sv = p.add_subparsers(dest="service_cmd", required=True)
    sv.add_parser("plist", help="write the LaunchAgent plist to $RH_HOME and print the line that loads it")

    p = sub.add_parser("caps", help="capability table")
    cps = p.add_subparsers(dest="caps_cmd", required=True)
    c = cps.add_parser("import", help="write a done probe job's readings to $RH_HOME/caps.toml")
    c.add_argument("id")
    cps.add_parser("show")

    p = sub.add_parser("improve", help="send a coding agent to improve this repository; keep tested patches on "
                                       "local branches improve/<job> (never pushes)")
    p.add_argument("--rounds", type=int, default=1, help="rounds to run, one job each (1 to 5)")
    p.add_argument("--model", default=None, help="a Devin model from policy.toml (default: the Fusion model)")
    p.add_argument("--focus", default="", help="what to look at first, in a sentence")
    p.add_argument("--timeout-min", type=int, default=60)

    p = sub.add_parser("config", help="local config in $RH_HOME/config.toml")
    cfs = p.add_subparsers(dest="config_cmd", required=True)
    c = cfs.add_parser("set")
    c.add_argument("key")
    c.add_argument("value")
    cfs.add_parser("show")

    args = ap.parse_args(argv)
    cfg = None
    try:
        if args.cmd == "research-mcp":
            from rh import mcp
            return mcp.run_stdio(mcp.ResearchServer())
        cfg = config.load()
        return COMMANDS[args.cmd](args, cfg)
    except (LedgerError, contract.ContractError, gitx.GitError, ValueError, OSError) as e:
        print(f"rh: {e}", file=sys.stderr)
        return 1
    finally:
        if cfg is not None:
            for led in cfg.pop("_ledgers", []):
                led.close()


def _codex_cwd(cfg):
    """codex writes error.log (with account ids) into its working directory, so run it in $RH_HOME."""
    d = Path(cfg["home"]) / "codex-cwd"
    d.mkdir(parents=True, exist_ok=True)
    return str(d)


def _ledger(cfg):
    led = Ledger(Path(cfg["home"]) / "ledger.db")
    cfg.setdefault("_ledgers", []).append(led)
    return led


def cmd_job(args, cfg):
    led = _ledger(cfg)
    if args.job_cmd == "cancel":
        j = led.job(args.id)
        if not j:
            raise ValueError(f"no job {args.id}")
        # A stalled job may never finish by itself (its work went elsewhere, or its task is gone), so it can end here.
        if j["state"] not in ("draft", "waiting", "held", "ready", "handoff", "stalled"):
            raise ValueError(f"{args.id} is {j['state']}; only an unstarted or stalled job can be cancelled")
        led.finish(args.id, "cancelled", {"route": j["route"] or "none", "checks": [],
                   "model_requested": j["spec"].get("model", {}).get("requested"), "model_served": None,
                   "ended": time.time(), "detail": args.reason})
        for i in led.inbox():
            if i["job"] == args.id:
                led.inbox_resolve(i["id"], "Job cancelled")
        print(f"cancelled {args.id}: {args.reason}")
        if j["state"] == "stalled":
            print("nothing was stopped: end its task or process yourself if it still runs")
        return 0
    if args.job_cmd == "kill":
        j = led.job(args.id)
        if not j:
            raise ValueError(f"no job {args.id}")
        if j["state"] not in ("running", "stalled", "collecting"):
            raise ValueError(f"{args.id} is {j['state']}; only a live running/stalled job can be killed")
        if j["route"] != "local-shell":
            raise ValueError(f"{args.id} runs on {j['route'] or j['kind']}; kill only terminates local-shell processes")
        run_dir = Path(cfg["home"]) / "jobs" / args.id
        pid = int(j["external_id"] or 0)
        killed = local_shell.terminate(run_dir, pid)
        now = time.time()
        led.finish(args.id, "cancelled", {
            "route": j["route"] or "local-shell", "checks": [],
            "model_requested": j["spec"].get("model", {}).get("requested"), "model_served": None,
            "started": j.get("started"), "ended": now, "detail": args.reason,
            "killed": True, "was_alive": killed["was_alive"],
            "log_tail": local_shell.tail(run_dir),
        })
        for i in led.inbox():
            if i["job"] == args.id:
                led.inbox_resolve(i["id"], "Job killed")
        print(f"killed {args.id}: {args.reason}")
        return 0
    if args.job_cmd in ("fork", "resume"):
        old = led.job(args.id)
        if not old:
            raise ValueError(f"no job {args.id}")
        if args.job_cmd == "resume" and old["state"] in LIVE:
            raise ValueError(f"{args.id} is still {old['state']}; kill or wait before resuming, or use fork")
        spec = json.loads(json.dumps(old["spec"]))
        base_id = args.new_id or _next_lineage_id(led, old["id"], args.job_cmd)
        old_root = spec.get("write_root", f"runs/{old['id']}/")
        spec["id"] = base_id
        spec["revision"] = int(old.get("revision") or 1) + 1
        spec["prior"] = old["id"]
        changed = args.changed.strip()
        spec["changed"] = changed or f"{args.job_cmd} of {old['id']}"
        follow_up = "\n\nFollow-up: " + changed if changed else ""
        if changed:
            spec["brief"] = spec["brief"].rstrip() + follow_up
        spec["write_root"] = f"runs/{base_id}/"
        if spec["kind"] == "local-shell":
            home = Path(cfg["home"])
            parent = (home / old_root).resolve()
            child = (home / spec["write_root"]).resolve()
            if not all(root != home and root.is_relative_to(home) for root in (parent, child)):
                raise ValueError("both output folders must be inside the harness home")
            if child.is_relative_to(parent) or parent.is_relative_to(child):
                raise ValueError("the new output folder overlaps the parent's output folder")
            _continue_worker(spec["command"], parent, follow_up)
        spec = contract.normalize(spec)
        sha = old.get("pinned_sha") if spec["kind"] == "codex-cloud" else None
        led.add_job(spec, pinned_sha=sha, parent_id=old["id"], relation=args.job_cmd)
        print(f"{args.job_cmd}ed {old['id']} -> {spec['id']} (rev {spec['revision']})")
        return 0
    if args.job_cmd == "show":
        j = led.job(args.id)
        if not j:
            print(f"rh: no job {args.id}", file=sys.stderr)
            return 1
        rec = led.receipt(args.id)
        print(json.dumps({
            "job": j, "pill": fmt.status_pill(j["state"]), "receipt": rec,
            "usage": fmt.format_usage(rec), "children": [c["id"] for c in led.children(args.id)],
            "events": led.events(args.id),
        }, indent=2, default=str))
        return 0
    spec = contract.load(args.file)
    sha = None
    if spec["kind"] == "codex-cloud":
        sha = args.sha or gitx.head(cfg["repo"]["path"])
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise ValueError("--sha must be a full 40-hex commit")
    led.add_job(spec, pinned_sha=sha)
    print(f"added {spec['id']} ({spec['kind']}); the supervisor preflights it on its next tick")
    return 0


def _continue_worker(command, parent, follow_up):
    """Update a Python agent.py invocation in place. Leave ordinary shell commands and their arguments alone."""
    if not Path(command[0]).name.lower().startswith(("python", "pypy")):
        return
    for i, arg in enumerate(command[1:-4], start=1):
        if arg.startswith("-") and arg not in ("-c", "-m"):
            continue
        if Path(arg).name != "agent.py" or command[i + 1] not in ("claude", "codex", "devin"):
            return
        brief = i + 4  # agent.py PROVIDER BINARY REPO BRIEF [OPTIONS...]
        if follow_up:
            command[brief] = command[brief].rstrip() + follow_up
        if "--prior" in command[brief + 1:-1]:
            command[command.index("--prior", brief + 1) + 1] = str(parent)
        else:
            command.extend(["--prior", str(parent)])
        return


def _next_lineage_id(led, parent_id, relation):
    prefix = f"{parent_id}.{relation}"
    for n in range(1, 1000):
        cand = f"{prefix}{n}"
        if len(cand) > 63:
            cand = f"{parent_id[:48]}.{relation[:4]}{n}"
        if led.job(cand) is None:
            return cand
    raise ValueError(f"could not allocate a new id for {relation} of {parent_id}")


def cmd_logs(args, cfg):
    led = _ledger(cfg)
    j = led.job(args.id)
    if not j:
        print(f"rh: no job {args.id}", file=sys.stderr)
        return 1
    run_dir = Path(cfg["home"]) / "jobs" / args.id
    seen_seq = 0
    seen_lines = None

    def emit(obj):
        print(json.dumps(obj, sort_keys=True, default=str), flush=True)

    while True:
        cur = led.job(args.id)
        if args.json:
            for ev in led.events(args.id, since=seen_seq, limit=500):
                seen_seq = ev["seq"]
                emit({"type": "event", "job": args.id, "seq": ev["seq"], "ts": ev["ts"],
                      "kind": ev["kind"], "data": ev["data"]})
        finished = not args.follow or cur["state"] in TERMINAL
        lines = local_shell.read_log(run_dir, keepends=True)
        if seen_lines is None:
            seen_lines = max(0, len(lines) - args.tail) if args.tail > 0 else 0
        if not finished and lines and not lines[-1].endswith("\n"):
            lines.pop()  # the worker can still append to this line
        for raw in lines[seen_lines:]:
            line = raw.splitlines()[0]
            if args.json:
                emit({"type": "log", "job": args.id, "line": line})
            else:
                print(line, flush=True)
        seen_lines = len(lines)
        if finished:
            if args.json and cur["state"] in TERMINAL:
                rec = led.receipt(args.id)
                emit({"type": "result", "job": args.id, "state": cur["state"],
                      "pill": fmt.status_pill(cur["state"]), "usage": fmt.format_usage(rec),
                      "receipt": rec})
            break
        time.sleep(0.25)
    return 0


def cmd_chat(args, cfg):
    led = _ledger(cfg)
    if args.chat_cmd == "prompt":
        job = led.job(args.id)
        if job is None:
            raise ValueError(f"no job {args.id}")
        if job["spec"]["kind"] != "gpt-chat":
            raise ValueError("only a gpt-chat job has a chat prompt")
        print(chat.prompt(job["spec"]), end="")
    else:
        if args.file == "-":
            text = sys.stdin.buffer.read().decode("utf-8")  # UTF-8 like a reply file, whatever the locale (cp1252 on Windows)
        else:
            with Path(args.file).open(encoding="utf-8", newline="") as file:
                text = file.read()
        chat.save_reply(cfg, led, args.id, text, time.time())
        print(f"saved reply for {args.id}; done")
    return 0


def cmd_mcp(args, cfg):
    from rh import mcp
    return mcp.run_tunnel(cfg) if args.tunnel else mcp.run(cfg)


def _recent(jobs, now):
    """The ten newest ended jobs, plus any failure from the last day: it still waits on a person, so newer ends
    must not push it out of the status view and off the app's Needs you. Ended jobs that share a spec goal (a
    /swarm's runs and its judge) count once toward the ten: the slot is taken when the goal's newest ended job
    is reached, and every job of a goal that got a slot is kept, so the app still folds the swarm into its
    judge row."""
    ended = sorted((j for j in jobs if j["state"] in TERMINAL), key=lambda j: -j["updated"])
    kept, slots, goals = [], 0, set()
    for j in ended:
        goal = (j.get("spec") or {}).get("goal")
        if goal and goal in goals:
            kept.append(j)
            continue
        if slots < 10:
            slots += 1
            if goal:
                goals.add(goal)
            kept.append(j)
        elif j["state"] not in ("done", "cancelled") and now - j["updated"] < 86400:
            kept.append(j)
    return kept


def cmd_status(args, cfg):
    led = _ledger(cfg)
    now = time.time()
    jobs = led.jobs()
    hb_path = Path(cfg["home"]) / "supervisor.json"
    hb = json.loads(hb_path.read_text(encoding="utf-8")) if hb_path.is_file() else None
    view = {
        "supervisor": {"pid": hb["pid"], "age_s": round(now - hb["ts"])} if hb else None,
        "stops": led.active_stops(),
        "routes": [r for r in led.routes() if not r["healthy"]],
        "live": [_row(led, j) for j in jobs if j["state"] in LIVE],
        "not_started": [_row(led, j) for j in jobs if j["state"] in ("draft", "ready", "waiting", "held")],
        "inbox": led.inbox(),
        "last_24h": _counts(j for j in jobs if j["state"] in TERMINAL and now - j["updated"] < 86400),
        "recent": [_row(led, j) for j in _recent(jobs, now)],
    }
    if args.html:
        page = _optional("dashboard", "M6a").render(view, now)
        tmp = args.html.with_suffix(args.html.suffix + ".tmp")
        tmp.write_text(page, encoding="utf-8")
        tmp.replace(args.html)
    if args.json:
        print(json.dumps(view, indent=2, default=str))
        return 0
    sup = view["supervisor"]
    print(f"supervisor: {'pid %s, last tick %ss ago' % (sup['pid'], sup['age_s']) if sup else 'never ran'}")
    for s in view["stops"]:
        print(f"{s['kind'].upper()} {s['scope']} by {s['owner']}: {s['reason']}")
    for r in view["routes"]:
        print(f"ROUTE DOWN {r['route']}: {r['last_status']} (failures {r['failures']}, "
              f"next try in {max(0, round(r['next_try'] - now))}s)")
    for title, rows in (("live", view["live"]), ("not started", view["not_started"]), ("recent", view["recent"])):
        if rows:
            print(f"{title}:")
            for r in rows:
                extra = []
                if r.get("duration_s") is not None:
                    extra.append(fmt.format_duration(r["duration_s"]))
                if r.get("usage"):
                    extra.append(r["usage"])
                suffix = f" ({' · '.join(extra)})" if extra else ""
                print(f"  {r['id']:<28} {r['state']:<10} [{r['pill']:<7}]{' PAUSED' if r['paused'] else ''} {r['detail']}{suffix}")
    if view["inbox"]:
        print(f"inbox ({len(view['inbox'])} open):")
        for i in view["inbox"]:
            print(f"  #{i['id']} [{i['kind']}] {i['action']}" + (f" (job {i['job']})" if i["job"] else ""))
    print("last 24h: " + (", ".join(f"{k} {v}" for k, v in sorted(view["last_24h"].items())) or "nothing finished"))
    return 0


def _optional(module, milestone):
    import importlib
    try:
        return importlib.import_module(f"rh.{module}")
    except ModuleNotFoundError as e:
        if e.name != f"rh.{module}":
            raise
        raise ValueError(f"rh/{module}.py is not built yet (milestone {milestone}, briefs/)") from None


def cmd_serve(args, cfg):
    return _optional("serve", "M7b").main(cfg, args.port, not args.no_open)


def cmd_goal(args, cfg):
    goals = _optional("goals", "M6b")
    led = _ledger(cfg)
    if args.goal_cmd == "show":
        print(json.dumps(goals.rollup(args.id, led.jobs()), indent=2))
        return 0
    goal = goals.load_goal(args.file)
    specs = [contract.normalize(raw) for raw in goals.expand(goal)]
    sha = gitx.head(cfg["repo"]["path"]) if any(s["kind"] == "codex-cloud" for s in specs) else None
    for s in specs:
        led.add_job(s, pinned_sha=sha if s["kind"] == "codex-cloud" else None)
    print(f"goal {goal['id']}: added {len(specs)} job(s): {', '.join(s['id'] for s in specs)}")
    return 0


def _row(led, j):
    paused = bool(led.blocking("pause", job=j["id"], route=j["spec"]["kind"]))
    rec = led.receipt(j["id"]) if j["state"] in TERMINAL else None
    out = {"id": j["id"], "state": j["state"], "pill": fmt.status_pill(j["state"]), "paused": paused,
           "detail": j["detail"][:160], "external_id": j["external_id"]}
    if rec:
        if rec.get("duration_s") is not None:
            out["duration_s"] = rec["duration_s"]
        usage = fmt.format_usage(rec)
        if usage:
            out["usage"] = usage
    return out


def _counts(jobs):
    out = {}
    for j in jobs:
        out[j["state"]] = out.get(j["state"], 0) + 1
    return out


def cmd_inbox(args, cfg):
    led = _ledger(cfg)
    if args.inbox_cmd == "resolve":
        led.inbox_resolve(args.id, args.note)
        print(f"resolved #{args.id}")
        return 0
    items = led.inbox(open_only=not args.all)
    for i in items:
        state = f"resolved: {i['resolution']}" if i["resolved"] else "open"
        print(f"#{i['id']} [{i['kind']}] {i['action']}" + (f" (job {i['job']})" if i["job"] else "") + f" - {state}")
        if i["detail"]:
            print(f"    {i['detail']}")
    if not items:
        print("inbox empty")
    return 0


def _scope(args):
    return f"job:{args.job}" if args.job else f"route:{args.route}" if args.route else "*"


def cmd_stop(args, cfg):
    _ledger(cfg).stop(args.owner, args.reason, scope=_scope(args), kind="pause" if args.pause else "stop")
    print(f"{'paused' if args.pause else 'stopped'} {_scope(args)} (owner {args.owner})")
    return 0


def cmd_resume(args, cfg):
    n = _ledger(cfg).lift(args.owner, scope=_scope(args), kind="pause" if args.pause else "stop")
    if not n:
        print(f"rh: {args.owner} holds no {'pause' if args.pause else 'stop'} on {_scope(args)}", file=sys.stderr)
        return 1
    print(f"lifted {n} on {_scope(args)}")
    return 0


def cmd_supervise(args, cfg):
    from rh.adapters.codex_cloud import CodexCloud
    from rh.supervisor import AlreadyRunning, Supervisor, single_instance
    try:
        fd = single_instance(cfg["home"])
    except AlreadyRunning as e:
        print(f"rh: {e}", file=sys.stderr)
        return 1
    if args.interval:
        cfg["supervisor"]["interval"] = args.interval
    try:
        sup = Supervisor(_ledger(cfg), cfg, cloud=CodexCloud(codex=cfg["cloud"]["codex"], cwd=_codex_cwd(cfg)),
                         no_hooks=bool(getattr(args, "no_hooks", False)))
        n = sup.run(once=args.once, ticks=args.ticks)
        print(f"supervisor ran {n} tick(s)")
        return 0
    finally:
        os.close(fd)


def cmd_cloud(args, cfg):
    led = _ledger(cfg)
    j = led.job(args.id)
    if not j:
        print(f"rh: no job {args.id}", file=sys.stderr)
        return 1
    if args.cloud_cmd == "prompt" and args.bundle_export:
        print(bundle.export_prompt(args.id, j["pinned_sha"], [j["spec"]["write_root"], *j["spec"]["write_paths"]]),
              end="")
        return 0
    if args.cloud_cmd == "handoff":
        if j["spec"]["kind"] != "codex-cloud" or j["state"] != "ready":
            raise ValueError(f"{args.id} is {j['state']}; only a ready cloud job can be launched by hand")
        env = cfg["cloud"]["env_id"]
        why = (f"the codex CLI cannot see environment {env!r}" if not led.route(f"cli-env:{env}")["healthy"]
               else "launched by hand on request")
        led.set_state(args.id, "launching", "launching by hand")
        led.set_state(args.id, "handoff", f"{why}: rh cloud prompt {args.id}, submit it at chatgpt.com/codex in "
                                          f"environment {env}, then rh cloud attach {args.id} <task_id>",
                      route="codex-cloud-web")
        print(f"{args.id} waits for a hand launch: rh cloud prompt {args.id}, then rh cloud attach {args.id} <task_id>")
        return 0
    seat_task = None
    if args.cloud_cmd in ("prompt", "attach") and "seat" in j["spec"]:
        seat_task, busy_job = seats.task_of(led, j["spec"]["seat"])
        if busy_job:
            raise ValueError(f"seat {j['spec']['seat']} is busy with job {busy_job}")
    if args.cloud_cmd == "prompt":
        p = Path(cfg["home"]) / "prompts" / f"{args.id}.txt"
        if seat_task:
            text = protocol.followup_prompt(args.id, j["pinned_sha"], j["spec"]["brief"], j["spec"]["write_paths"],
                                            network="net" in j["spec"]["needs"])
            print(f"follow-up in {seat_task}", file=sys.stderr)
        else:
            text = p.read_text(encoding="utf-8") if p.is_file() else protocol.task_prompt(
                args.id, j["pinned_sha"], j["spec"]["brief"], j["spec"]["write_paths"],
                network="net" in j["spec"]["needs"])
        print(text, end="")
        print(f"sha256 {hashlib.sha256(text.encode()).hexdigest()}  (paste once; compare before sending)",
              file=sys.stderr)
        return 0
    if args.cloud_cmd == "harvest":
        if j["state"] not in ("running", "stalled", "collecting"):
            raise ValueError(f"{args.id} is {j['state']}; only a launched cloud job can be harvested")
        large = []
        if args.bundle:
            header, tgz = bundle.parse(bundle.read(args.bundle), args.id)
            large = header.get("large") or []
            text = bundle.to_patch(header, bundle.members(tgz), cfg["repo"]["path"], j["pinned_sha"],
                                   Path(cfg["home"]) / "work" / f"{args.id}-bundle")
            for f in large:
                print(f"not in the bundle (over {bundle.MAX_FILE} bytes): {f.get('path')} {f.get('bytes')} bytes "
                      f"sha256 {f.get('sha256')}; regenerate it locally", file=sys.stderr)
        else:
            text = args.patch.read_text(encoding="utf-8")
            if text.strip() and "diff --git" not in text:
                raise ValueError(f"{args.patch} is not a git diff")
        dest = collect.saved_patch(cfg["home"], args.id)
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp")
        tmp = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(text)
            tmp.replace(dest)
        finally:
            tmp.unlink(missing_ok=True)
        led.set_state(args.id, "collecting", "harvested patch; the supervisor collects it next tick")
        led.event("harvested", args.id, sha256=hashlib.sha256(text.encode()).hexdigest(), lines=text.count("\n"),
                  source="bundle" if args.bundle else "patch", large=large)
        for i in led.inbox():
            if i["kind"] == "harvest" and i["job"] == args.id:
                led.inbox_resolve(i["id"], "patch saved")
        print(f"saved {dest}; the supervisor collects {args.id} on its next tick")
        return 0
    task_id = args.task_id or seat_task
    if not task_id:
        raise ValueError(f"{args.id} needs a task id; its seat has no attached task")
    if not TASK_RE.match(task_id):
        raise ValueError(f"{task_id!r} does not look like a cloud task id")
    if j["state"] != "handoff":
        raise ValueError(f"{args.id} is {j['state']}; only a handoff job can be attached")
    led.set_state(args.id, "launching", "attached from the web composer")
    led.set_state(args.id, "running", f"attached {task_id}", external_id=task_id, started=time.time())
    for i in led.inbox():
        if i["kind"] == "web-launch" and i["job"] == args.id:
            led.inbox_resolve(i["id"], f"attached {task_id}")
    ttl = float(cfg["cloud"]["changes_ttl_min"])
    print(f"attached {task_id} to {args.id}; harvest it from the Changes view before "
          f"{time.strftime('%H:%M', time.localtime(time.time() + ttl * 60))}, after that with "
          f"rh cloud prompt {args.id} --bundle-export")
    return 0


def cmd_seats(args, cfg):
    path = Path(cfg["repo"]["path"]) / "seats.toml"
    cards = seats.load(path) if path.is_file() else {}
    led = _ledger(cfg)
    for name, card in cards.items():
        task_id, busy_job = seats.task_of(led, name)
        print(f"{name} {card['model']} {card['effort']} {task_id or '-'} {busy_job or '-'}")
    return 0


def cmd_land(args, cfg):
    led = _ledger(cfg)
    j = led.job(args.id)
    if not j:
        print(f"rh: no job {args.id}", file=sys.stderr)
        return 1
    sha = collect.land(j, cfg["home"])
    led.event("landed", args.id, branch=f"cloud/{args.id}", commit=sha)
    print(f"landed {args.id} on cloud/{args.id} at {sha[:12]} (local only; pushing is the lead's)")
    return 0


def cmd_env(args, cfg):
    url = gitx.remote_url(cfg["repo"]["path"])
    if not url:
        raise ValueError("the repo has no origin remote")
    print(envspec.env_spec(envspec.repo_slug(url)))
    return 0


def cmd_doctor(args, cfg):
    from rh.adapters.codex_cloud import CodexCloud, RouteUnavailable
    ok = True
    cloud = CodexCloud(codex=cfg["cloud"]["codex"], cwd=_codex_cwd(cfg))
    h = cloud.health()
    print(f"codex cli: {'ok' if h.get('ok') else 'FAIL'} {h.get('version', '')} {h.get('detail', '')}".rstrip())
    ok &= bool(h.get("ok"))
    url = gitx.remote_url(cfg["repo"]["path"])
    print(f"git origin: {url or 'MISSING'}")
    env = cfg["cloud"]["env_id"]
    if not env:
        print("cloud env: not configured (operator step: rh env spec)")
    elif h.get("ok"):
        try:
            cloud.check_env(env)
            print(f"cloud env: {env}, listed by the codex CLI (route {cfg['cloud']['route']})")
        except RouteUnavailable as e:
            native = cfg["cloud"]["route"] != "web"
            print(f"cloud env: {'FAIL ' if native else ''}{env}, not usable by the codex CLI: {e.detail}")
            ok &= not native
    ok &= _doctor_devin(cfg)
    try:
        r = lease.read_host()
        allowed, why = lease.admit(r, float(cfg["lease"]["max_load"]))
        print(f"host: {why}")
    except lease.HostReadError as e:
        print(f"host: FAIL {e}")
        ok = False
    led = _ledger(cfg)
    print(f"ledger: ok, {len(led.jobs())} jobs, {len(led.inbox())} open inbox items")
    hb = Path(cfg["home"]) / "supervisor.json"
    print(f"supervisor: {'last tick %ds ago' % (time.time() - json.loads(hb.read_text(encoding='utf-8'))['ts']) if hb.is_file() else 'never ran'}")
    print(f"notify: {'configured' if cfg['notify']['command'] else 'not configured'}")
    return 0 if ok else 1


def _doctor_devin(cfg):
    """One line on the Devin API. The key comes only from DEVIN_API_KEY, never from config.toml. Not configured
    is not a failure: no job kind uses the route yet."""
    from rh.adapters.devin import Devin
    org, key = cfg["devin"]["org_id"], os.environ.get("DEVIN_API_KEY", "")
    if not org or not key:
        print("devin: not configured (rh config set devin.org_id org-..., and DEVIN_API_KEY in the environment)")
        return True
    try:
        h = Devin(org, key).health()
    except ValueError as e:
        h = {"ok": False, "detail": str(e)}
    print(f"devin: {'ok' if h['ok'] else 'FAIL'} {h['detail']}")
    return h["ok"]


def cmd_lease(args, cfg):
    lock = Path(cfg["lease"]["lock"])
    if args.lease_cmd == "status":
        print(json.dumps(lease.status(lock), default=str))
        return 0
    cmd = args.cmd[1:] if args.cmd[:1] == ["--"] else args.cmd
    if not cmd:
        print("rh: lease run needs -- CMD", file=sys.stderr)
        return 2
    mw = args.max_wait if args.max_wait is not None else float(cfg["lease"]["max_wait"])
    return lease.run(cmd, args.what, lock_path=lock, max_load=float(cfg["lease"]["max_load"]), max_wait=mw)


LABEL = "local.research-harness.supervise"


def cmd_service(args, cfg):
    import plistlib
    import shutil
    home = Path(cfg["home"])
    codex = shutil.which(cfg["cloud"]["codex"]) or cfg["cloud"]["codex"]
    path = os.pathsep.join(dict.fromkeys([str(Path(codex).parent), str(Path(sys.executable).parent),
                                          "/usr/bin", "/bin", "/usr/sbin", "/sbin"]))
    plist = {"Label": LABEL, "ProgramArguments": [sys.executable, "-I", str(config.REPO / "bin" / "rh"), "supervise"],
             "EnvironmentVariables": {"RH_HOME": str(home), "PATH": path}, "WorkingDirectory": str(home),
             "KeepAlive": True, "RunAtLoad": True, "ThrottleInterval": 60, "ProcessType": "Background",
             "StandardOutPath": str(home / "supervisor.out.log"), "StandardErrorPath": str(home / "supervisor.err.log")}
    home.mkdir(parents=True, exist_ok=True)
    dest = home / f"{LABEL}.plist"
    dest.write_bytes(plistlib.dumps(plist))
    print(f"wrote {dest} (not loaded)")
    print(f"load (lead's step): launchctl bootstrap gui/$(id -u) {dest}")
    print(f"undo:               launchctl bootout gui/$(id -u)/{LABEL}")
    return 0


PROBED = ("python", "git", "net", "loopback", "gpu")


def cmd_caps(args, cfg):
    home = Path(cfg["home"])
    if args.caps_cmd == "show":
        print(json.dumps(contract.load_caps(config.REPO / "caps.toml", home / "caps.toml"), indent=2))
        return 0
    j = _ledger(cfg).job(args.id)
    if not j or not j["spec"]["probe"] or j["state"] != "done":
        raise ValueError(f"{args.id} must be a done probe job")
    readings = json.loads((home / "work" / args.id / "runs" / args.id / "caps.json").read_text(encoding="utf-8"))
    bad = [k for k in PROBED if not isinstance(readings.get(k), bool)]
    if bad:
        raise ValueError(f"caps.json lacks boolean readings for {bad}")
    kind = j["spec"]["kind"]
    p = home / "caps.toml"
    data = tomllib.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
    data[kind] = {**data.get(kind, {}), **{k: readings[k] for k in PROBED},
                  "updated": time.strftime("%Y-%m-%d"), "source": f"probe {args.id} at {(j['pinned_sha'] or '')[:12]}"}
    p.write_text(config.dumps(data), encoding="utf-8")
    print(f"{kind}: " + ", ".join(f"{k}={readings[k]}" for k in PROBED) + f" -> {p}")
    return 0


def cmd_improve(args, cfg):
    from rh import improve
    if not 1 <= args.rounds <= 5:
        raise ValueError("--rounds is 1 to 5: each round is a paid agent run")
    try:
        improve.run(cfg, rounds=args.rounds, model=args.model or improve.FUSION, focus=args.focus,
                    timeout_min=args.timeout_min)
    except subprocess.CalledProcessError as error:  # a git step failed: say which, not a traceback
        raise ValueError(f"{' '.join(map(str, error.cmd[:4]))} failed: {(error.stderr or '').strip()[-300:]}") from None
    return 0


def cmd_config(args, cfg):
    if args.config_cmd == "set":
        v = config.set_value(args.key, args.value)
        print(f"{args.key} = {v!r}")
        return 0
    print(json.dumps(cfg, indent=2))
    return 0


COMMANDS = {"job": cmd_job, "logs": cmd_logs, "goal": cmd_goal, "status": cmd_status, "inbox": cmd_inbox, "stop": cmd_stop, "resume": cmd_resume,
            "supervise": cmd_supervise, "cloud": cmd_cloud, "land": cmd_land, "env": cmd_env, "doctor": cmd_doctor,
            "lease": cmd_lease, "service": cmd_service, "caps": cmd_caps, "config": cmd_config, "serve": cmd_serve,
            "seats": cmd_seats, "chat": cmd_chat, "improve": cmd_improve, "mcp": cmd_mcp}
