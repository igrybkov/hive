"""`work:` config section: replace-whole merge paths and strict models."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from pydantic import ValidationError

from hive_cli.config import deep_merge, get_settings, reset_settings
from hive_cli.config.work import ArtifactsConfig, ForgeIdentityConfig, WorkConfig
from hive_cli.core.errors import HiveError


class TestReplaceWholePaths:
    def test_repo_artifacts_replace_global_whole(self):
        global_cfg = {"work": {"artifacts": {"backend": "s3", "s3": {"bucket": "x"}}}}
        repo_cfg = {"work": {"artifacts": {"backend": "forge"}}}
        merged = deep_merge(global_cfg, repo_cfg)
        assert merged["work"]["artifacts"] == {"backend": "forge"}

    def test_forge_identity_replaced_whole(self):
        base = {"work": {"forge_identity": {"mode": "github_app", "app_id": 1}}}
        merged = deep_merge(base, {"work": {"forge_identity": {"mode": "token"}}})
        assert merged["work"]["forge_identity"] == {"mode": "token"}

    def test_siblings_of_replace_paths_still_merge(self):
        base = {"work": {"workflow_by_label": {"bug": "fix"}, "artifacts": {"a": 1}}}
        merged = deep_merge(base, {"work": {"workflow_by_label": {"docs": "doc"}}})
        assert merged["work"]["workflow_by_label"] == {"bug": "fix", "docs": "doc"}
        assert merged["work"]["artifacts"] == {"a": 1}

    def test_same_key_elsewhere_still_merges(self):
        merged = deep_merge({"artifacts": {"a": 1}}, {"artifacts": {"b": 2}})
        assert merged == {"artifacts": {"a": 1, "b": 2}}

    def test_through_the_settings_loader(self, tmp_path, monkeypatch):
        global_file = tmp_path / "global.yml"
        global_file.write_text(
            "work:\n  artifacts:\n    backend: s3\n    s3: {bucket: x}\n"
        )
        repo_file = tmp_path / ".hive.yml"
        repo_file.write_text("work:\n  artifacts:\n    backend: forge\n")
        with patch(
            "hive_cli.config.loader.find_config_files",
            return_value=[global_file, repo_file],
        ):
            reset_settings()
            try:
                artifacts = get_settings().work.artifacts
            finally:
                reset_settings()
        assert artifacts.backend == "forge"
        assert artifacts.s3 is None


class TestLenientLoad:
    def _settings(self, tmp_path, text):
        repo_file = tmp_path / ".hive.yml"
        repo_file.write_text(text)
        with patch(
            "hive_cli.config.loader.find_config_files", return_value=[repo_file]
        ):
            reset_settings()
            try:
                return get_settings()
            finally:
                reset_settings()

    def test_typo_does_not_break_settings(self, tmp_path):
        settings = self._settings(
            tmp_path, "agents:\n  order: [codex]\nwork:\n  artifact: {}\n"
        )
        assert settings.agents.order == ["codex"]
        assert settings.work.artifacts.backend == "local"
        with pytest.raises(HiveError, match=r"work\.artifact: Extra inputs"):
            settings.work.checked()

    def test_cross_field_error_is_reported(self, tmp_path):
        settings = self._settings(tmp_path, "work:\n  artifacts: {backend: s3}\n")
        with pytest.raises(HiveError, match="needs an 's3:' block"):
            settings.work.checked()

    def test_valid_section_checks_clean(self, tmp_path):
        settings = self._settings(
            tmp_path, "work:\n  workflow_by_label: {bug: bugfix}\n"
        )
        assert settings.work.checked().workflow_by_label == {"bug": "bugfix"}


class TestWorkModels:
    def test_defaults(self):
        cfg = WorkConfig()
        assert cfg.artifacts.backend == "local"
        assert cfg.forge_identity.mode == "token"
        assert cfg.workflow_by_label == {}

    def test_unknown_key_rejected(self):
        with pytest.raises(ValidationError, match="bucket"):
            ArtifactsConfig.model_validate({"backend": "forge", "bucket": "x"})

    def test_s3_needs_block(self):
        with pytest.raises(ValidationError, match="needs an 's3:' block"):
            ArtifactsConfig(backend="s3")

    def test_s3_block_with_other_backend_rejected(self):
        with pytest.raises(ValidationError, match="backend is 'forge'"):
            ArtifactsConfig.model_validate({"backend": "forge", "s3": {"bucket": "x"}})

    def test_unknown_backend_rejected(self):
        with pytest.raises(ValidationError):
            ArtifactsConfig.model_validate({"backend": "gcs"})

    def test_github_app_needs_key(self):
        with pytest.raises(ValidationError, match="app_id and private_key_env"):
            ForgeIdentityConfig(mode="github_app", app_id=1)
        ok = ForgeIdentityConfig(
            mode="github_app", app_id=1, private_key_env="HIVE_GITHUB_APP_KEY"
        )
        assert ok.app_id == 1

    def test_unknown_work_key_rejected(self):
        with pytest.raises(ValidationError):
            WorkConfig.model_validate({"artifact": {"backend": "local"}})


def test_agent_auth_defaults_and_rejects_unknown_modes():
    auth = WorkConfig().agent_auth
    assert (auth.claude, auth.codex) == ("login", "login")
    bad = WorkConfig.lenient({"agent_auth": {"claude": "bogus"}})
    with pytest.raises(HiveError, match=r"work\.agent_auth\.claude"):
        bad.checked()


def test_shell_env_deny_defaults_to_nothing():
    assert WorkConfig().shell_env_deny == []
    cfg = WorkConfig.lenient({"shell_env_deny": ["GH_TOKEN", "GITHUB_*"]})
    assert cfg.checked().shell_env_deny == ["GH_TOKEN", "GITHUB_*"]


def test_forge_reports_default_off_and_reject_unknown_keys():
    cfg = WorkConfig()
    assert (cfg.forge_reports.reviews, cfg.forge_reports.checks) == (False, False)
    on = WorkConfig.model_validate({"forge_reports": {"reviews": True}})
    assert on.forge_reports.reviews and not on.forge_reports.checks
    with pytest.raises(ValidationError):
        WorkConfig.model_validate({"forge_reports": {"check_runs": True}})


def test_minimize_outdated_defaults_off():
    assert WorkConfig().forge_reports.minimize_outdated is False


def test_forge_reports_merge_key_by_key():
    base = {"work": {"forge_reports": {"reviews": True}}}
    merged = deep_merge(base, {"work": {"forge_reports": {"checks": True}}})
    assert merged["work"]["forge_reports"] == {"reviews": True, "checks": True}


def test_github_app_identity_opens_a_github_ticket_with_check_runs(
    temp_git_repo, monkeypatch
):
    from gh_fake import install
    from github_app_fake import KEY_ENV, FakeAppApi, rsa_key

    from hive_cli.services import work_github_app, work_sources

    gh = install(monkeypatch)
    api = FakeAppApi()
    gh.app, gh.me = api, "hive-app[bot]"
    monkeypatch.setattr(work_github_app, "default_transport", api)
    monkeypatch.setenv(KEY_ENV, rsa_key()[0])
    tmp_path = temp_git_repo
    (tmp_path / ".hive.local.yml").write_text(
        "work:\n  forge_identity:\n    mode: github_app\n    app_id: 123456\n"
        f"    private_key_env: {KEY_ENV}\n"
    )
    monkeypatch.chdir(tmp_path)
    reset_settings()
    try:
        sources = work_sources.open_ticket("gh:acme/widgets#7", tmp_path)
        assert sources.ticket.title == "Add greeting"
        assert sources.forge.capabilities.check_runs
        assert sources.forge.gh.identity.repo == "acme/widgets"
        assert sources.claims.comments.gh.identity is not None
        assert api.count("POST", "app/installations/") == 1
        assert all(env and "GH_TOKEN" in env for env in gh.envs)
    finally:
        reset_settings()


class TestGiteaConfig:
    def test_default_is_none(self):
        assert WorkConfig().gitea is None

    def test_url_trailing_slash_is_stripped(self):
        cfg = WorkConfig.model_validate({"gitea": {"url": "https://git.example.com/"}})
        assert cfg.gitea is not None
        assert cfg.gitea.url == "https://git.example.com"

    def test_subpath_and_port_are_kept(self):
        cfg = WorkConfig.model_validate({"gitea": {"url": "http://h:3000/git/"}})
        assert cfg.gitea is not None
        assert cfg.gitea.url == "http://h:3000/git"

    @pytest.mark.parametrize(
        "block",
        [
            {"url": "ftp://x"},
            {"url": "https://"},
            {"url": "git.example.com"},
            {},
            {"url": "https://g.test", "token": "nope"},
        ],
    )
    def test_bad_blocks_are_refused(self, block):
        with pytest.raises(ValidationError):
            WorkConfig.model_validate({"gitea": block})
