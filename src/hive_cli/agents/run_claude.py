"""Claude Code as a `hive work` step runner (stream-json, preset session id)."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Mapping
from datetime import datetime, tzinfo
from pathlib import Path

from . import limit_clock
from .runner import AgentEvent, StepRequest

ALLOW = ("Bash(hive work *)",)
DENY = ("Bash(git push *)", "Bash(git push)")
_NOT_SLUG = re.compile(r"[^A-Za-z0-9]")
# Older Claude Code: "Claude AI usage limit reached|<epoch>".
_EPOCH = re.compile(r"limit reached\|(\d{9,11})", re.I)
# "resets 11pm", "Resets at 5pm", "resets 11:30pm (America/Chicago)",
# "resets Dec 16, 5am (Europe/London)", "resets Jan 2 at 5am".
_RESETS = re.compile(
    r"\bresets\s+(?:at\s+)?"
    r"(?:(?P<month>[A-Za-z]{3})[a-z]*\.?\s+(?P<day>\d{1,2})(?:,|\s+at)?\s+)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<half>[ap]m)\b"
    r"(?:\s*\((?P<zone>[^()]+)\))?",
    re.I,
)
# Usage-limit failures Claude Code prints: "Claude usage limit reached",
# "You've hit your 5-hour limit", "You've hit your limit", "monthly spend
# limit". Never a bare "limit": "Context limit reached" and "Budget limit
# reached" are plain errors.
_USAGE_LIMIT = re.compile(
    r"\b(?:usage|spend|session|weekly|daily|monthly)[ _-]limit"
    r"|\b\d+-hour limit"
    r"|\bhit your "
    r"(?:(?!context|token|length|input|output|prompt|budget|file|size|upload|image"
    r"|rate)[\w'\u2019-]+ ){0,3}limit\b",
    re.I,
)
# Rate limits: "rate limit exceeded", an API 429 rate_limit_error, "rate
# limited", "Server is temporarily limiting requests".
_RATE_LIMIT = re.compile(r"\brate[ _-]?limit|\blimiting requests\b", re.I)
# "Server is temporarily limiting requests (not your usage limit)".
_NOT_USAGE_LIMIT = re.compile(r"\bnot your usage limit\b", re.I)


def limit_kind(text: str) -> str | None:
    """The limit a failed result's text names: "usage_limit" (usage, spend,
    session, N-hour limits), "rate_limit", or None. A usage limit wins when
    the text names both. Context, token, length, budget and file size limits
    are None."""
    if _USAGE_LIMIT.search(_NOT_USAGE_LIMIT.sub("", text)):
        return "usage_limit"
    return "rate_limit" if _RATE_LIMIT.search(text) else None


def project_slug(cwd: Path) -> str:
    """Claude Code's folder name for a project: each character that is not a
    letter or digit becomes '-'."""
    return _NOT_SLUG.sub("-", str(cwd))


def has_session(cwd: Path, session_id: str, env: Mapping[str, str]) -> bool:
    """Would `claude --resume <session_id>` started in `cwd` find the session?
    Claude keeps a transcript at <config>/projects/<slug of cwd>/<id>.jsonl
    (<config>: CLAUDE_CONFIG_DIR, else ~/.claude). Checks cwd as given and
    resolved. The caller validates session_id (a UUID)."""
    root = Path(env.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
    return any(
        (root / project_slug(d) / f"{session_id}.jsonl").is_file()
        for d in {cwd, cwd.resolve()}
    )


class ClaudeRunner:
    name = "claude"
    presets_session_id = True
    # ANTHROPIC_API_KEY stays out: it bypasses the subscription. A host opts
    # in with work.agent_auth (runner.AUTH_ENV). CLAUDE_CONFIG_DIR carries
    # hive's profile isolation.
    env_allow = ("CLAUDE_CONFIG_DIR",)
    fatal_exit_codes: frozenset[int] = frozenset()

    def filter_env(self, env: dict[str, str]) -> dict[str, str]:
        return env

    def _common(self, req: StepRequest) -> list[str]:
        argv: list[str] = []
        if req.model:
            argv += ["--model", req.model]
        if req.effort:  # `--effort <level>`: low, medium, high, xhigh, max
            argv += ["--effort", req.effort]
        for folder in req.plugin_dirs:
            argv += ["--plugin-dir", str(folder)]
        argv += ["--allowedTools", ",".join((*ALLOW, *req.allow_tools))]
        argv += ["--disallowedTools", ",".join(DENY)]
        return argv

    def headless_argv(self, req: StepRequest) -> list[str]:
        argv = ["claude", "-p", req.prompt, "--output-format", "stream-json"]
        argv += ["--verbose"]
        if req.session_id:
            argv += ["--session-id", req.session_id]
        return argv + self._common(req)

    def interactive_argv(self, req: StepRequest) -> list[str]:
        argv = ["claude"]
        if req.session_id:
            argv += ["--session-id", req.session_id]
        # `--allowedTools`/`--disallowedTools` take a variadic list: without
        # `--`, Claude reads the prompt as one more tool rule.
        return argv + self._common(req) + ["--", req.prompt]

    def resume_argv(
        self, req: StepRequest, session_id: str, message: str | None, *, headless: bool
    ) -> list[str]:
        argv = ["claude", "--resume", session_id]
        if headless:
            argv += ["-p", message or "", "--output-format", "stream-json"]
            argv += ["--verbose"]
            return argv + self._common(req)
        return argv + self._common(req) + (["--", message] if message else [])

    def parse_line(self, line: str) -> list[AgentEvent]:
        try:
            event = json.loads(line)
        except ValueError:
            return []
        if not isinstance(event, dict):
            return []
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            return [_init(event)]
        if kind == "assistant":
            return _assistant(event)
        if kind == "result":
            text = event.get("result") or ""
            failed = bool(event.get("is_error")) or event.get("subtype") != "success"
            limit = limit_kind(text) if failed else None
            return [
                AgentEvent(
                    "result",
                    text,
                    session_id=event.get("session_id"),
                    failed=failed,
                    error_kind=limit,
                    retry_at=clock_reset(text) if limit else None,
                    cost_usd=event.get("total_cost_usd"),
                )
            ]
        return []


def clock_reset(
    text: str, now: float | None = None, local: tzinfo | None = None
) -> float | None:
    """When a Claude usage or rate limit resets, as epoch seconds; None when
    the text names no time hive can read. Forms: "limit reached|<epoch>", "resets
    11pm", "Resets at 5pm", "resets 11:30pm (America/Chicago)", "resets Dec
    16, 5am (Europe/London)". A clock time is its next occurrence after
    `now`; no zone means `local` (default: this host's zone); an unknown
    zone is None, never a guess."""
    now = time.time() if now is None else now
    if epoch := _EPOCH.search(text):
        return float(epoch.group(1))
    found = _RESETS.search(text)
    if not found:
        return None
    zone = limit_clock.zone(found["zone"], local, now)
    clock = limit_clock.clock12(found["hour"], found["minute"], found["half"])
    if zone is None or clock is None:
        return None
    base = datetime.fromtimestamp(now, zone)
    if found["month"] is None:
        return limit_clock.next_clock(base, clock)
    return limit_clock.on_date(base, clock, found["month"], found["day"])


def _init(event: dict) -> AgentEvent:
    """`system/init`: what the session loaded. Parsed loosely: skills may be
    listed under `skills` or only as `slash_commands`. Plugin skills are
    named `<plugin>:<skill>`."""
    names: list[str] = []
    listed = any(key in event for key in ("skills", "slash_commands"))
    for key in ("skills", "slash_commands"):
        for item in event.get(key) or []:
            name = item.get("name") if isinstance(item, dict) else item
            if isinstance(name, str):
                names.append(name.lstrip("/"))
    return AgentEvent(
        "session",
        "session started",
        event.get("session_id"),
        skills=tuple(names) if listed else None,  # None: cannot check
        auth=_auth(event.get("apiKeySource")),
    )


def _auth(source: object) -> str | None:
    """`apiKeySource` from init: "none" means the subscription login;
    anything else names the API key that pays for the run."""
    if not isinstance(source, str) or not source:
        return None
    return "subscription" if source == "none" else f"api key ({source})"


def _assistant(event: dict) -> list[AgentEvent]:
    out = []
    content = (event.get("message") or {}).get("content") or []
    for block in content if isinstance(content, list) else []:
        if block.get("type") == "text" and block.get("text"):
            out.append(AgentEvent("message", block["text"]))
        elif block.get("type") == "tool_use":
            detail = json.dumps(block.get("input") or {})[:200]
            out.append(AgentEvent("tool", f"{block.get('name')} {detail}"))
    return out
