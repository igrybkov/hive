"""This machine's name in claim owners (`host:pid:run`, `host:chat:take`)
and ArtifactMeta.host. macOS derives gethostname() from the network when no
HostName is set (DHCP: "Name.local", then another name), so there hive uses
the LocalHostName (`scutil`), read once per process; elsewhere
gethostname(). `is_here` also accepts the names older hive wrote: the
current gethostname() and `<LocalHostName>.local`. So workers that share
a claim store need disjoint names: a Linux box named `dev.local` would read
as a Mac whose LocalHostName is `dev`."""

from __future__ import annotations

import functools
import socket
import sys

from . import proc


def local_host_name(platform: str | None = None) -> str | None:
    """macOS's LocalHostName; None on other systems or when scutil fails."""
    if (platform or sys.platform) != "darwin":
        return None
    result = proc.run(["scutil", "--get", "LocalHostName"], timeout=5)
    name = result.stdout.strip()
    return name if result.ok and name else None


@functools.cache
def _local() -> str | None:
    """The LocalHostName, read once per process."""
    return local_host_name()


@functools.cache
def _stable() -> str | None:
    if sys.platform != "darwin":
        return None
    # scutil failed: keep the first network name for the whole process
    return _local() or socket.gethostname()


def this_host() -> str:
    """The name hive writes for this machine."""
    return _stable() or socket.gethostname()


def _names() -> set[str]:
    names = {this_host(), socket.gethostname()}
    if local := _local():  # never from a network fallback: no invented alias
        names.add(f"{local}.local")
    return {n.casefold() for n in names}


def is_here(name: str | None, host: str | None = None) -> bool:
    """Does `name` (a claim's or artifact's host) name this machine? `host`:
    a name the caller was given (tests: a pod); then only it matches."""
    if not name:
        return False
    if host is not None:
        return name == host
    return name.casefold() in _names()
