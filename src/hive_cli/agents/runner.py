"""The AgentRunner seam: how one `hive work` step starts an agent.

Each agent (claude, copilot, codex) is one module with argv builders and a
stream parser; `headless.py` runs the process. Adding an agent means one
module plus one entry in `RUNNERS` (see `runners.py`).

Rules for every agent (plan, "Rules for all three"):
- the environment is built from an allowlist, never by stripping a parent
  session's variables;
- `hive work done|ask|findings` are always allowed, `git push` is always
  denied, and agents get no forge or storage credentials (`NEVER`, the
  Gitea token included);
- an agent's own login key passes only by exact name, and only when the
  host opts in (`work.agent_auth`, `AUTH_ENV`), for example in a pod.
"""

from __future__ import annotations

import fnmatch
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol

# Variables an agent process may inherit. Patterns use fnmatch.
BASE_ENV_ALLOW: tuple[str, ...] = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "TERM",
    "COLORTERM",
    "LANG",
    "LC_*",
    "TZ",
    "TMPDIR",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
    "XDG_STATE_HOME",
    "XDG_RUNTIME_DIR",
    "HIVE_WORK_*",
)
# Never passed to an agent, whatever an agent's auth grants.
NEVER: tuple[str, ...] = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "AWS_*",
    "HIVE_GITHUB_APP_KEY",
    "HIVE_GITEA_TOKEN",
)
# Never passed, even when a pattern above (or an agent's list) matches.
ENV_DENY: tuple[str, ...] = (
    "CLAUDECODE",
    "CLAUDE_CODE_*",
    "CLAUDE_PID",
    "CLAUDE_EFFORT",
    *NEVER,
)
# work.agent_auth mode -> the exact names that login needs. A granted name
# passes ENV_DENY (CLAUDE_CODE_OAUTH_TOKEN is a CLAUDE_CODE_* name), never NEVER.
AUTH_ENV: dict[str, dict[str, tuple[str, ...]]] = {
    "claude": {
        "login": (),
        "oauth_token": ("CLAUDE_CODE_OAUTH_TOKEN",),
        "api_key": ("ANTHROPIC_API_KEY",),
    },
    "codex": {"login": (), "api_key": ("CODEX_API_KEY",)},
}


def auth_grants(agent: str, mode: str) -> tuple[str, ...]:
    """The names an agent's login `mode` lets through; () when unknown."""
    return AUTH_ENV.get(agent, {}).get(mode, ())


def _matches(name: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatchcase(name, p) for p in patterns)


def clean_env(
    parent: Mapping[str, str],
    allow: tuple[str, ...] = (),
    extra: Mapping[str, str] | None = None,
    *,
    grant: tuple[str, ...] = (),
    deny: tuple[str, ...] = (),
) -> dict[str, str]:
    """Allowlisted copy of `parent`, plus `extra` (step env, HIVE_WORK_*).
    `grant`: exact names (an agent's login) that pass ENV_DENY, not NEVER.
    `deny`: names or globs treated like NEVER (a configured app key)."""
    patterns = BASE_ENV_ALLOW + allow
    never = NEVER + deny
    env = {
        k: v
        for k, v in parent.items()
        if (k in grant and not _matches(k, never))
        or (_matches(k, patterns) and not _matches(k, ENV_DENY + deny))
    }
    # A step's own env may not bring a forge or cloud key back either.
    env.update({k: v for k, v in (extra or {}).items() if not _matches(k, never)})
    return env


@dataclass(frozen=True)
class StepRequest:
    worktree: Path
    prompt: str
    model: str | None = None
    effort: str | None = None  # low|medium|high|xhigh|max; runners map it
    session_id: str | None = None  # preset when the agent supports it
    env: Mapping[str, str] = field(default_factory=dict)
    plugin_dirs: tuple[Path, ...] = ()
    allow_tools: tuple[str, ...] = ()  # agent-specific tool patterns
    output_file: Path | None = None  # codex -o <last message file>
    subagents: bool = True


@dataclass(frozen=True)
class AgentEvent:
    """One readable line for the pane view, plus what the runner needs."""

    kind: Literal["session", "message", "tool", "result", "error", "other"]
    text: str = ""
    session_id: str | None = None
    failed: bool = False
    error_kind: str | None = None  # usage_limit | rate_limit | cli | startup
    retry_at: float | None = None  # usage or rate limit: its reset (epoch s)
    cost_usd: float | None = None
    premium_requests: float | None = None
    tokens: Mapping[str, int] = field(default_factory=dict)
    # "session" events from agents that report their setup (Claude's
    # system/init): the skills it loaded. None: not reported.
    skills: tuple[str, ...] | None = None
    # Who pays: "subscription", or "api key (<source>)". None: not reported.
    auth: str | None = None


class StopStep(Exception):
    """Raised by an `on_event` callback to end the step at once (for example,
    a startup check failed). `headless.run` kills the agent and reports
    `error_kind="startup"` with this message."""


@dataclass
class StepResult:
    exit_code: int
    session_id: str | None = None
    failed: bool = False  # the stream reported a failure
    error_kind: str | None = None
    retry_at: float | None = None
    final_text: str = ""
    cost_usd: float | None = None
    premium_requests: float | None = None
    tokens: dict[str, int] = field(default_factory=dict)
    got_result: bool = False  # the agent's final result event arrived
    auth: str | None = None
    error_text: str = ""  # the last failure the stream reported, verbatim

    def absorb(self, event: AgentEvent) -> None:
        self.session_id = event.session_id or self.session_id
        self.failed = self.failed or event.failed
        self.error_kind = event.error_kind or self.error_kind
        self.retry_at = event.retry_at or self.retry_at
        self.got_result = self.got_result or event.kind == "result"
        self.auth = event.auth or self.auth
        if event.kind in ("message", "result") and event.text:
            self.final_text = event.text
        if event.failed and event.text:
            self.error_text = event.text
        if event.cost_usd is not None:
            self.cost_usd = event.cost_usd
        if event.premium_requests is not None:
            self.premium_requests = event.premium_requests
        for key, value in event.tokens.items():
            self.tokens[key] = self.tokens.get(key, 0) + value


class AgentRunner(Protocol):
    name: str
    presets_session_id: bool
    env_allow: tuple[str, ...]
    # Exit codes that mean "this argv can never work" (a bad flag): the step
    # goes to a human instead of retrying.
    fatal_exit_codes: frozenset[int]

    def filter_env(self, env: dict[str, str]) -> dict[str, str]:
        """Last say on the allowlisted environment (drop what must not pass)."""
        ...

    def headless_argv(self, req: StepRequest) -> list[str]: ...

    def interactive_argv(self, req: StepRequest) -> list[str]: ...

    def resume_argv(
        self, req: StepRequest, session_id: str, message: str | None, *, headless: bool
    ) -> list[str]: ...

    def parse_line(self, line: str) -> list[AgentEvent]: ...


def add_spend(first: StepResult, second: StepResult) -> StepResult:
    """`second` (a resumed run, such as a nudge) with `first`'s spend added in."""
    second.session_id = second.session_id or first.session_id
    second.cost_usd = (
        None
        if first.cost_usd is None and second.cost_usd is None
        else (first.cost_usd or 0.0) + (second.cost_usd or 0.0)
    )
    if first.premium_requests is not None or second.premium_requests is not None:
        second.premium_requests = (first.premium_requests or 0.0) + (
            second.premium_requests or 0.0
        )
    for key, value in first.tokens.items():
        second.tokens[key] = second.tokens.get(key, 0) + value
    return second
