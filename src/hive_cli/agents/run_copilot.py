"""GitHub Copilot CLI as a `hive work` step runner (json output).

`-p` does not expand `/skill`: the runner sends the SKILL.md body instead
(see work.skills.skill_body). Never pass --no-auto-update: it falls back to a
bundled build without --trust-folder.
"""

from __future__ import annotations

import json
from typing import Any

from .runner import AgentEvent, StepRequest

ALLOW = ("shell(hive work:*)",)
DENY = ("shell(git push:*)",)


class CopilotRunner:
    name = "copilot"
    presets_session_id = True
    env_allow = ("COPILOT_HOME", "COPILOT_GITHUB_TOKEN")

    def _common(self, req: StepRequest) -> list[str]:
        argv: list[str] = []
        if req.model:
            argv += ["--model", req.model]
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


def _error(kind: str, data: dict) -> list[AgentEvent]:
    text = _text(data) or "copilot session error"
    limit = "usage_limit" if "limit" in text.lower() else "cli"
    return [AgentEvent("error", text, failed=True, error_kind=limit)]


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
