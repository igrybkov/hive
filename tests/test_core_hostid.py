"""This machine's stable name in claims and artifacts (core/hostid.py)."""

from __future__ import annotations

import pytest
from fakes import HOST

from hive_cli.core import hostid, proc

REAL_STABLE = hostid._stable  # the cached functions themselves, not hostnames
REAL_LOCAL = hostid._local


@pytest.fixture
def real_mac(monkeypatch):
    """The real cached lookups on a Mac (any CI host), caches cleared."""
    monkeypatch.setattr(hostid.sys, "platform", "darwin")
    monkeypatch.setattr(hostid, "_local", REAL_LOCAL)
    monkeypatch.setattr(hostid, "_stable", REAL_STABLE)
    REAL_LOCAL.cache_clear()
    REAL_STABLE.cache_clear()
    yield
    REAL_LOCAL.cache_clear()
    REAL_STABLE.cache_clear()


def test_no_scutil_off_macos(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("spawned")

    monkeypatch.setattr(proc, "run", boom)
    assert hostid.local_host_name("linux") is None


def test_macos_reads_the_local_host_name(monkeypatch):
    calls = []

    def fake(argv, **kw):
        calls.append(list(argv))
        return proc.Result(("scutil",), 0, "Mac\n", "")

    monkeypatch.setattr(proc, "run", fake)
    assert hostid.local_host_name("darwin") == "Mac"
    assert calls == [["scutil", "--get", "LocalHostName"]]


@pytest.mark.parametrize(("code", "out"), [(1, ""), (0, ""), (0, "  \n")])
def test_a_failed_or_empty_scutil_gives_none(monkeypatch, code, out):
    monkeypatch.setattr(
        proc, "run", lambda *a, **k: proc.Result(("scutil",), code, out, "")
    )
    assert hostid.local_host_name("darwin") is None


def test_this_host_prefers_the_stable_name(monkeypatch):
    assert hostid.this_host() == HOST
    monkeypatch.setattr(hostid, "_stable", lambda: "mac")
    assert hostid.this_host() == "mac"


@pytest.mark.parametrize("name", ["mac", "MAC", "mac.local", "dhcp-7"])
def test_every_name_of_this_mac_is_here(renamed_mac, name):
    assert hostid.is_here(name)


@pytest.mark.parametrize("name", ["pod-a", None, ""])
def test_other_names_are_not_here(renamed_mac, name):
    assert not hostid.is_here(name)


def test_a_given_host_matches_only_itself(renamed_mac):
    assert not hostid.is_here("mac", host="box")
    assert hostid.is_here("box", host="box")


def test_the_stable_name_is_read_once_per_process(monkeypatch, real_mac):
    calls = []
    monkeypatch.setattr(hostid, "local_host_name", lambda: calls.append(1) or "mac")
    assert hostid.this_host() == hostid.this_host() == "mac"
    assert hostid.is_here("mac.local")
    assert calls == [1]


def test_a_failed_scutil_keeps_the_first_network_name(monkeypatch, real_mac):
    """A DHCP change later in the process must not rename this Mac."""
    monkeypatch.setattr(hostid, "local_host_name", lambda: None)
    monkeypatch.setattr(hostid.socket, "gethostname", lambda: "mac.local")
    assert hostid.this_host() == "mac.local"
    monkeypatch.setattr(hostid.socket, "gethostname", lambda: "dhcp-7")
    assert hostid.this_host() == "mac.local"
    assert hostid.is_here("mac.local") and hostid.is_here("dhcp-7")


def test_a_network_fallback_gets_no_local_alias(monkeypatch, real_mac):
    """Only a real LocalHostName earns the `.local` alias: another worker's
    `dhcp-7.local` claim is not this Mac's."""
    monkeypatch.setattr(hostid, "local_host_name", lambda: None)
    monkeypatch.setattr(hostid.socket, "gethostname", lambda: "dhcp-7")
    assert hostid.this_host() == "dhcp-7"
    assert not hostid.is_here("dhcp-7.local")


def test_off_macos_there_is_no_stable_name(monkeypatch):
    monkeypatch.setattr(hostid.sys, "platform", "linux")
    REAL_STABLE.cache_clear()
    try:
        assert REAL_STABLE() is None
    finally:
        REAL_STABLE.cache_clear()
