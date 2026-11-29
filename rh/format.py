"""Shared status vocabulary, duration/usage formatting, and unified diff parsing for both CLI and web UI."""
from __future__ import annotations

import re

PILLS = ("queued", "running", "blocked", "passed", "failed")

_PILL_BY_STATE = {
    "draft": "queued",
    "waiting": "queued",
    "ready": "queued",
    "launching": "queued",
    "running": "running",
    "collecting": "running",
    "handoff": "running",
    "held": "blocked",
    "blocked": "blocked",
    "stalled": "blocked",
    "capacity": "blocked",
    "env": "blocked",
    "done": "passed",
    "failed": "failed",
    "aborted": "failed",
    "truncated": "failed",
    "no_result": "failed",
    "cancelled": "failed",
}

_DIFF_HEADER = re.compile(r"^diff --git a/(.+?) b/(.+)$")


def status_pill(state: str | None) -> str:
    """Map any ledger or synthetic job state onto one of five canonical pills."""
    return _PILL_BY_STATE.get(str(state or ""), "failed")


def status_label(state: str | None) -> str:
    """Canonical pill plus secondary underlying state when it adds diagnostic precision."""
    raw = str(state or "")
    pill = status_pill(raw)
    if not raw or raw == pill or (pill == "passed" and raw == "done"):
        return pill
    return f"{pill} · {raw}"


def format_duration(seconds: float | int | None) -> str:
    """Compact human duration: 0s, 42s, 2m 5s, 1h 1m."""
    if seconds is None or isinstance(seconds, bool):
        return ""
    total = max(0, int(round(float(seconds))))
    if total < 60:
        return f"{total}s"
    mins, secs = divmod(total, 60)
    if mins < 60:
        return f"{mins}m {secs}s" if secs else f"{mins}m"
    hours, mins = divmod(mins, 60)
    return f"{hours}h {mins}m" if mins else f"{hours}h"


def format_tokens(count: int | float | None) -> str:
    if count is None or isinstance(count, bool):
        return ""
    n = int(count)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def format_usage(receipt: dict | None) -> str:
    """Format turn, token, and USD cost counters from a receipt; omits missing fields cleanly."""
    if not isinstance(receipt, dict):
        return ""
    parts = []
    turns = receipt.get("turns")
    if isinstance(turns, int) and not isinstance(turns, bool) and turns >= 0:
        parts.append(f"{turns} {'turn' if turns == 1 else 'turns'}")
    inp, out = receipt.get("input_tokens"), receipt.get("output_tokens")
    if isinstance(inp, int) and not isinstance(inp, bool) and isinstance(out, int) and not isinstance(out, bool):
        parts.append(f"{format_tokens(inp)}/{format_tokens(out)} tok")
    elif isinstance(inp, int) and not isinstance(inp, bool):
        parts.append(f"{format_tokens(inp)} in tok")
    cost = receipt.get("cost_usd")
    if isinstance(cost, (int, float)) and not isinstance(cost, bool):
        parts.append(f"${cost:.3f}" if 0 < cost < 0.01 else f"${cost:.3g}" if cost < 1 else f"${cost:.2f}")
    return " · ".join(parts)


def parse_diff_files(diff_text: str, max_lines: int = 800) -> list[dict]:
    """Split a unified git diff into per-file dicts: path, added, deleted, binary, body, truncated."""
    if not diff_text or not diff_text.strip():
        return []
    files: list[dict] = []
    cur: dict | None = None
    cur_lines: list[str] = []

    def flush():
        nonlocal cur, cur_lines
        if cur is None:
            return
        truncated = len(cur_lines) > max_lines
        shown = cur_lines[:max_lines]
        cur["body"] = "\n".join(shown)
        cur["lines"] = len(cur_lines)
        cur["truncated"] = truncated
        files.append(cur)
        cur, cur_lines = None, []

    for line in diff_text.splitlines():
        m = _DIFF_HEADER.match(line)
        if m:
            flush()
            cur = {"path": m.group(2), "added": 0, "deleted": 0, "binary": False}
            cur_lines = [line]
            continue
        if cur is None:
            continue
        cur_lines.append(line)
        if line.startswith("Binary files ") or line == "GIT binary patch":
            cur["binary"] = True
        elif line.startswith("+") and not line.startswith("+++ "):
            cur["added"] += 1
        elif line.startswith("-") and not line.startswith("--- "):
            cur["deleted"] += 1
    flush()
    return files
