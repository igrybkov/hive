"""GitHub check runs for `hive work` (github_app mode only: only an app may
create them). One completed run per step result, named `hive/<step path>`.
With work.forge_reports.in_progress, a step's run starts as in_progress
when the step starts (start_check), and post_check(run_id=) completes that
run in place; a run whose result is on another commit completes as
`moved` (neutral, no annotations).

Open findings with lines become annotations, 50 per request: the create
carries the first 50, and each PATCH appends 50 more. Every open finding
is also listed in the run's summary. GitHub refusing annotations (422,
say a path it does not know) costs them, never the run: a refused create
is sent again without any, and a refused PATCH batch is skipped.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from ..work import review
from ..work.artifacts import Finding
from .work_github import Gh, GhError

PER_REQUEST = 50  # GitHub's limit of annotations per request
SUMMARY_MAX = 65535  # GitHub's limit of output.summary
_LEVEL = {
    "critical": "failure",
    "major": "failure",
    "minor": "warning",
    "nit": "notice",
}
_CONCLUSION = {
    "success": "success",
    "failure": "failure",
    "error": "failure",
    "stopped": "cancelled",
    "pending": "action_required",  # waits for a person: never in_progress
    "moved": "neutral",  # a started run whose result is on another commit
}


def annotation(f: Finding) -> dict[str, Any] | None:
    """The finding as an annotation; None without a line span."""
    span = review.span(f)
    if span is None:
        return None
    title = f"{f.severity} · {f.category}" if f.category else f.severity
    return {
        "path": f.path,
        "start_line": span[0],
        "end_line": span[1],
        "annotation_level": _LEVEL.get(f.severity, "notice"),
        "title": title,
        "message": f.body,
    }


def summary(findings: Sequence[Finding]) -> str:
    if not findings:
        return "No open findings."
    lines = []
    for f in findings:
        span = review.span(f)
        where = f.path if span is None else f"{f.path}:{span[0]}"
        lines.append(f"- `{where}` **{f.severity}** {f.body}")
    text = "\n".join(lines)
    if len(text) > SUMMARY_MAX:
        text = text[: SUMMARY_MAX - 1] + "…"
    return text


def check_body(
    sha: str, name: str, state: str, title: str, url: str,
    findings: Sequence[Finding],
) -> tuple[dict[str, Any], list[list[dict[str, Any]]]]:  # fmt: skip
    """(the create body with the first batch, the remaining batches)."""
    notes = [a for f in findings if (a := annotation(f)) is not None]
    if state == "moved":
        notes = []  # they belong to the run on the result's own commit
    batches = [notes[i : i + PER_REQUEST] for i in range(0, len(notes), PER_REQUEST)]
    conclusion = _CONCLUSION.get(state, "neutral")
    if conclusion == "action_required" and not url:
        conclusion = "neutral"  # GitHub wants a details_url for it
    output: dict[str, Any] = {"title": title, "summary": summary(findings)}
    if batches:
        output["annotations"] = batches[0]
    body: dict[str, Any] = {
        "name": name,
        "head_sha": sha,
        "status": "completed",
        "conclusion": conclusion,
        "output": output,
    }
    if url:
        body["details_url"] = url
    return body, batches[1:]


def _send(gh: Gh, method: str, path: str, body: dict[str, Any]) -> tuple[int, bool]:
    """(the run's id, whether its annotations were kept)."""
    try:
        return int(gh.api(method, path, body)["id"]), True
    except GhError as exc:
        if exc.status != 422 or "annotations" not in body["output"]:
            raise
    bare = {**body, "output": {k: v for k, v in body["output"].items()
                               if k != "annotations"}}  # fmt: skip
    return int(gh.api(method, path, bare)["id"]), False


def start_check(gh: Gh, repo: str, sha: str, name: str, url: str) -> int:
    """An in_progress run for a step that starts now; its id, for
    post_check(run_id=) to complete it."""
    body: dict[str, Any] = {
        "name": name,
        "head_sha": sha,
        "status": "in_progress",
        "output": {"title": "Running", "summary": "hive is running this step."},
    }
    if url:
        body["details_url"] = url
    return int(gh.api("POST", f"repos/{repo}/check-runs", body)["id"])


def post_check(
    gh: Gh, repo: str, sha: str, name: str, state: str, title: str, url: str,
    findings: Sequence[Finding], run_id: int | None = None,
) -> None:  # fmt: skip
    """A completed run: created, or `run_id` (started) completed in place."""
    body, rest = check_body(sha, name, state, title, url, findings)
    if run_id is None:
        run_id, kept = _send(gh, "POST", f"repos/{repo}/check-runs", body)
    else:
        patch = {k: v for k, v in body.items() if k != "head_sha"}
        run_id, kept = _send(gh, "PATCH", f"repos/{repo}/check-runs/{run_id}", patch)
    if not kept:
        return  # GitHub refused them: the summary lists every finding
    output = {k: body["output"][k] for k in ("title", "summary")}
    for batch in rest:
        try:
            gh.api("PATCH", f"repos/{repo}/check-runs/{run_id}",
                   {"output": {**output, "annotations": batch}})  # fmt: skip
        except GhError as exc:
            if exc.status != 422:
                raise
