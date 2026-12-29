"""GitHub Copilot CLI as a `hive work` step runner (json output).

`-p` does not expand `/skill`: the runner sends the SKILL.md body instead
(see work.skills.skill_body). Never pass --no-auto-update: it falls back to a
bundled build without --trust-folder.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .runner import AgentEvent, StepRequest

# Headless Copilot denies whatever no rule allows, and matches shell rules by
# the command's first word only (`hive`, not `hive work`). So: every tool is
# allowed, and deny rules (which win over --allow-all-tools) block the push.
ALLOW = ("shell(hive:*)",)
DENY = ("shell(git push)",)

# session.error errorType values that name an account limit.
_USAGE_TYPE = "quota"
_RATE_TYPE = "rate_limit"
# The same limits by their text, for events with no errorType or another one.
# Usage: "Quota exceeded", "No remaining quota for premium requests", "usage
# limit". Never a full disk ("disk quota exceeded") or a quota.json.
_USAGE_LIMIT = re.compile(
    r"(?<!disk )(?<![/\\.])\bquota\b(?!\.\w|[/\\])|\busage limit\b", re.I
)
# Rate: "you've hit a rate limit", "rate limited", "You've reached your weekly
# rate limit", "Copilot received too many requests". Never a bare "limit"
# ("prompt token count of N exceeds the limit of M").
_RATE_LIMIT = re.compile(r"\brate[ _-]?limit|\btoo many requests\b", re.I)

TOKEN_VAR = "COPILOT_GITHUB_TOKEN"
# A fine-grained PAT. Only one with the single "Copilot Requests" permission
# belongs here; classic tokens (ghp_) carry the user's whole account.
FINE_GRAINED_PREFIX = "github_pat_"


def keychain_login(env: Mapping[str, str]) -> bool:
    """Copilot is logged in through the keychain: its config lists a user.
    The config is JSON with comments; anything unreadable counts as no."""
    home = env.get("COPILOT_HOME") or str(Path(env.get("HOME", "~")) / ".copilot")
    try:
        text = (Path(home).expanduser() / "config.json").read_text(encoding="utf-8")
        data = json.loads(re.sub(r"^\s*//.*$", "", text, flags=re.M))
    except OSError, ValueError:
        return False
    return isinstance(data, dict) and bool(data.get("loggedInUsers"))


def token_problem(env: Mapping[str, str]) -> str | None:
    """Why COPILOT_GITHUB_TOKEN cannot be passed, when it is set and needed."""
    token = env.get(TOKEN_VAR)
    if not token or keychain_login(env) or token.startswith(FINE_GRAINED_PREFIX):
        return None
    return (
        f"{TOKEN_VAR} is not a fine-grained token; hive passes only a "
        'fine-grained PAT with the single "Copilot Requests" permission'
    )


class CopilotRunner:
    name = "copilot"
    presets_session_id = True
    # GH_TOKEN and GITHUB_TOKEN are never passed (runner.ENV_DENY).
    env_allow = ("COPILOT_HOME", TOKEN_VAR)
    fatal_exit_codes: frozenset[int] = frozenset()

    def filter_env(self, env: dict[str, str]) -> dict[str, str]:
        """Pass the token only when Copilot needs it and it is fine-grained."""
        if TOKEN_VAR in env and (keychain_login(env) or token_problem(env)):
            return {k: v for k, v in env.items() if k != TOKEN_VAR}
        return env

    def _common(self, req: StepRequest) -> list[str]:
        argv: list[str] = ["--allow-all-tools"]
        if req.model:
            argv += ["--model", req.model]
        if req.effort:  # takes none, minimal, low, medium, high, xhigh, max
            argv += ["--reasoning-effort", req.effort]
        for tool in (*ALLOW, *req.allow_tools):
            argv += ["--allow-tool", tool]
        for tool in DENY:
            argv += ["--deny-tool", tool]
        for folder in req.plugin_dirs:
            argv += ["--plugin-dir", str(folder)]
        return argv

    def headless_argv(self, req: StepRequest) -> list[str]:
        argv = ["copilot", "-p", req.prompt, "--output-format", "json"]
        if req.session_id:
            argv += ["--session-id", req.session_id]
        return argv + ["--no-ask-user"] + self._common(req)

    def interactive_argv(self, req: StepRequest) -> list[str]:
        return ["copilot", *self._common(req), "-i", req.prompt]

    def resume_argv(
        self, req: StepRequest, session_id: str, message: str | None, *, headless: bool
    ) -> list[str]:
        argv = ["copilot", f"--resume={session_id}"]
        if headless:
            argv += ["-p", message or "", "--output-format", "json", "--no-ask-user"]
        elif message:
            argv += ["-i", message]
        return argv + self._common(req)

    def parse_line(self, line: str) -> list[AgentEvent]:
        try:
            event = json.loads(line)
        except ValueError:
            return []
        if not isinstance(event, dict):
            return []
        kind = str(event.get("type", ""))
        data = event.get("data") if isinstance(event.get("data"), dict) else event
        handler = _HANDLERS.get(kind)
        if handler is None and kind.startswith("tool."):
            handler = _tool
        return handler(kind, data) if handler else []


def _message(kind: str, data: dict) -> list[AgentEvent]:
    text = _text(data)
    final = data.get("phase") == "final_answer"
    return [AgentEvent("message" if final else "other", text)] if text else []


def _tool(kind: str, data: dict) -> list[AgentEvent]:
    return [AgentEvent("tool", _text(data) or kind)]


def _limit_kind(error_type: object, text: str) -> str:
    """usage_limit, rate_limit or cli. errorType and text count the same; a
    usage limit wins over a rate limit."""
    if error_type == _USAGE_TYPE or _USAGE_LIMIT.search(text):
        return "usage_limit"
    if error_type == _RATE_TYPE or _RATE_LIMIT.search(text):
        return "rate_limit"
    return "cli"


def _error(kind: str, data: dict) -> list[AgentEvent]:
    text = _text(data) or "copilot session error"
    error_kind = _limit_kind(data.get("errorType"), text)
    return [AgentEvent("error", text, failed=True, error_kind=error_kind)]


def _result(kind: str, data: dict) -> list[AgentEvent]:
    return [
        AgentEvent(
            "result",
            session_id=data.get("sessionId") or data.get("session_id"),
            premium_requests=_find(data, ("premiumRequests", "premium_requests")),
        )
    ]


_HANDLERS = {
    "assistant.message": _message,
    "tool_call": _tool,
    "session.error": _error,
    "result": _result,
}


def _text(data: dict) -> str:
    for key in ("content", "text", "message"):
        value = data.get(key)
        if isinstance(value, str):
            return value
    return ""


def _find(data: Any, keys: tuple[str, ...]) -> float | None:
    """Look for a usage number anywhere in the event (shapes vary by version)."""
    if isinstance(data, dict):
        for key, value in data.items():
            if key in keys and isinstance(value, (int, float)):
                return float(value)
            found = _find(value, keys)
            if found is not None:
                return found
    return None
