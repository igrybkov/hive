"""hive work agent runners: argv, env allowlist, stream parsing, process.

Never launches a real agent: argv is checked as data, parsers run on
recorded stream fixtures, and the process test uses a stand-in script.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from hive_cli.agents import headless, limit_clock, run_copilot
from hive_cli.agents import runner as runner_mod
from hive_cli.agents.run_claude import clock_reset
from hive_cli.agents.run_codex import RULES, parse_version, reset_time
from hive_cli.agents.runner import StepRequest, StepResult, StopStep, clean_env
from hive_cli.agents.runners import RUNNERS
from hive_cli.core.cancel import Cancel
from hive_cli.services import work_steps
from hive_cli.work import models


def _alive(pid: int) -> bool:
    """Running, not a zombie waiting for its parent to reap it."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True)
    return not out.stdout.strip().startswith(b"Z") and bool(out.stdout.strip())


STREAMS = Path(__file__).parent / "fixtures" / "work" / "streams"


def req(**kw):
    base = dict(worktree=Path("/wt"), prompt="do it", model="m1", session_id="s-1")
    return StepRequest(**{**base, **kw})


def _z(stamp: str) -> float:
    return datetime.fromisoformat(stamp).timestamp()


NOW = datetime(2026, 12, 15, 3, 3, 41, tzinfo=UTC).timestamp()  # local:8's limit
LIMIT_26 = (
    "You\u2019ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro),"
    " visit https://chatgpt.com/settings/usage to purchase more credits or try again"
    " at 7:37 PM."
)


def parse(name: str, fixture: str) -> StepResult:
    runner = RUNNERS[name]
    result = StepResult(exit_code=0)
    for line in (STREAMS / fixture).read_text().splitlines():
        for event in runner.parse_line(line):
            result.absorb(event)
    return result


def claude_failure(text: str) -> str:
    return json.dumps(
        {
            "type": "result",
            "subtype": "error_during_execution",
            "is_error": True,
            "result": text,
            "session_id": "s",
        }
    )


def copilot_error(text: str, error_type: str | None = None) -> str:
    data = {"message": text}
    if error_type:
        data["errorType"] = error_type
    return json.dumps({"type": "session.error", "data": data})


CLAUDE_LIMITS = [
    "Claude usage limit reached. Resets at 5pm.",
    "You've hit your 5-hour limit \u00b7 resets 11pm (America/Chicago)"
    " \u00b7 out of usage credits",
    "Claude AI usage limit reached|1765861200",
    "You've hit your limit",
    "You\u2019ve hit your usage limit",
    "You've hit your session limit",
    "You've hit your weekly limit",
    "Daily limit reached",
    "monthly limit reached",
    "You've hit your monthly spend limit \u00b7 /usage-credits to raise it",
    "spend limit reached \u00b7 resets Jan 2 at 5am",
    "Usage limit reached",
    # Names both: the usage limit wins.
    'API Error: 429 {"type":"error","error":{"type":"rate_limit_error",'
    '"message":"You have reached your monthly spend limit"}}',
]
CLAUDE_RATE_LIMITS = [
    'API Error: 429 {"type":"error","error":{"type":"rate_limit_error"}}',
    "API Error: rate limit exceeded",
    "Rate limit hit: 40000 input tokens per minute",  # names tokens, still a limit
    "You've hit your rate limit",
    "You've been rate-limited",
    "Server is temporarily limiting requests (not your usage limit)",
]
CLAUDE_NOT_LIMITS = [
    "Context limit reached \u00b7 /compact to continue",
    "input length and `max_tokens` exceed context limit: 190000 + 32000 > 200000",
    "Compaction failed \u00b7 conversation could not be reduced below the"
    " context limit",
    "context limit exceeded",
    "output token limit",
    "length limit",
    "You've hit your context limit",
    "You've hit your budget limit",
    "You've hit your file size limit",
    "You've hit your upload size limit for images",
    "Budget limit reached ($5.00)",
    "could not generate a rate table",
    "crashed; resets 11pm (UTC)",
]
COPILOT_LIMITS = [
    (
        "Quota exceeded. Upgrade to increase your limit: "
        "https://github.com/settings/copilot/features",
        None,
    ),
    ("No remaining quota for premium requests", None),
    ("You have reached your usage limit for this month.", None),
    ("Request failed", "quota"),  # errorType decides, the text says nothing
    # Text and errorType disagree: the usage limit wins.
    ("No remaining quota for premium requests", "rate_limit"),
    ("You've exceeded your monthly quota", "rate_limit"),
    ("You've exceeded your monthly quota.", "rate_limit"),  # not a file name
    ("You've used your quota. Upgrade your plan.", None),
    ("Rate limit exceeded", "quota"),
]
COPILOT_RATE_LIMITS = [
    (
        "Sorry, you've hit a rate limit that restricts the number of Copilot "
        "model requests you can make within a specific time period.",
        None,
    ),
    ("You've been rate limited on the current model.", None),
    ("Rate limit exceeded", None),
    ("You've hit your session rate limit.", None),
    ("You've reached your weekly rate limit.", None),
    (
        "Copilot received too many requests from your account in a short time,"
        " across all of your sessions.",
        None,
    ),
    ("Request failed", "rate_limit"),
]
COPILOT_NOT_LIMITS = [
    ("prompt token count of 140000 exceeds the limit of 128000", None),
    ("input length exceeds context limit", None),
    ("Initial inputs exceed the model token limit of 128000 tokens.", None),
    ("context limit exceeded", None),
    ("output token limit", None),
    ("length limit", None),
    ("prompt token count of 140000 exceeds the limit of 128000", "model"),
    ("Execution failed: EDQUOT: disk quota exceeded, write", "execution"),
    ("Model not available: gpt-x", None),
    ("cannot read /tmp/quota.json: no such file", None),
    ("failed to parse quota.json", None),
]


class TestEnv:
    PARENT = {
        "PATH": "/bin",
        "HOME": "/h",
        "LANG": "C",
        "LC_ALL": "C",
        "CLAUDECODE": "1",
        "CLAUDE_CODE_SESSION_ID": "x",
        "CLAUDE_CODE_MESSAGING_TOKEN": "secret",
        "CLAUDE_PID": "1",
        "CLAUDE_EFFORT": "medium",
        "GH_TOKEN": "t",
        "GITHUB_TOKEN": "t",
        "AWS_SECRET_ACCESS_KEY": "k",
        "ANTHROPIC_API_KEY": "k",
        "RANDOM_VAR": "x",
        "CLAUDE_CONFIG_DIR": "/p",
        "CODEX_HOME": "/c",
        "HIVE_WORK_STEP": "implement",
    }

    def test_allowlist_only(self):
        env = clean_env(self.PARENT, RUNNERS["claude"].env_allow, {"X": "1"})
        assert sorted(env) == sorted(
            [
                "PATH",
                "HOME",
                "LANG",
                "LC_ALL",
                "CLAUDE_CONFIG_DIR",
                "HIVE_WORK_STEP",
                "X",
            ]
        )

    def test_codex_gets_its_home_but_no_claude_leaks(self):
        env = clean_env(self.PARENT, RUNNERS["codex"].env_allow)
        assert "CODEX_HOME" in env
        assert not [k for k in env if k.startswith("CLAUDE")]

    def test_a_granted_name_passes_the_deny_list(self):
        parent = {**self.PARENT, "CLAUDE_CODE_OAUTH_TOKEN": "t"}
        env = clean_env(
            parent, RUNNERS["claude"].env_allow, grant=("CLAUDE_CODE_OAUTH_TOKEN",)
        )
        assert "CLAUDE_CODE_OAUTH_TOKEN" in env
        for name in (
            "CLAUDE_CODE_SESSION_ID",
            "CLAUDE_CODE_MESSAGING_TOKEN",
            "CLAUDECODE",
            "ANTHROPIC_API_KEY",
        ):
            assert name not in env

    def test_no_grant_passes_forge_or_cloud_keys(self):
        parent = {**self.PARENT, "HIVE_GITHUB_APP_KEY": "k"}
        grant = ("GH_TOKEN", "GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY")
        env = clean_env(
            parent, RUNNERS["claude"].env_allow, grant=(*grant, "HIVE_GITHUB_APP_KEY")
        )
        assert not set(env) & {*grant, "HIVE_GITHUB_APP_KEY"}

    def test_denied_names_never_pass(self):
        parent = {"HIVE_WORK_APP_KEY": "k", "HIVE_WORK_STEP": "s", "PATH": "/b"}
        env = clean_env(
            parent,
            extra={"HIVE_WORK_APP_KEY": "k2", "X": "1"},
            grant=("HIVE_WORK_APP_KEY",),
            deny=("HIVE_WORK_APP_KEY",),
        )
        assert sorted(env) == ["HIVE_WORK_STEP", "PATH", "X"]

    def test_auth_grants_by_mode(self):
        assert runner_mod.auth_grants("claude", "login") == ()
        assert runner_mod.auth_grants("claude", "oauth_token") == (
            "CLAUDE_CODE_OAUTH_TOKEN",
        )
        assert runner_mod.auth_grants("claude", "api_key") == ("ANTHROPIC_API_KEY",)
        assert runner_mod.auth_grants("codex", "login") == ()
        assert runner_mod.auth_grants("codex", "api_key") == ("CODEX_API_KEY",)
        assert runner_mod.auth_grants("copilot", "api_key") == ()
        assert runner_mod.auth_grants("claude", "bogus") == ()

    def test_no_auth_name_is_ever_denied_for_good(self):
        names = [
            n
            for modes in runner_mod.AUTH_ENV.values()
            for t in modes.values()
            for n in t
        ]
        assert names
        assert not [n for n in names if runner_mod._matches(n, runner_mod.NEVER)]

    def test_the_gitea_token_never_reaches_an_agent(self):
        assert runner_mod._matches("HIVE_GITEA_TOKEN", runner_mod.NEVER)
        env = clean_env({"HIVE_GITEA_TOKEN": "x", "PATH": "p"})
        assert "HIVE_GITEA_TOKEN" not in env
        assert "PATH" in env
        env = clean_env({"PATH": "p"}, extra={"HIVE_GITEA_TOKEN": "y"})
        assert "HIVE_GITEA_TOKEN" not in env
        granted = clean_env({"HIVE_GITEA_TOKEN": "x"}, grant=("HIVE_GITEA_TOKEN",))
        assert "HIVE_GITEA_TOKEN" not in granted


class TestClaude:
    def test_headless_argv(self):
        argv = RUNNERS["claude"].headless_argv(req(plugin_dirs=(Path("/wf"),)))
        assert argv == [
            "claude", "-p", "do it", "--output-format", "stream-json", "--verbose",
            "--session-id", "s-1", "--model", "m1", "--plugin-dir", "/wf",
            "--allowedTools", "Bash(hive work *)",
            "--disallowedTools", "Bash(git push *),Bash(git push)",
        ]  # fmt: skip

    def test_resume_and_interactive(self):
        r = RUNNERS["claude"]
        assert r.resume_argv(req(), "s-9", "yes", headless=False)[:3] == [
            "claude", "--resume", "s-9",
        ]  # fmt: skip
        # The variadic tool lists must not swallow the prompt.
        assert r.interactive_argv(req())[-2:] == ["--", "do it"]
        assert r.resume_argv(req(), "s-9", "yes", headless=False)[-2:] == [
            "--", "yes",
        ]  # fmt: skip

    def test_parse_pass(self):
        result = parse("claude", "claude_pass.jsonl")
        assert (result.session_id, result.failed, result.cost_usd) == (
            "7f3c-1",
            False,
            0.42,
        )
        assert result.final_text == "Done."

    def test_parse_usage_limit(self):
        result = parse("claude", "claude_limit.jsonl")
        assert result.failed and result.error_kind == "usage_limit"

    def test_parse_usage_limit_with_clock_reset(self):
        result = parse("claude", "claude_limit_clock.jsonl")
        assert result.failed and result.error_kind == "usage_limit"
        assert 0 < result.retry_at - time.time() <= 86400

    def test_failure_without_limit_has_no_reset(self):
        line = (
            '{"type":"result","subtype":"error_during_execution","is_error":true,'
            '"result":"crashed; resets 11pm (UTC)"}'
        )
        (event,) = RUNNERS["claude"].parse_line(line)
        assert event.failed and event.error_kind is None and event.retry_at is None

    @pytest.mark.parametrize("text", CLAUDE_LIMITS)
    def test_usage_limit_phrases(self, text):
        (event,) = RUNNERS["claude"].parse_line(claude_failure(text))
        assert event.failed and event.error_kind == "usage_limit"

    @pytest.mark.parametrize("text", CLAUDE_RATE_LIMITS)
    def test_rate_limit_phrases(self, text):
        (event,) = RUNNERS["claude"].parse_line(claude_failure(text))
        assert event.failed and event.error_kind == "rate_limit"
        assert event.retry_at is None

    def test_rate_limit_keeps_its_reset_time(self):
        text = "Rate limit reached \u00b7 resets 11pm (UTC)"
        (event,) = RUNNERS["claude"].parse_line(claude_failure(text))
        assert event.error_kind == "rate_limit"
        assert 0 < event.retry_at - time.time() <= 86400

    @pytest.mark.parametrize("text", CLAUDE_NOT_LIMITS)
    def test_other_limits_are_plain_errors(self, text):
        (event,) = RUNNERS["claude"].parse_line(claude_failure(text))
        assert event.failed and event.error_kind is None and event.retry_at is None

    def test_limit_text_on_success_is_not_a_limit(self):
        line = json.dumps(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": "Usage limit reached",
            }
        )
        (event,) = RUNNERS["claude"].parse_line(line)
        assert not event.failed and event.error_kind is None

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            (
                "You've hit your 5-hour limit \u00b7 resets 11pm (America/Chicago)"
                " \u00b7 out of usage credits",
                _z("2026-12-15T05:00:00+00:00"),
            ),
            ("resets 11:30pm (America/Chicago)", _z("2026-12-15T05:30:00+00:00")),
            ("resets 5am (Europe/London)", _z("2026-12-15T05:00:00+00:00")),
            ("resets 2am (Europe/London)", _z("2026-12-16T02:00:00+00:00")),  # passed
            ("resets 12am (UTC)", _z("2026-12-16T00:00:00+00:00")),
            ("resets 12pm (UTC)", _z("2026-12-15T12:00:00+00:00")),
            # No zone: this host's (Tokyo here): 12:03 JST -> 17:00 JST.
            (
                "Claude usage limit reached. Resets at 5pm.",
                _z("2026-12-15T08:00:00+00:00"),
            ),
            ("resets 5 PM (UTC)", _z("2026-12-15T17:00:00+00:00")),
            ("resets Dec 16, 5am (America/Chicago)", _z("2026-12-16T11:00:00+00:00")),
            ("resets Jan 2 at 5am (UTC)", _z("2027-01-02T05:00:00+00:00")),
            ("Claude AI usage limit reached|1765861200", 1765861200.0),
            ("resets 11pm (Mars/Olympus)", None),
            ("resets 11pm (../etc)", None),
            ("resets 13pm", None),
            ("resets 11:75pm (UTC)", None),
            ("resets Feb 30, 5am (UTC)", None),
            ("resets Mon 9am", None),
            ("resets 23:00", None),
            ("resets soon", None),
            ("You've hit your limit", None),
        ],
    )
    def test_clock_reset_forms(self, text, expected):
        assert clock_reset(text, now=NOW, local=ZoneInfo("Asia/Tokyo")) == expected

    def test_clock_reset_follows_dst(self):
        now = _z("2026-07-15T03:00:00+00:00")
        found = clock_reset("resets 11pm (America/Chicago)", now=now)
        assert found == _z("2026-07-15T04:00:00+00:00")  # CDT, UTC-5

    def test_init_reports_skills(self):
        line = (
            '{"type":"system","subtype":"init","session_id":"s",'
            '"slash_commands":["plan-ticket","wf:review"],'
            '"skills":[{"name":"deep"}],'
            '"mcp_servers":[{"name":"gh","status":"connected"}]}'
        )
        (event,) = RUNNERS["claude"].parse_line(line)
        assert event.kind == "session" and event.session_id == "s"
        assert set(event.skills) == {"plan-ticket", "wf:review", "deep"}

    def test_init_without_skill_lists_cannot_be_checked(self):
        line = '{"type":"system","subtype":"init","session_id":"s"}'
        (event,) = RUNNERS["claude"].parse_line(line)
        assert event.skills is None

    @pytest.mark.parametrize(
        ("source", "auth"),
        [
            ('"none"', "subscription"),
            ('"ANTHROPIC_API_KEY"', "api key (ANTHROPIC_API_KEY)"),
            (None, None),
        ],
    )
    def test_init_reports_who_pays(self, source, auth):
        extra = f',"apiKeySource":{source}' if source else ""
        line = '{"type":"system","subtype":"init","session_id":"s"' + extra + "}"
        (event,) = RUNNERS["claude"].parse_line(line)
        assert event.auth == auth

    def test_result_event_is_recorded(self):
        assert parse("claude", "claude_pass.jsonl").got_result


class TestCopilot:
    def test_headless_argv(self):
        argv = RUNNERS["copilot"].headless_argv(req())
        assert argv[:7] == [
            "copilot", "-p", "do it", "--output-format", "json", "--session-id", "s-1",
        ]  # fmt: skip
        assert "--no-ask-user" in argv
        assert "--allow-all-tools" in argv
        assert argv[argv.index("--allow-tool") + 1] == "shell(hive:*)"
        assert argv[argv.index("--deny-tool") + 1] == "shell(git push)"
        assert "--no-auto-update" not in argv

    def test_parse_final_answer_and_premium(self):
        result = parse("copilot", "copilot_pass.jsonl")
        assert result.final_text == "Review failed: 2 findings."
        assert (result.session_id, result.premium_requests) == ("c0p-1", 1.0)
        assert not result.failed  # a "failed" review is not a CLI failure

    def test_parse_session_error(self):
        result = parse("copilot", "copilot_error.jsonl")
        assert result.failed and result.error_kind == "cli"

    @pytest.mark.parametrize(("text", "error_type"), COPILOT_LIMITS)
    def test_usage_limit_phrases(self, text, error_type):
        (event,) = RUNNERS["copilot"].parse_line(copilot_error(text, error_type))
        assert event.failed and event.error_kind == "usage_limit"

    @pytest.mark.parametrize(("text", "error_type"), COPILOT_RATE_LIMITS)
    def test_rate_limit_phrases(self, text, error_type):
        (event,) = RUNNERS["copilot"].parse_line(copilot_error(text, error_type))
        assert event.failed and event.error_kind == "rate_limit"

    @pytest.mark.parametrize(("text", "error_type"), COPILOT_NOT_LIMITS)
    def test_other_limits_are_cli_errors(self, text, error_type):
        (event,) = RUNNERS["copilot"].parse_line(copilot_error(text, error_type))
        assert event.failed and event.error_kind == "cli"


class TestCopilotToken:
    """Assert on key names only: a failed assertion must never print a token."""

    def _env(self, tmp_path, token, logged_in=False):
        home = tmp_path / "copilot"
        home.mkdir(exist_ok=True)
        users = '[{"host": "https://github.com", "login": "u"}]' if logged_in else "[]"
        (home / "config.json").write_text(f'// comment\n{{"loggedInUsers": {users}}}\n')
        return {
            "PATH": "/bin",
            "COPILOT_HOME": str(home),
            "COPILOT_GITHUB_TOKEN": token,
        }

    def _names(self, env):
        allowed = clean_env(env, RUNNERS["copilot"].env_allow)
        return set(RUNNERS["copilot"].filter_env(allowed))

    def test_fine_grained_token_passes_without_keychain_login(self, tmp_path):
        env = self._env(tmp_path, "github_pat_fake")
        assert "COPILOT_GITHUB_TOKEN" in self._names(env)
        assert run_copilot.token_problem(env) is None

    def test_keychain_login_drops_the_token(self, tmp_path):
        env = self._env(tmp_path, "github_pat_fake", logged_in=True)
        assert "COPILOT_GITHUB_TOKEN" not in self._names(env)

    def test_classic_token_is_refused(self, tmp_path):
        env = self._env(tmp_path, "ghp_fake")
        assert "COPILOT_GITHUB_TOKEN" not in self._names(env)
        assert "fine-grained" in run_copilot.token_problem(env)

    def test_gh_tokens_never_pass(self, tmp_path):
        env = {
            **self._env(tmp_path, "github_pat_fake"),
            "GH_TOKEN": "x",
            "GITHUB_TOKEN": "x",
        }
        assert not {"GH_TOKEN", "GITHUB_TOKEN"} & self._names(env)


class TestCodex:
    def test_headless_argv(self):
        argv = RUNNERS["codex"].headless_argv(
            req(
                session_id=None, output_file=Path("/wt/.work/last.txt"), subagents=False
            )
        )
        assert argv[:5] == [
            "codex",
            "exec",
            "--json",
            "--ignore-user-config",
            "--strict-config",
        ]
        assert argv[-3:] == ["--sandbox", "workspace-write", "do it"]
        assert 'projects={"/wt"={trust_level="trusted"}}' in argv
        assert "agents.enabled=false" in argv
        assert argv[argv.index("-o") + 1] == "/wt/.work/last.txt"
        assert "--trust" not in argv

    def test_resume_headless_repeats_sandbox_and_policy(self):
        argv = RUNNERS["codex"].resume_argv(req(), "t-1", "answer", headless=True)
        assert argv[:3] == ["codex", "exec", "resume"]
        assert argv[-2:] == ["t-1", "answer"]
        assert 'sandbox_mode="workspace-write"' in argv
        assert 'approval_policy="never"' in argv
        assert "--sandbox" not in argv

    def test_parse_reads_item_status_and_tokens(self):
        result = parse("codex", "codex_pass.jsonl")
        assert result.session_id == "0199-thread"
        assert result.final_text == "All done."
        assert result.tokens == {
            "input_tokens": 1200, "cached_input_tokens": 300, "output_tokens": 80,
        }  # fmt: skip
        assert not result.failed  # item.type=error alone is not fatal

    def test_turn_failed_keeps_the_message(self):
        result = parse("codex", "codex_bad_model.jsonl")
        assert result.failed and result.error_kind == "cli"
        assert result.error_text == (
            "The 'opus' model is not supported when using Codex with a ChatGPT account."
        )
        outcome = work_steps.agent_outcome(None, result, RUNNERS["codex"])
        assert outcome.summary.startswith("Agent stopped (cli): The 'opus' model")

    def test_parse_usage_limit(self):
        result = parse("codex", "codex_limit.jsonl")
        assert result.failed and result.error_kind == "usage_limit"
        assert result.retry_at == reset_time({}, "resets at 2026-12-10T18:00:00Z")
        assert not result.got_result

    @pytest.mark.parametrize(
        ("event", "message", "expected"),
        [
            ({"error": {"resets_at": 5000}}, "", 5000.0),
            ({"error": {"resets_in_seconds": 60}}, "", 1060.0),
            ({}, "usage_limit_reached until 1970-01-01T00:20:00Z", 1200.0),
            ({}, "You've hit your usage limit. Try again in 1 hour 2 minutes.", 4720.0),
            ({}, "usage_limit_reached", None),
            ({}, "try again at 7:37 PM (UTC)", 70620.0),
        ],
    )
    def test_reset_time_shapes(self, event, message, expected):
        assert reset_time(event, message, now=1000.0) == expected

    def test_parse_usage_limit_with_clock_reset_codex(self):
        result = parse("codex", "codex_limit_clock.jsonl")
        assert result.failed and result.error_kind == "usage_limit"
        assert 0 < result.retry_at - time.time() <= 86400

    def test_reset_time_reads_ticket_26(self):
        # The real artifact: 4 minutes before the reset, on a UTC-6 host.
        found = reset_time(
            {},
            LIMIT_26,
            now=_z("2026-12-16T01:33:46+00:00"),
            local=ZoneInfo("America/Chicago"),
        )
        assert found == _z("2026-12-16T01:37:00+00:00")

    @pytest.mark.parametrize(
        ("message", "expected"),
        [
            (LIMIT_26, _z("2026-12-16T00:37:00+00:00")),
            ("try again at 11 PM", _z("2026-12-15T04:00:00+00:00")),
            ("try again at 10:00 pm", _z("2026-12-16T03:00:00+00:00")),
            ("try again at 12 AM", _z("2026-12-15T05:00:00+00:00")),
            ("try again at 12:30 PM", _z("2026-12-15T17:30:00+00:00")),
            ("try again at 7:37 p.m.", _z("2026-12-16T00:37:00+00:00")),
            ("Try Again At 7:37 PM", _z("2026-12-16T00:37:00+00:00")),
            ("try again at 19:37", _z("2026-12-16T00:37:00+00:00")),
            ("try again at 07:05", _z("2026-12-15T12:05:00+00:00")),
            ("try again at 00:00", _z("2026-12-15T05:00:00+00:00")),
            ("try again at Dec 17th, 2026 7:37 PM", _z("2026-12-18T00:37:00+00:00")),
            ("try again at December 16, 5 AM", _z("2026-12-16T10:00:00+00:00")),
            ("try again at Jan 2nd 5am", _z("2027-01-02T10:00:00+00:00")),
            ("try again at Dec 1st, 2026 7:37 PM", _z("2026-12-02T00:37:00+00:00")),
            ("try again at 7:37 PM (UTC)", _z("2026-12-15T19:37:00+00:00")),
            ("try again at 7:37 PM UTC", _z("2026-12-15T19:37:00+00:00")),
            ("try again at 7:37 PM (America/Chicago)", _z("2026-12-16T01:37:00+00:00")),
            ("try again at 7:37 PM PST", None),
            ("try again at 7:37 PM UTC-06:00", None),  # offsets: not read
            ("try again at 7:37 PM GMT+1", None),
            ("try again at 7:37 PM (Mars/Olympus)", None),
            ("try again at 13 PM", None),
            ("try again at 7:75 PM", None),
            ("try again at 0 AM", None),
            ("try again at 24:00", None),
            ("try again at 19:60", None),
            ("try again at 7:37", None),
            ("try again at 19", None),
            ("try again at Feb 30, 5 AM", None),
            ("try again at Mon 9am", None),
            ("try again later", None),
        ],
    )
    def test_reset_time_clock_forms(self, message, expected):
        local = ZoneInfo("America/New_York")
        assert reset_time({}, message, now=NOW, local=local) == expected

    def test_reset_time_iso_beats_clock(self):
        found = reset_time(
            {},
            "try again at 2026-12-17T19:37:00Z",
            now=NOW,
            local=ZoneInfo("America/New_York"),
        )
        assert found == _z("2026-12-17T19:37:00+00:00")

    def test_limit_clock_on_date_explicit_year_does_not_roll(self):
        base = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
        on_date = limit_clock.on_date
        assert on_date(base, (5, 0), "Dec", "1", "2026") == _z(
            "2026-12-01T05:00:00+00:00"
        )
        assert on_date(base, (5, 0), "Dec", "1") == _z("2027-12-01T05:00:00+00:00")

    def test_exit_2_is_fatal(self):
        assert 2 in RUNNERS["codex"].fatal_exit_codes

    def test_rules_forbid_push_and_allow_hive_work(self):
        assert 'prefix_rule(["git", "push"], decision="forbidden")' in RULES
        assert 'prefix_rule(["hive", "work"], decision="allow")' in RULES

    @pytest.mark.parametrize(
        ("text", "version"),
        [("codex-cli 0.175.0", (0, 175, 0)), ("garbage", None)],
    )
    def test_parse_version(self, text, version):
        assert parse_version(text) == version


class TestHeadlessProcess:
    def _script(self, tmp_path, body: str) -> list[str]:
        script = tmp_path / "fake_agent.py"
        script.write_text(body)
        return [sys.executable, str(script)]

    def test_streams_events_and_exit_code(self, tmp_path):
        lines = (STREAMS / "claude_pass.jsonl").read_text()
        argv = self._script(
            tmp_path,
            f"import sys\nsys.stdout.write({lines!r})\nsys.exit(3)\n",
        )
        seen = []
        result = headless.run(
            RUNNERS["claude"], argv, cwd=tmp_path, env={"PATH": "/usr/bin"},
            timeout=10, on_event=seen.append,
        )  # fmt: skip
        assert result.exit_code == 3
        assert result.session_id == "7f3c-1"
        assert [e.kind for e in seen][:2] == ["session", "message"]

    def test_timeout_kills(self, tmp_path):
        argv = self._script(tmp_path, "import time\ntime.sleep(30)\n")
        result = headless.run(
            RUNNERS["claude"], argv, cwd=tmp_path, env={}, timeout=0.5
        )
        assert (result.exit_code, result.error_kind) == (124, "timeout")

    def test_stop_step_kills_the_agent(self, tmp_path):
        init = '{"type":"system","subtype":"init","session_id":"s","slash_commands":[]}'
        argv = self._script(
            tmp_path,
            f"import sys, time\nprint({init!r}, flush=True)\ntime.sleep(30)\n",
        )

        def check(event):
            if event.kind == "session":
                raise StopStep("skill /x is not loaded")

        result = headless.run(
            RUNNERS["claude"], argv, cwd=tmp_path, env={}, timeout=20, on_event=check
        )
        assert (result.error_kind, result.failed) == ("startup", True)
        assert result.final_text == "skill /x is not loaded"

    def test_cancel_kills_the_agent_and_reports_stopped(self, tmp_path):
        init = '{"type":"system","subtype":"init","session_id":"s","slash_commands":[]}'
        argv = self._script(
            tmp_path,
            f"import sys, time\nprint({init!r}, flush=True)\ntime.sleep(30)\n",
        )
        cancel = Cancel()

        def on_event(event):
            if event.kind == "session":
                threading.Thread(target=cancel.set).start()

        result = headless.run(
            RUNNERS["claude"], argv, cwd=tmp_path, env={}, timeout=20,
            on_event=on_event, cancel=cancel,
        )  # fmt: skip
        assert (result.error_kind, result.failed) == ("stopped", True)
        assert result.session_id == "s"  # kept, so `hive work attach` finds it

    def test_cancel_kills_the_agents_tools_too(self, tmp_path):
        # A tool the agent started (here a sleep that holds stdout open) must
        # die with it: else it edits on, and the runner waits for its pipe.
        init = '{"type":"system","subtype":"init","session_id":"s","slash_commands":[]}'
        pidfile = tmp_path / "tool.pid"
        argv = self._script(
            tmp_path,
            "import subprocess, sys, time\n"
            "tool = subprocess.Popen(['sleep', '30'])\n"
            f"open({str(pidfile)!r}, 'w').write(str(tool.pid))\n"
            f"print({init!r}, flush=True)\n"
            "time.sleep(30)\n",
        )
        cancel = Cancel()

        def on_event(event):
            if event.kind == "session":
                threading.Thread(target=cancel.set).start()

        started = time.monotonic()
        result = headless.run(
            RUNNERS["claude"], argv, cwd=tmp_path, env={}, timeout=20,
            on_event=on_event, cancel=cancel,
        )  # fmt: skip
        assert result.error_kind == "stopped"
        assert time.monotonic() - started < 10
        tool = int(pidfile.read_text())
        deadline = time.monotonic() + 5
        while _alive(tool) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _alive(tool)

    def test_the_agent_is_known_to_the_process_while_it_runs(self, tmp_path):
        # A SIGTERM of the runner kills every detached group it knows.
        from hive_cli.core import proc as core_proc

        init = '{"type":"system","subtype":"init","session_id":"s","slash_commands":[]}'
        argv = self._script(
            tmp_path, f"import sys, time\nprint({init!r}, flush=True)\ntime.sleep(30)\n"
        )
        seen = []

        def on_event(event):
            if event.kind == "session":
                seen.append(bool(core_proc.EVERY_DETACHED))
                core_proc.kill_detached()  # what the SIGTERM handler does

        started = time.monotonic()
        headless.run(
            RUNNERS["claude"], argv, cwd=tmp_path, env={}, timeout=20,
            on_event=on_event,
        )  # fmt: skip
        assert seen == [True]
        assert time.monotonic() - started < 10
        assert not core_proc.EVERY_DETACHED

    def test_cancelled_before_start_never_launches(self, tmp_path):
        cancel = Cancel()
        cancel.set()
        marker = tmp_path / "ran"
        argv = self._script(tmp_path, f"open({str(marker)!r}, 'w')\n")
        result = headless.run(
            RUNNERS["claude"], argv, cwd=tmp_path, env={}, timeout=5, cancel=cancel
        )
        assert result.error_kind == "stopped" and not marker.exists()

    def test_missing_binary(self, tmp_path):
        result = headless.run(
            RUNNERS["codex"], [str(tmp_path / "nope")], cwd=tmp_path, env={}, timeout=5
        )
        assert result.exit_code == 127 and result.failed


class TestEffort:
    """Each runner sends the step's effort with its own CLI flag, on fresh
    and resumed runs. Flags checked against `claude --help` (2.1.341),
    `copilot --help` (1.0.124) and `codex exec --help` (0.175.0)."""

    # agent -> (flag, the text before the level in the flag's value)
    FLAGS = {
        "claude": ("--effort", ""),
        "copilot": ("--reasoning-effort", ""),
        "codex": ("-c", "model_reasoning_effort="),
    }

    def effort(self, name: str, argv: list[str]) -> str | None:
        """The level `argv` sends, or None when it sends none."""
        flag, prefix = self.FLAGS[name]
        values = [v for f, v in zip(argv, argv[1:]) if f == flag]
        found = [v for v in values if v.startswith(prefix)]
        return found[0].removeprefix(prefix).strip('"') if found else None

    @pytest.mark.parametrize("name", ["claude", "copilot", "codex"])
    def test_fresh_resume_and_interactive(self, name):
        r = RUNNERS[name]
        high = req(effort="high")
        assert self.effort(name, r.headless_argv(high)) == "high"
        resumed = r.resume_argv(high, "s-9", "go on", headless=True)
        assert self.effort(name, resumed) == "high"
        assert self.effort(name, r.interactive_argv(high)) == "high"

    @pytest.mark.parametrize("name", ["claude", "copilot", "codex"])
    def test_no_effort_no_flag(self, name):
        r = RUNNERS[name]
        assert self.effort(name, r.headless_argv(req())) is None
        resumed = r.resume_argv(req(), "s-9", "go on", headless=True)
        assert self.effort(name, resumed) is None

    def test_codex_value_is_a_toml_string(self):
        argv = RUNNERS["codex"].headless_argv(req(effort="low"))
        assert argv[argv.index('model_reasoning_effort="low"') - 1] == "-c"

    @pytest.mark.parametrize(
        ("name", "sent"), [("claude", "max"), ("copilot", "max"), ("codex", "xhigh")]
    )
    def test_max(self, name, sent):
        argv = RUNNERS[name].headless_argv(req(effort="max"))
        assert self.effort(name, argv) == sent

    def test_validate_knows_what_each_runner_sends(self):
        # work/ cannot import agents/, so validate keeps its own table of the
        # levels an agent lacks. It must match what the runners send.
        for name, runner in RUNNERS.items():
            for level in models.EFFORT_LEVELS:
                sent = self.effort(name, runner.headless_argv(req(effort=level)))
                assert sent == models.effort_sent(name, level), (name, level)


def test_a_step_env_cannot_bring_back_a_forge_or_cloud_key():
    from hive_cli.agents.runner import clean_env

    extra = {"GH_TOKEN": "x", "GITHUB_TOKEN": "x", "AWS_SECRET_ACCESS_KEY": "x"}
    env = clean_env({"PATH": "/bin"}, (), {**extra, "MY_VAR": "y"})
    assert set(env) == {"PATH", "MY_VAR"}


# ---------------------------------------------------------------------------
# Claude's session lookup (a chat's session carried to a later visit)
# ---------------------------------------------------------------------------

SID = "0f8fad5b-d9cb-469f-a165-70867728950e"


def test_project_slug_turns_every_non_alphanumeric_into_a_dash():
    from hive_cli.agents import run_claude

    path = Path("/Users/x/.worktrees/Projects--hive/feat--a_b")
    assert (
        run_claude.project_slug(path) == "-Users-x--worktrees-Projects--hive-feat--a-b"
    )


def _transcript(config: Path, cwd: Path, sid: str = SID) -> Path:
    from hive_cli.agents import run_claude

    folder = config / "projects" / run_claude.project_slug(cwd)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{sid}.jsonl").write_text("{}\n")
    return folder


def test_has_session_finds_the_transcript_under_the_config_dir(tmp_path):
    from hive_cli.agents import run_claude

    config, cwd, other = tmp_path / "claude", tmp_path / "wt", tmp_path / "other"
    cwd.mkdir()
    other.mkdir()
    _transcript(config, cwd)
    env = {"CLAUDE_CONFIG_DIR": str(config)}
    assert run_claude.has_session(cwd, SID, env)
    assert not run_claude.has_session(other, SID, env)
    assert not run_claude.has_session(cwd, "1" + SID[1:], env)


def test_has_session_checks_the_resolved_cwd(tmp_path):
    from hive_cli.agents import run_claude

    config, real = tmp_path / "claude", tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    _transcript(config, real.resolve())
    assert run_claude.has_session(link, SID, {"CLAUDE_CONFIG_DIR": str(config)})


def test_has_session_on_a_path_longer_than_a_file_name_finds_nothing(tmp_path):
    """Claude shortens such folder names; hive carries nothing, no error."""
    from hive_cli.agents import run_claude

    env = {"CLAUDE_CONFIG_DIR": str(tmp_path)}
    assert not run_claude.has_session(Path("/" + "a" * 300), SID, env)
