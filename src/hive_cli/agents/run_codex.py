"""OpenAI Codex CLI as a `hive work` step runner (codex exec --json).

The session id cannot be preset: it arrives as `thread.started.thread_id`.
Codex parses loosely: unknown events and fields are ignored, because the CLI
ships several releases a week. A sandbox-rejected command is a failed
`command_execution` item while the run still exits 0, so item status counts.
"""

from __future__ import annotations

import json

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


class CodexRunner:
    name = "codex"
    presets_session_id = False
    env_allow = ("CODEX_HOME",)

    def _exec_flags(self, req: StepRequest) -> list[str]:
        argv = ["--json", "--ignore-user-config", "--strict-config"]
        if req.model:
            argv += ["-m", req.model]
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
        return [*argv, req.prompt]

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
            limit = "usage_limit" if "usage_limit" in message else "cli"
            return [AgentEvent("error", message, failed=True, error_kind=limit)]
        if kind == "error":
            message = str(event.get("message", ""))
            if "usage_limit_reached" in message:
                return [
                    AgentEvent("error", message, failed=True, error_kind="usage_limit")
                ]
        return []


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
