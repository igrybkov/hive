"""The forge comment codec: hidden markers, <details> bodies, split parts."""

from __future__ import annotations

import json

import pytest

from hive_cli.work import comments
from hive_cli.work.artifacts import Artifact, ArtifactMeta, Finding


def _artifact(body="## Summary\n\nok\n", **kw) -> Artifact:
    meta = ArtifactMeta(
        ticket="gh:acme/widgets#7",
        workflow="default",
        step="verify/review",
        kind="agent",
        round=2,
        attempt=1,
        outcome="fail",
        **kw,
    )
    return Artifact(meta=meta, body=body)


def _decode(bodies: list[str]):
    return comments.decode_artifacts(list(enumerate(bodies, start=1)))


def test_marker_round_trip_escapes_comment_end():
    data = {"body": "a --> b <!-- c & d"}
    text = comments.marker("claim", data) + "\nhuman text"
    assert text.count("-->") == 1  # only the marker's own end
    assert comments.read_marker(text) == ("claim", data)


def test_read_marker_ignores_other_comments():
    assert comments.read_marker("just a comment") is None
    assert comments.read_marker("text <!-- hive:claim {} -->") is None
    assert comments.read_marker("<!-- hive:claim not-json -->") is None


def test_small_artifact_is_one_comment_with_details():
    art = _artifact()
    (body,) = comments.encode_artifact(art, log="log line\n")
    assert body.startswith("<!-- hive:artifact {")
    assert "<details><summary>verify/review · round 2, attempt 1: fail" in body
    assert body.rstrip().endswith("</details>")
    ((got, log),) = _decode([body])
    assert got == art and log == "log line\n"


def test_finding_with_comment_end_survives():
    finding = Finding(
        id="F1", path="a.py", severity="major", body="use --> not => here"
    )
    art = _artifact(findings=[finding])
    ((got, _),) = _decode(comments.encode_artifact(art, None))
    assert got.meta.findings[0].body == "use --> not => here"


def test_big_body_splits_into_numbered_parts_under_the_limit():
    body = "## Summary\n\n" + ("x" * 99 + "\n") * 1500  # 150k chars
    log = "L" * 70_000
    art = _artifact(body=body)
    parts = comments.encode_artifact(art, log)
    assert len(parts) >= 4
    assert all(len(p) <= comments.LIMIT for p in parts)
    assert "(part 2/" in parts[1]
    ((got, got_log),) = _decode(list(reversed(parts)))  # any order
    assert got.body == body and got_log == log


def test_missing_part_drops_the_artifact():
    parts = comments.encode_artifact(_artifact(body="y" * 100_000), None)
    assert _decode(parts[:-1]) == []


def test_duplicate_key_keeps_the_oldest_comment():
    first = comments.encode_artifact(_artifact(body="first"), None)
    second = comments.encode_artifact(_artifact(body="second"), None)
    found = comments.decode_artifacts([(5, second[0]), (3, first[0])])
    assert [a.body for a, _ in found] == ["first"]


def test_damaged_artifact_marker_is_skipped():
    bad = comments.marker("artifact", {"v": 1, "key": ["x", 1, 1], "part": 1})
    assert _decode([bad + "\n<details>", "plain"]) == []


def test_artifact_key_of_a_comment():
    (body,) = comments.encode_artifact(_artifact(), None)
    assert comments.artifact_key(body) == ("verify/review", 2, 1)
    assert comments.artifact_key("hello") is None


def test_status_body_lists_latest_per_step():
    metas = [
        _artifact().meta,
        _artifact().meta.model_copy(update={"attempt": 2, "outcome": "pass"}),
    ]
    text = comments.status_body("run1", metas)
    assert comments.read_marker(text) == ("status", {"run": "run1"})
    assert "| verify/review | 2 | 2 | pass |" in text
    assert "| verify/review | 2 | 1 |" not in text


@pytest.mark.parametrize("value", [{"a": "<>&"}, {"k": ["-->"]}])
def test_escaped_json_is_valid_json(value):
    raw = comments.marker("x", value).removeprefix("<!-- hive:x ").removesuffix(" -->")
    assert json.loads(raw) == value


def test_parts_of_two_writes_never_mix():
    """A write stopped halfway, then a full rewrite of the same key."""
    first = comments.encode_artifact(_artifact(body="a" * 100_000), None, "w1")
    second = comments.encode_artifact(_artifact(body="b" * 100_000), None, "w2")
    bodies = [(1, first[0]), *[(10 + i, b) for i, b in enumerate(second)]]
    ((got, _),) = comments.decode_artifacts(bodies)
    assert got.body == "b" * 100_000


def test_forge_rewrites_of_line_ends_still_decode():
    art = _artifact(body="## Summary\r\n\r\nok\r\n")
    (body,) = comments.encode_artifact(art, "log\n")
    for changed in (body.rstrip("\n"), body.replace("\n", "\r\n")):
        ((got, log),) = _decode([changed])
        assert got.body == "## Summary\n\nok\n" and log == "log\n"


def test_findings_bigger_than_one_comment_split_too():
    findings = [
        Finding(id=f"F{i}", path="a.py", severity="minor", body="w" * 5_000)
        for i in range(30)
    ]  # 150k chars of frontmatter
    art = _artifact(findings=findings)
    parts = comments.encode_artifact(art, "log")
    assert len(parts) >= 3 and all(len(p) <= comments.LIMIT for p in parts)
    ((got, log),) = _decode(parts)
    assert got == art and log == "log"


def test_frontmatter_is_hidden_in_a_small_comment():
    (body,) = comments.encode_artifact(_artifact(), None)
    assert "<!-- hive:meta {" in body and "## Summary" in body
