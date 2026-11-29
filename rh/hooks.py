"""Declarative local lifecycle hooks loaded from $RH_HOME/hooks.toml.

Each hook receives a JSON object on stdin and communicates its decision via exit code:
- 0: allow (optional JSON object on stdout with a `note` string)
- 2: veto / hold the step (stderr or stdout gives the recorded reason)
- other / timeout / launch error: advisory warning unless `strict = true`, which vetoes.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

EVENTS = ("pre_launch", "post_collect", "on_refusal", "on_finish")
DEFAULT_TIMEOUT = 15.0
MAX_OUT = 300


@dataclass(frozen=True)
class HookResult:
    allowed: bool
    reason: str = ""
    records: list[dict] = field(default_factory=list)


def disabled_by_env() -> bool:
    return os.environ.get("RH_NO_HOOKS", "").strip().lower() in ("1", "true", "yes")


def load(home: Path | str) -> list[dict]:
    """Read `[[hooks]]` entries from `$RH_HOME/hooks.toml`. Returns [] when absent."""
    path = Path(home) / "hooks.toml"
    if not path.is_file():
        return []
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    entries = raw.get("hooks", [])
    if not isinstance(entries, list):
        raise ValueError("hooks.toml: hooks must be an array of tables")
    out = []
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ValueError(f"hooks.toml: hook #{idx + 1} must be a table")
        event = entry.get("event")
        if event not in EVENTS:
            raise ValueError(f"hooks.toml: hook #{idx + 1} event must be one of {', '.join(EVENTS)}")
        cmd = entry.get("command")
        if not isinstance(cmd, list) or not cmd or not all(isinstance(a, str) for a in cmd):
            raise ValueError(f"hooks.toml: hook #{idx + 1} needs a non-empty command list")
        timeout = entry.get("timeout", DEFAULT_TIMEOUT)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ValueError(f"hooks.toml: hook #{idx + 1} timeout must be > 0")
        out.append({
            "name": str(entry.get("name") or Path(cmd[0]).name),
            "event": event,
            "match": str(entry.get("match") or ""),
            "command": list(cmd),
            "timeout": float(timeout),
            "strict": bool(entry.get("strict", False)),
        })
    return out


def _matches(pattern: str, value: str) -> bool:
    if not pattern or pattern == "*":
        return True
    try:
        return bool(re.search(pattern, value))
    except re.error:
        return False


def run(home: Path | str, event: str, payload: dict, *, match_value: str = "", disabled: bool = False) -> HookResult:
    """Execute every matching hook for `event` in order."""
    if disabled or disabled_by_env():
        return HookResult(True, "", [])
    try:
        entries = load(home)
    except (OSError, ValueError, tomllib.TOMLDecodeError) as e:
        return HookResult(False, f"hooks.toml error: {e}", [{"event": event, "hook": "hooks.toml", "ok": False,
                                                             "exit": -1, "reason": str(e)[:MAX_OUT]}])
    body = json.dumps({"event": event, **payload}, sort_keys=True, default=str)
    records: list[dict] = []
    for h in entries:
        if h["event"] != event or not _matches(h["match"], match_value):
            continue
        rec = {"event": event, "hook": h["name"], "ok": True, "exit": 0, "note": "", "reason": ""}
        try:
            proc = subprocess.run(
                h["command"], input=body, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=h["timeout"],
            )
            rec["exit"] = proc.returncode
            out = (proc.stdout or "").strip()
            err = (proc.stderr or "").strip()
            if proc.returncode == 0:
                if out:
                    try:
                        parsed = json.loads(out)
                        if isinstance(parsed, dict) and isinstance(parsed.get("note"), str):
                            rec["note"] = parsed["note"][:MAX_OUT]
                    except ValueError:
                        rec["note"] = out[:MAX_OUT]
                records.append(rec)
            elif proc.returncode == 2:
                rec["ok"] = False
                rec["reason"] = (err or out or f"hook {h['name']} vetoed {event}")[:MAX_OUT]
                records.append(rec)
                return HookResult(False, rec["reason"], records)
            else:
                rec["ok"] = False
                rec["reason"] = (err or out or f"hook {h['name']} exited {proc.returncode}")[:MAX_OUT]
                records.append(rec)
                if h["strict"]:
                    return HookResult(False, rec["reason"], records)
        except subprocess.TimeoutExpired:
            rec.update(ok=False, exit=124, reason=f"hook {h['name']} timed out after {h['timeout']}s")
            records.append(rec)
            if h["strict"]:
                return HookResult(False, rec["reason"], records)
        except OSError as e:
            rec.update(ok=False, exit=127, reason=f"hook {h['name']} failed to start: {e}"[:MAX_OUT])
            records.append(rec)
            if h["strict"]:
                return HookResult(False, rec["reason"], records)
    return HookResult(True, "", records)
