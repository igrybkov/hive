"""Small constrained types shared by the workflow models."""

from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import AfterValidator, Field

AgentName = Literal["claude", "copilot", "codex"]
Mode = Literal["headless", "interactive"]
OnExhausted = Literal["needs-human", "fail"]
Severity = Literal["critical", "major", "minor", "nit"]

_DURATION = re.compile(r"^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$")


def parse_duration(value: str | int) -> int:
    """Seconds from `90`, `"90s"`, `"30m"`, `"1h30m"`. Raises ValueError."""
    if isinstance(value, bool):
        raise ValueError("expected a duration like 30m, 1h or 90s")
    if isinstance(value, int):
        if value <= 0:
            raise ValueError("a duration must be positive")
        return value
    match = _DURATION.match(value.strip()) if isinstance(value, str) else None
    if not match or not any(match.groups()):
        raise ValueError(f"cannot parse duration {value!r}; use 30m, 1h or 90s")
    hours, minutes, seconds = (int(g) if g else 0 for g in match.groups())
    total = hours * 3600 + minutes * 60 + seconds
    if total <= 0:
        raise ValueError("a duration must be positive")
    return total


def _check_duration(value: str | int) -> str | int:
    parse_duration(value)
    return value


Duration = Annotated[
    str | int,
    AfterValidator(_check_duration),
    Field(description="Seconds, or a duration like 30m, 1h, 90s"),
]
StepName = Annotated[
    str,
    Field(
        min_length=1,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$",
        description="Unique within its parent block",
    ),
]
ExitCode = Annotated[int, Field(ge=0, le=255)]
