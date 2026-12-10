"""Registry of `hive work` agent runners: one entry per agent module."""

from __future__ import annotations

from .run_claude import ClaudeRunner
from .run_codex import CodexRunner
from .run_copilot import CopilotRunner
from .runner import AgentRunner

RUNNERS: dict[str, AgentRunner] = {
    "claude": ClaudeRunner(),
    "copilot": CopilotRunner(),
    "codex": CodexRunner(),
}


def get(name: str) -> AgentRunner:
    return RUNNERS[name]
