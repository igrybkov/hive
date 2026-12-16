"""A shared store's sessions by host (services/work_sources.HostSessions)."""

from __future__ import annotations

from types import SimpleNamespace

from hive_cli.services import work_sources
from hive_cli.work.artifacts import Artifact, ArtifactMeta


def _art(step, host, sid):
    meta = ArtifactMeta(
        ticket="local:1", workflow="w", step=step, kind="agent", round=1,
        attempt=1, outcome="pass", session_id=sid, host=host,
    )  # fmt: skip
    return Artifact(meta=meta, body="")


def test_sessions_of_this_mac_before_a_rename_are_kept(renamed_mac):
    """Ticket local:27: artifacts name the Mac by its old gethostname()."""
    inner = SimpleNamespace(
        all=lambda: [_art("a", "mac.local", "s1"), _art("b", "pod-1", "s2")]
    )
    store = work_sources.HostSessions(inner)
    assert {a.meta.step: a.meta.session_id for a in store.all()} == {
        "a": "s1",
        "b": None,
    }
    assert store.elsewhere() == {"b": "pod-1"}
