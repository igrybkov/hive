"""Per-agent config-dir profile resolution: root directory + env overlay."""

from __future__ import annotations

import json
from pathlib import Path

from ..config import get_agent_config, get_settings
from ..core import paths
from ..hooks import templates
from . import launch


def get_profiles_root() -> Path:
    """Return the root directory for per-agent config profiles.

    Profiles live at ``<root>/<agent>/<profile>/`` and are passed to the agent
    via its ``config_dir_env``.  The default is ``$XDG_CONFIG_HOME/hive/profiles``
    which can be overridden by a ``profiles.root`` key in hive.yml (not yet in
    schema — reserved for future extension).

    Returns:
        Path to the profiles root directory.
    """
    return paths.xdg_config_home() / "hive" / "profiles"


def _profile_dir(agent_name: str, profile_name: str) -> Path:
    return get_profiles_root() / agent_name / profile_name


def check_profile_dir(agent_name: str, profile_name: str | None) -> None:
    """Check that nothing blocks the folder `resolve_profile_env` would create.

    Does nothing in the cases where `resolve_profile_env` returns an empty
    dict. Creates nothing.

    Raises:
        HiveError: a file or a broken symlink sits at the profile folder or
            above it.
    """
    if not profile_name:
        return
    cfg = get_agent_config(agent_name)
    if cfg.profile is None or not cfg.profile.config_dir_env:
        return
    paths.need_folder(_profile_dir(agent_name, profile_name))


def resolve_profile_env(agent_name: str, profile_name: str | None) -> dict[str, str]:
    """Build env-var overrides for the given agent + profile combination.

    Returns an empty dict when:
    - ``profile_name`` is None or empty (``<default>`` passthrough semantics).
    - The agent has no ``profile`` config or no ``config_dir_env`` declared.

    When a named profile IS active, returns a dict containing at minimum
    ``{config_dir_env: <profiles_root>/<agent>/<profile>}`` and any
    ``extra_env`` entries declared in the agent's profile config.

    Args:
        agent_name: Name of the agent (e.g. ``"claude"``).
        profile_name: Name of the selected profile, or None for default.

    Returns:
        Dict of env var name → value to overlay onto the child environment.

    Raises:
        HiveError: a file or a broken symlink sits at the profile folder or
            above it.
    """
    if not profile_name:
        return {}

    cfg = get_agent_config(agent_name)
    if cfg.profile is None or not cfg.profile.config_dir_env:
        return {}

    profile_dir = _profile_dir(agent_name, profile_name)
    # Ensure the profile dir exists and seed files are written (idempotent).
    # This handles `hive run --profile work` for a never-created profile:
    # without mkdir+seed, the dir is empty and the agent misses hardening files
    # (e.g. codex config.toml forcing file-based auth), silently defeating
    # the credential-isolation the profile was meant to provide.
    paths.need_folder(profile_dir)
    profile_dir.mkdir(parents=True, exist_ok=True)
    if cfg.profile.seed_files:
        for filename, contents in cfg.profile.seed_files.items():
            target = profile_dir / filename
            if not target.exists():
                target.write_text(contents)

    if get_settings().hooks.enabled and cfg.hooks.mode == "profile":
        ensure_gemini_hooks(profile_dir, launch.hive_hook_path())

    env: dict[str, str] = {cfg.profile.config_dir_env: str(profile_dir)}
    env.update(cfg.profile.extra_env)
    return env


def ensure_gemini_hooks(profile_dir: Path, hive_hook: str) -> bool:
    """Merge `templates.gemini_settings(hive_hook)` into the profile's
    `.gemini/settings.json`.

    Existing top-level keys and existing hook entries for other commands are
    kept; hive's own entry is added once per event (idempotent -- a second
    call with the same `hive_hook` leaves the file byte-identical). Never
    touches the user's real `~/.gemini/settings.json`: `profile_dir` is
    always a hive-managed profile directory.

    Returns:
        True if the file was created or changed.
    """
    settings_path = profile_dir / ".gemini" / "settings.json"
    existing: dict = {}
    if settings_path.exists():
        try:
            existing = json.loads(settings_path.read_text())
        except ValueError:
            existing = {}

    hooks_obj = existing.setdefault("hooks", {})
    changed = not settings_path.exists()
    for event, entries in templates.gemini_settings(hive_hook)["hooks"].items():
        event_hooks = hooks_obj.setdefault(event, [])
        hive_entry = entries[0]
        if hive_entry not in event_hooks:
            event_hooks.append(hive_entry)
            changed = True

    if changed:
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(json.dumps(existing, indent=2) + "\n")
    return changed


def _seed_profile_dir(profile_dir: Path, seed_files: dict[str, str]) -> None:
    """Write seed files into a freshly created profile directory.

    Each file is only written if it does not already exist, so re-entering a
    profile creation flow never clobbers user edits.

    Args:
        profile_dir: Path to the profile directory (must already exist).
        seed_files: Mapping of filename → file contents.
    """
    for filename, contents in seed_files.items():
        target = profile_dir / filename
        if not target.exists():
            target.write_text(contents)


def create_profile(agent_name: str, profile_name: str) -> Path:
    """Create a new profile directory and write seed files.

    Args:
        agent_name: Name of the agent (e.g. ``"claude"``).
        profile_name: Name of the new profile.

    Returns:
        Path to the created profile directory.

    Raises:
        HiveError: a file or a broken symlink sits at the profile folder or
            above it.
    """
    profile_dir = _profile_dir(agent_name, profile_name)
    paths.need_folder(profile_dir)
    profile_dir.mkdir(parents=True, exist_ok=True)

    cfg = get_agent_config(agent_name)
    if cfg.profile and cfg.profile.seed_files:
        _seed_profile_dir(profile_dir, cfg.profile.seed_files)

    return profile_dir


def list_profiles(agent_name: str) -> list[str]:
    """Return existing profile names for an agent (alphabetically sorted).

    Args:
        agent_name: Name of the agent.

    Returns:
        Sorted list of profile names (directory names under the profiles root).
    """
    root = get_profiles_root() / agent_name
    if not root.exists():
        return []
    return sorted(d.name for d in root.iterdir() if d.is_dir())
