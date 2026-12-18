"""OpenAI Codex CLI as a `hive work` step runner (codex exec --json).

The session id cannot be preset: it arrives as `thread.started.thread_id`.
Codex parses loosely: unknown events and fields are ignored, because the CLI
ships several releases a week. A sandbox-rejected command is a failed
`command_execution` item while the run still exits 0, so item status counts.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, tzinfo

from . import limit_clock
from .runner import AgentEvent, StepRequest

SUPPORTED_MIN = (0, 169, 0)
TESTED = (0, 175, 0)

# Written to <worktree>/.codex/rules/hive.rules. `forbidden` beats `allow`;
# rules match literal argv prefixes only, so agents must run `hive work ...`
# as its own command (the preamble says so).
RULES = """\
# Written by hive for this run. Do not edit.
prefix_rule(["git", "push"], decision="forbidden")
prefix_rule(["hive", "work"], decision="allow")
"""
RULES_FILE = ".codex/rules/hive.rules"


def _trust(worktree: str) -> str:
    return f'projects={{"{worktree}"={{trust_level="trusted"}}}}'


# Codex has no dedicated flag: the effort goes through `-c`. Its documented
# levels stop at xhigh. The 0.175 binary also seems to know "max", but
# --strict-config makes an unknown value fatal on older versions and not
# every model takes it, so "max" is sent as "xhigh". Keep in step with
# work.models.EFFORT_FALLBACK (tests compare them).
EFFORT_FALLBACK = {"max": "xhigh"}


def _effort(req: StepRequest) -> list[str]:
    if not req.effort:
        return []
    level = EFFORT_FALLBACK.get(req.effort, req.effort)
    return ["-c", f'model_reasoning_effort="{level}"']


class CodexRunner:
    name = "codex"
    presets_session_id = False
    env_allow = ("CODEX_HOME",)
    fatal_exit_codes = frozenset({2})  # a bad flag or config key

    def filter_env(self, env: dict[str, str]) -> dict[str, str]:
        return env

    def _exec_flags(self, req: StepRequest) -> list[str]:
        argv = ["--json", "--ignore-user-config", "--strict-config"]
        if req.model:
            argv += ["-m", req.model]
        argv += _effort(req)
        argv += ["-c", 'approval_policy="never"', "-c", _trust(str(req.worktree))]
        if not req.subagents:
            argv += ["-c", "agents.enabled=false"]
        if req.output_file:
            argv += ["-o", str(req.output_file)]
        return argv

    def headless_argv(self, req: StepRequest) -> list[str]:
        argv = ["codex", "exec", *self._exec_flags(req)]
        return [*argv, "--sandbox", "workspace-write", req.prompt]

    def interactive_argv(self, req: StepRequest) -> list[str]:
        argv = ["codex", "-c", _trust(str(req.worktree))]
        if req.model:
            argv += ["-m", req.model]
        return [*argv, *_effort(req), req.prompt]

    def resume_argv(
        self, req: StepRequest, session_id: str, message: str | None, *, headless: bool
    ) -> list[str]:
        if not headless:
            return ["codex", "resume", session_id, *([message] if message else [])]
        # `exec resume` has no -s: pass the sandbox through -c again.
        argv = ["codex", "exec", "resume", *self._exec_flags(req)]
        argv += ["-c", 'sandbox_mode="workspace-write"']
        return [*argv, session_id, message or ""]

    def parse_line(self, line: str) -> list[AgentEvent]:
        try:
            event = json.loads(line)
        except ValueError:
            return []
        if not isinstance(event, dict):
            return []
        kind = event.get("type")
        if kind == "thread.started":
            return [AgentEvent("session", "thread started", event.get("thread_id"))]
        if kind in ("item.completed", "item.started", "item.updated"):
            return _item(event.get("item") or {}, done=kind == "item.completed")
        if kind == "turn.completed":
            usage = event.get("usage") or {}
            tokens = {k: v for k, v in usage.items() if isinstance(v, int)}
            return [AgentEvent("result", tokens=tokens)]
        if kind == "turn.failed":
            message = str((event.get("error") or {}).get("message", "turn failed"))
            return [_failure(event, message)]
        if kind == "error":
            message = str(event.get("message", ""))
            if "usage_limit" in message:
                return [_failure(event, message)]
        return []


def _failure(event: dict, message: str) -> AgentEvent:
    if "usage_limit" not in message and "usage limit" not in message.lower():
        return AgentEvent("error", message, failed=True, error_kind="cli")
    return AgentEvent(
        "error",
        message,
        failed=True,
        error_kind="usage_limit",
        retry_at=reset_time(event, message),
    )


_ISO = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})"
)
_IN = re.compile(
    r"try again in\s+((?:\d+\s*(?:days?|hours?|minutes?|seconds?)[\s,]*(?:and\s+)?)+)",
    re.I,
)
_UNIT = {"d": 86400, "h": 3600, "m": 60, "s": 1}


# "try again at 7:37 PM", "try again at 11 pm", "try again at 19:37",
# "try again at Dec 17th, 2026 7:37 PM", "... 7:37 PM (America/Chicago)",
# "... 7:37 PM UTC". A trailing all-caps word other than UTC/GMT, or one
# with an offset ("UTC-06:00"), is an
# unknown zone (None, never the host's zone by guess). The abbreviation is
# case-sensitive, so "or"/"To" never match; "(?![\d:])" keeps "2026" from
# reading as an hour.
_AT = re.compile(
    r"\btry again at\s+"
    r"(?:(?P<month>[A-Za-z]{3})[a-z]*\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s+"
    r"(?:(?P<year>\d{4}),?\s+)?(?:at\s+)?)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?(?![\d:])"
    r"(?:\s*(?P<half>[ap](?:\.m\.|m\b)))?"
    r"(?:\s*\((?P<zone>[^()]+)\)|\s+(?-i:(?P<abbr>[A-Z]{2,5}(?:[+-]\d[\d:]*)?))\b)?",
    re.I,
)
_UTC_NAMES = ("UTC", "GMT")


def reset_time(
    event: dict, message: str, now: float | None = None, local: tzinfo | None = None
) -> float | None:
    """When a usage limit resets, as epoch seconds; None when not stated.

    Reads, in order: `resets_at` (epoch) / `resets_in_seconds`, an ISO time
    in the message, "try again in 2 hours 5 minutes", then a clock time
    "try again at 7:37 PM" (clock_at). `local` is the zone for a clock time
    that names none (default: this host's).
    """
    now = datetime.now(UTC).timestamp() if now is None else now
    readers = (
        lambda: _keyed(event, now),
        lambda: _iso_time(message),
        lambda: _relative(message, now),
        lambda: clock_at(message, now, local),
    )
    for read in readers:
        found = read()
        if found is not None:
            return found
    return None


def _keyed(event: dict, now: float) -> float | None:
    found = _find_key(event, ("resets_at", "resets_in_seconds"))
    if not found:
        return None
    key, value = found
    return float(value) if key == "resets_at" else now + float(value)


def _iso_time(message: str) -> float | None:
    iso = _ISO.search(message)
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso.group(0).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _relative(message: str, now: float) -> float | None:
    rel = _IN.search(message)
    if not rel:
        return None
    parts = re.findall(r"(\d+)\s*([dhms])", rel.group(1).lower())
    return now + sum(int(n) * _UNIT[u] for n, u in parts)


def clock_at(message: str, now: float, local: tzinfo | None = None) -> float | None:
    """ "try again at 7:37 PM" and its kin as epoch seconds. A bare clock is
    its next occurrence after `now`; a date without a year is this year or
    the next; a stated year is taken as is. No zone means `local` (default:
    this host's). None for an unknown zone, an out-of-range clock, a
    one-digit 24-hour clock ("7:37": ambiguous) or no such text, never a
    guess."""
    found = _AT.search(message)
    if not found:
        return None
    zone = _at_zone(found, local, now)
    clock = _at_clock(found)
    if zone is None or clock is None:
        return None
    base = datetime.fromtimestamp(now, zone)
    if found["month"] is None:
        return limit_clock.next_clock(base, clock)
    return limit_clock.on_date(base, clock, found["month"], found["day"], found["year"])


def _at_zone(found: re.Match, local: tzinfo | None, now: float) -> tzinfo | None:
    if found["abbr"]:
        return UTC if found["abbr"] in _UTC_NAMES else None
    return limit_clock.zone(found["zone"], local, now)


def _at_clock(found: re.Match) -> tuple[int, int] | None:
    if found["half"]:
        half = found["half"].replace(".", "")
        return limit_clock.clock12(found["hour"], found["minute"], half)
    if found["minute"] is None or len(found["hour"]) != 2:
        return None  # "try again at 19" or "7:37": not a clock hive can read
    return limit_clock.clock24(found["hour"], found["minute"])


def _find_key(data, keys) -> tuple[str, float] | None:
    if isinstance(data, dict):
        for key, value in data.items():
            if key in keys and isinstance(value, (int, float)):
                return key, value
            found = _find_key(value, keys)
            if found:
                return found
    return None


def _item(item: dict, *, done: bool) -> list[AgentEvent]:
    kind = item.get("type")
    if kind == "agent_message" and done:
        return [AgentEvent("message", str(item.get("text", "")))]
    if kind == "command_execution" and done:
        status = item.get("status")
        text = f"$ {item.get('command', '')} -> {status}"
        if item.get("exit_code") is not None:
            text += f" ({item['exit_code']})"
        return [AgentEvent("tool", text)]
    if kind == "error":  # alone it is not fatal
        return [AgentEvent("other", str(item.get("message", "")))]
    return []


def parse_version(text: str) -> tuple[int, int, int] | None:
    """`codex-cli 0.175.0` -> (0, 175, 0)."""
    for word in text.split():
        parts = word.split(".")
        if len(parts) == 3 and all(p.isdigit() for p in parts):
            return (int(parts[0]), int(parts[1]), int(parts[2]))
    return None
