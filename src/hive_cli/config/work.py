"""`work:` section of hive.yml: settings for the `hive work` ticket pipeline.

Every model here forbids unknown keys: a typo in a backend name or a bucket
setting should fail at load time, not halfway through a run. `artifacts` and
`forge_identity` are replaced whole when config layers merge (see
`merge.REPLACE_WHOLE`), so their cross-field checks see one layer's keys only.
"""

from __future__ import annotations

from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import SettingsConfigDict

from ..core.errors import HiveError
from .base import HiveBaseSettings


class S3StoreConfig(BaseModel):
    """Where the `s3` artifact store writes."""

    model_config = ConfigDict(extra="forbid")

    bucket: str
    prefix: str = "hive/"
    endpoint: str | None = None
    region: str | None = None


class AgentAuthConfig(BaseModel):
    """How agents log in on this host. `login`: the agent's own login on
    disk (the default). A pod has no browser, so it passes a token or key
    from the environment, by that exact name only."""

    model_config = ConfigDict(extra="forbid")

    claude: Literal["login", "oauth_token", "api_key"] = Field(
        default="login",
        description="login: Claude's own login. oauth_token: pass "
        "CLAUDE_CODE_OAUTH_TOKEN (from `claude setup-token`). api_key: pass "
        "ANTHROPIC_API_KEY (billed per use).",
    )
    codex: Literal["login", "api_key"] = Field(
        default="login",
        description="login: $CODEX_HOME/auth.json. api_key: pass CODEX_API_KEY.",
    )


class ArtifactsConfig(BaseModel):
    """One artifact store per repo; backends are never mixed."""

    model_config = ConfigDict(extra="forbid")

    backend: Literal["forge", "s3", "local"] = "local"
    s3: S3StoreConfig | None = None
    local_dir: str | None = Field(
        default=None,
        description="Folder for the local store; default "
        "~/.local/share/hive/work/<repo>/<ticket>/.",
    )

    @model_validator(mode="after")
    def _backend_settings_match(self) -> ArtifactsConfig:
        if self.backend == "s3" and self.s3 is None:
            raise ValueError("backend 's3' needs an 's3:' block with a bucket")
        if self.backend != "s3" and self.s3 is not None:
            raise ValueError(f"'s3:' is set but backend is '{self.backend}'")
        if self.backend != "local" and self.local_dir is not None:
            raise ValueError(f"'local_dir' is set but backend is '{self.backend}'")
        return self


class ForgeIdentityConfig(BaseModel):
    """Who the runner acts as on the forge."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["github_app", "token"] = "token"
    app_id: int | None = Field(
        default=None, description="The GitHub App's id (github_app mode)"
    )
    private_key_env: str | None = Field(
        default=None,
        description="The env var holding the app's PEM private key. hive reads "
        "it, and never passes it to agents, shell steps or gh",
    )

    @model_validator(mode="after")
    def _app_needs_key(self) -> ForgeIdentityConfig:
        if self.mode == "github_app" and (
            self.app_id is None or not self.private_key_env
        ):
            raise ValueError("mode 'github_app' needs app_id and private_key_env")
        return self


class GiteaConfig(BaseModel):
    """The Gitea or Forgejo server of `gitea:owner/repo#N` tickets. The
    token comes from HIVE_GITEA_TOKEN only (never from config)."""

    model_config = ConfigDict(extra="forbid")

    url: str = Field(
        description="The server's web address: http(s)://host[:port][/subpath], "
        "without /api"
    )

    @field_validator("url")
    @classmethod
    def _http_url(cls, value: str) -> str:
        parts = urlsplit(value.strip())
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("url must be http(s)://host[:port][/subpath]")
        if parts.query or parts.fragment:
            raise ValueError("url must not have a query or a fragment")
        return value.strip().rstrip("/")


class ForgeReportsConfig(BaseModel):
    """What a run shows on the pull request beyond its status comment."""

    model_config = ConfigDict(extra="forbid")

    reviews: bool = Field(
        default=False,
        description="Post review findings as pull request review comments, "
        "and resolve hive's own threads once a newer round replaces them",
    )
    checks: bool = Field(
        default=False,
        description="Set a commit status per step (hive/<step path>) on the "
        "pull request's head commit, or in github_app mode a check run with "
        "the findings as annotations",
    )
    thread_replies: bool = Field(
        default=False,
        description="With reviews: before hive resolves its own thread, reply "
        "with the commit a newer round reviewed",
    )
    in_progress: bool = Field(
        default=False,
        description="With checks in github_app mode: a step's check run starts "
        "as in_progress when the step starts and completes with its result",
    )
    minimize_outdated: bool = Field(
        default=False,
        description="With the forge artifact store on GitHub: when a step records "
        "a newer result, minimize the comments of its previous result as outdated",
    )


class IssueLabelSignal(BaseModel):
    """Where a workflow state lives on a GitHub issue: a label."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["issue_label"]
    label: str = Field(min_length=1)


_DURATION = r"^(\d+h)?(\d+m)?(\d+s)?$"


def _positive(value: int | str) -> int | str:
    """A duration (seconds, or 30m, 1h): more than zero."""
    if isinstance(value, int):
        total = value
    else:
        units = {"h": 3600, "m": 60, "s": 1}
        number, total = "", 0
        for char in value:
            if char.isdigit():
                number += char
            else:
                total += int(number) * units[char]
                number = ""
    if total <= 0:
        raise ValueError("a duration must be more than zero")
    return value


class WorkConfig(HiveBaseSettings):
    """Settings for `hive work`."""

    model_config = SettingsConfigDict(env_prefix="HIVE_WORK_", extra="forbid")

    workflow_by_label: Annotated[dict[str, str], Field(default_factory=dict)]
    artifacts: Annotated[ArtifactsConfig, Field(default_factory=ArtifactsConfig)]
    agent_auth: Annotated[AgentAuthConfig, Field(default_factory=AgentAuthConfig)]
    shell_env_deny: Annotated[
        list[str],
        Field(
            default_factory=list,
            description="Env names (globs allowed) that shell steps never get, "
            "for example GH_TOKEN on a background worker. Shell steps run code "
            "the agents wrote. The names work.agent_auth lets through for "
            "agents and the s3 store's AWS_* keys are always left out.",
        ),
    ]
    forge_identity: Annotated[
        ForgeIdentityConfig, Field(default_factory=ForgeIdentityConfig)
    ]
    forge_reports: Annotated[
        ForgeReportsConfig, Field(default_factory=ForgeReportsConfig)
    ]
    gitea: GiteaConfig | None = Field(
        default=None,
        description="The Gitea or Forgejo server for gitea:owner/repo#N tickets",
    )
    ticket_source: Literal["local", "github"] | None = Field(
        default=None,
        description="Where `hive ticket new` creates tickets. Unset: it asks "
        "for --source.",
    )
    usage_limit_max_wait: (
        int | Annotated[str, Field(pattern=r"^(\d+h)?(\d+m)?(\d+s)?$", min_length=2)]
    ) = Field(
        default="6h",
        description="Longest wait for an agent's usage limit to reset "
        "(seconds, or 30m, 6h). A later reset sends the ticket to a human.",
    )
    state_labels: Annotated[
        dict[str, IssueLabelSignal],
        Field(
            default_factory=dict,
            description="Workflow state -> the GitHub label that holds it. "
            "Unmapped states use hive:<state>.",
        ),
    ]
    answer_quiet_period: (
        int | Annotated[str, Field(pattern=_DURATION, min_length=2)]
    ) = Field(
        default="5m",
        description="How long the replies to a question on a GitHub issue "
        "must be quiet before they count as the answer (seconds, or 5m, 1h).",
    )
    # Set when the YAML `work:` section was invalid and defaults stand in.
    _problems: list[str] = PrivateAttr(default_factory=list)

    @field_validator("answer_quiet_period")
    @classmethod
    def _quiet_positive(cls, value: int | str) -> int | str:
        return _positive(value)

    @classmethod
    def lenient(cls, value: object) -> WorkConfig:
        """Validate `work:`, or fall back to defaults and keep the problems.

        A typo in `work:` must not break `hive wt`, `hive run` and the rest;
        `hive work` commands call `checked()` and refuse to run instead.
        """
        try:
            return cls.model_validate(value if value is not None else {})
        except ValidationError as exc:
            fallback = cls()
            fallback._problems = [
                "work."
                + ".".join(str(p) for p in err["loc"])
                + ": "
                + err["msg"].removeprefix("Value error, ")
                for err in exc.errors()
            ]
            return fallback

    def checked(self) -> WorkConfig:
        """This config, or a HiveError listing what is wrong with `work:`."""
        if self._problems:
            raise HiveError(
                "invalid work: section in hive config:\n  "
                + "\n  ".join(self._problems),
                hint="run `hive config schema` for the allowed keys",
            )
        return self
