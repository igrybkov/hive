"""Dismissal records (`hive work dismiss`): the record, the overlay in the
stores' `all()`, and the s3 bucket copy. No network."""

from __future__ import annotations

import json

import pytest
from fake_s3 import FakeS3

from hive_cli.config.work import S3StoreConfig
from hive_cli.core.errors import HiveError
from hive_cli.services import work_dismiss, work_local, work_s3
from hive_cli.work import artifacts as art
from hive_cli.work.artifacts import Artifact, ArtifactMeta, Finding


def _f(fid="F1", severity="major", **kw) -> Finding:
    return Finding(id=fid, path="a.py", severity=severity, body="bad", **kw)


def _artifact(
    step="verify/review", r=1, a=1, findings=(), outcome="fail", ticket="local:1"
):
    return Artifact(
        meta=ArtifactMeta(
            ticket=ticket,
            workflow="t",
            step=step,
            kind="agent",
            round=r,
            attempt=a,
            outcome=outcome,
            findings=list(findings),
        ),
        body="",
    )


class TestWithDismissed:
    def test_marks_only_the_matching_key_and_id(self):
        one = _artifact(findings=[_f("F1"), _f("F2")])
        two = _artifact(r=2, findings=[_f("F1")])
        out = art.with_dismissed([one, two], {("verify/review", 1, 1, "F1")})
        assert [f.status for f in out[0].meta.findings] == ["dismissed", "open"]
        assert [f.status for f in out[1].meta.findings] == ["open"]
        assert out[1] is two

    def test_never_mutates_the_input(self):
        one = _artifact(findings=[_f("F1")])
        art.with_dismissed([one], {("verify/review", 1, 1, "F1")})
        assert one.meta.findings[0].status == "open"

    def test_no_marks_returns_the_list_itself(self):
        found = [_artifact(findings=[_f()])]
        assert art.with_dismissed(found, set()) is found

    def test_a_dismissed_finding_no_longer_blocks(self):
        (out,) = art.with_dismissed(
            [_artifact(findings=[_f()])], {("verify/review", 1, 1, "F1")}
        )
        assert not out.meta.findings[0].blocking


class TestRecords:
    def test_put_local_writes_a_named_record(self, tmp_path):
        text = work_dismiss.record("F1", "not ours", "2026-12-15T10:00:00Z")
        work_dismiss.put_local(tmp_path, ("verify/review", 2, 1), "F1", text)
        (path,) = tmp_path.rglob("*.dismissed.json")
        rel = path.relative_to(tmp_path).as_posix()
        assert rel == f"verify/review/2-1.{work_dismiss.id_hash('F1')}.dismissed.json"
        assert json.loads(path.read_text()) == {
            "id": "F1",
            "at": "2026-12-15T10:00:00Z",
            "reason": "not ours",
        }
        assert work_dismiss.marks(tmp_path) == {("verify/review", 2, 1, "F1")}

    def test_written_once(self, tmp_path):
        text = work_dismiss.record("F1", "", "t")
        work_dismiss.put_local(tmp_path, ("s", 1, 1), "F1", text)
        with pytest.raises(FileExistsError):
            work_dismiss.put_local(tmp_path, ("s", 1, 1), "F1", text)

    def test_bad_files_are_skipped(self, tmp_path):
        good = work_dismiss.record("F1", "", "t")
        work_dismiss.put_local(tmp_path, ("s", 1, 1), "F1", good)
        damaged = tmp_path / "s" / f"1-1.{work_dismiss.id_hash('F2')}.dismissed.json"
        damaged.write_text("{not json")
        mismatch = tmp_path / "s" / f"1-1.{work_dismiss.id_hash('F3')}.dismissed.json"
        mismatch.write_text(work_dismiss.record("F9", "", "t"))
        (tmp_path / "s" / "notes.dismissed.json").write_text(good)
        assert work_dismiss.marks(tmp_path) == {("s", 1, 1, "F1")}

    def test_an_id_never_names_a_path(self, tmp_path):
        run = tmp_path / "run"
        text = work_dismiss.record("../../x", "", "t")
        work_dismiss.put_local(run, ("s", 1, 1), "../../x", text)
        (path,) = tmp_path.rglob("*.dismissed.json")
        assert path.parent == run / "s"
        assert work_dismiss.marks(run) == {("s", 1, 1, "../../x")}

    def test_missing_folder_has_no_marks(self, tmp_path):
        assert work_dismiss.marks(tmp_path / "nope") == set()


class TestLocalStore:
    def test_all_overlays_dismissals(self, tmp_path):
        store = work_local.LocalStore(tmp_path)
        store.put(_artifact(findings=[_f("F1"), _f("F2")]))
        text = work_dismiss.record("F2", "", "t")
        work_dismiss.put_local(tmp_path, ("verify/review", 1, 1), "F2", text)
        (found,) = store.all()
        assert [f.status for f in found.meta.findings] == ["open", "dismissed"]
        # the artifact itself stays as written
        assert "dismissed" not in store.path_of("verify/review", 1, 1).read_text()


def _cfg() -> S3StoreConfig:
    return S3StoreConfig(bucket="b", prefix="hive/")


class TestS3Store:
    def _store(self, s3, mirror):
        return work_s3.S3Store(s3, _cfg(), "1", mirror)

    def test_dismiss_writes_once_to_bucket_and_mirror(self, tmp_path):
        s3 = FakeS3()
        store = self._store(s3, tmp_path / "run")
        store.put(_artifact(findings=[_f("F1")]))
        text = work_dismiss.record("F1", "", "t")
        store.dismiss(("verify/review", 1, 1), "F1", text)
        rel = work_dismiss.rel_path(("verify/review", 1, 1), "F1")
        assert s3.puts[-1] == {
            "Key": f"hive/1/{rel}",
            "IfNoneMatch": "*",
            "IfMatch": None,
        }
        assert (tmp_path / "run" / rel).read_text() == text
        with pytest.raises(FileExistsError):
            store.dismiss(("verify/review", 1, 1), "F1", text)
        (found,) = store.all()
        assert found.meta.findings[0].status == "dismissed"

    def test_another_host_sees_and_mirrors_it(self, tmp_path):
        s3 = FakeS3()
        first = self._store(s3, tmp_path / "a")
        first.put(_artifact(findings=[_f("F1")]))
        first.dismiss(("verify/review", 1, 1), "F1", work_dismiss.record("F1", "", "t"))
        other = self._store(s3, tmp_path / "b")
        (found,) = other.all()
        assert found.meta.findings[0].status == "dismissed"
        # the mirror holds it, so a gate step (no AWS keys) sees it too
        (mirrored,) = work_local.LocalStore(tmp_path / "b").all()
        assert mirrored.meta.findings[0].status == "dismissed"
        gets = [k for op, k in s3.calls if op == "get" and k.endswith(".json")]
        other.all()
        again = [k for op, k in s3.calls if op == "get" and k.endswith(".json")]
        assert len(gets) == 1 and again == gets  # each record read once

    def test_check_mirror_refuses_a_stray_local_record(self, tmp_path):
        s3 = FakeS3()
        store = self._store(s3, tmp_path / "run")
        store.put(_artifact(findings=[_f("F1")]))
        text = work_dismiss.record("F1", "", "t")
        work_dismiss.put_local(tmp_path / "run", ("verify/review", 1, 1), "F1", text)
        with pytest.raises(HiveError, match="not in"):
            store.check_mirror()

    def test_a_record_is_not_an_artifact_slot(self, tmp_path):
        store = self._store(FakeS3(), tmp_path)
        key = f"hive/1/{work_dismiss.rel_path(('verify/review', 1, 1), 'F1')}"
        assert store._slot(key) is None


# ---------------------------------------------------------------------------
# work_ops.dismiss
# ---------------------------------------------------------------------------


@pytest.fixture
def local_run(temp_git_repo, monkeypatch):
    """A local ticket's run folder with two steps' artifacts."""
    from hive_cli.config import reset_settings

    monkeypatch.chdir(temp_git_repo)
    reset_settings()
    run_dir = work_local.work_root(temp_git_repo) / "runs" / "1"
    store = work_local.LocalStore(run_dir)
    store.put(_artifact("verify/review", 1, 1, [_f("F1"), _f("F2")]))
    store.put(_artifact("verify/review", 2, 1, [_f("F1"), _f("F3")]))
    store.put(_artifact("verify/security", 2, 1, [_f("F1")]))
    return temp_git_repo, run_dir


def _statuses(run_dir):
    from hive_cli.services import work_ops

    return {
        (s, f.id): f.status
        for s, f in work_ops.current_findings(work_local.LocalStore(run_dir).all())
    }


class TestDismissService:
    def test_dismisses_by_id_and_step(self, local_run):
        from hive_cli.services import work_ops

        repo, run_dir = local_run
        done = work_ops.dismiss(
            "local:1", "F1", repo, step="verify/review", reason="by design"
        )
        assert (done.step, done.round, done.attempt) == ("verify/review", 2, 1)
        assert _statuses(run_dir) == {
            ("verify/review", "F1"): "dismissed",
            ("verify/review", "F3"): "open",
            ("verify/security", "F1"): "open",
        }
        (path,) = run_dir.rglob("*.dismissed.json")
        assert json.loads(path.read_text())["reason"] == "by design"

    def test_a_unique_id_needs_no_step(self, local_run):
        from hive_cli.services import work_ops

        repo, run_dir = local_run
        assert work_ops.dismiss("local:1", "F3", repo).step == "verify/review"

    def test_several_steps_need_step(self, local_run):
        from hive_cli.services import work_ops

        with pytest.raises(HiveError) as exc:
            work_ops.dismiss("local:1", "F1", local_run[0])
        assert str(exc.value) == (
            "2 steps have a finding F1 (verify/review, verify/security)"
        )
        assert exc.value.hint == "pick one with --step"

    def test_an_older_rounds_finding_is_not_offered(self, local_run):
        from hive_cli.services import work_ops

        with pytest.raises(HiveError) as exc:
            work_ops.dismiss("local:1", "F2", local_run[0])
        assert str(exc.value) == (
            "no current finding F2 (current: F1 [verify/review], "
            "F3 [verify/review], F1 [verify/security])"
        )

    def test_twice_is_refused(self, local_run):
        from hive_cli.services import work_ops

        repo, _ = local_run
        work_ops.dismiss("local:1", "F3", repo)
        with pytest.raises(HiveError, match=r"^F3 of verify/review is dismissed"):
            work_ops.dismiss("local:1", "F3", repo)

    @pytest.mark.parametrize(
        "name",
        [
            "HIVE_WORK_OUTBOX",  # an agent step
            "HIVE_WORK_STEP",  # a shell step (no outbox)
            "HIVE_TAKE_ID",  # an interactive step's pane
        ],
    )
    def test_inside_a_step_is_refused(self, local_run, monkeypatch, name):
        from hive_cli.services import work_ops

        monkeypatch.setenv(name, "x")
        with pytest.raises(HiveError, match="a person's call, not a step's"):
            work_ops.dismiss("local:1", "F3", local_run[0])
        assert not list(local_run[1].rglob("*.dismissed.json"))

    def test_a_bare_number_is_refused(self, local_run):
        """`findings 1` reads local:1 while `hive work 1` runs GitHub's #1:
        dismiss never guesses, and writes nothing."""
        from hive_cli.services import work_ops

        repo, run_dir = local_run
        with pytest.raises(HiveError) as exc:
            work_ops.dismiss("1", "F3", repo)
        assert str(exc.value) == "which ticket is 1? name it local:1 or '#1'"
        assert "GitHub issue #1" in exc.value.hint
        assert not list(run_dir.rglob("*.dismissed.json"))
        assert work_ops._dismiss_ref("gh:o/r#7") == "gh:o/r#7"
        with pytest.raises(HiveError, match="not a ticket reference"):
            work_ops.dismiss("abc", "F3", repo)

    def test_an_invalid_reference_hint_offers_no_bare_number(self):
        from hive_cli.services import work_ops

        with pytest.raises(HiveError) as exc:
            work_ops._dismiss_ref("abc")
        assert exc.value.hint == (
            "use local:<id>, '#N', gh:owner/repo#N or gitea:owner/repo#N"
        )

    @pytest.mark.parametrize("ref", ["local:7", "#7"])
    def test_the_cli_writes_only_to_the_named_ticket(self, local_run, monkeypatch, ref):
        """local:7 and GitHub's #7 both have F3: a bare 7 touches neither,
        and each full reference only its own run folder."""
        from conftest import CycloptsTestRunner

        from hive_cli.app import app
        from hive_cli.services import work_sources

        monkeypatch.setattr(work_sources, "origin_repo", lambda root: "acme/widgets")
        repo, run_dir = local_run
        dirs = {
            "local:7": run_dir.parent / "7",
            "#7": run_dir.parent / work_sources.run_name("acme/widgets", 7),
        }
        for name, folder in dirs.items():
            ticket = name.replace("#", "gh:acme/widgets#")
            work_local.LocalStore(folder).put(
                _artifact("verify/review", 2, 1, [_f("F3")], ticket=ticket)
            )

        def records(folder):
            return list(folder.rglob("*.dismissed.json"))

        cli = CycloptsTestRunner()
        refused = cli.invoke(app, ["work", "dismiss", "7", "F3"])
        assert refused.exit_code != 0 and "local:7 or '#7'" in refused.output
        assert records(run_dir.parent) == []
        done = cli.invoke(app, ["work", "dismiss", ref, "F3"])
        assert done.exit_code == 0, done.output
        assert [len(records(f)) for f in dirs.values()] == (
            [1, 0] if ref == "local:7" else [0, 1]
        )
        assert len(records(run_dir.parent)) == 1
        listed = cli.invoke(app, ["work", "findings", ref, "--status", "dismissed"])
        assert "F3" in listed.output

    def test_the_message_names_the_ref_the_runner_reads(self, monkeypatch):
        from conftest import CycloptsTestRunner

        from hive_cli.app import app
        from hive_cli.services import work_ops

        done = work_ops.Dismissed("#7", "verify/review", 2, 1, _f("F1"))
        monkeypatch.setattr(work_ops, "dismiss", lambda *a, **kw: done)
        out = CycloptsTestRunner().invoke(app, ["work", "dismiss", "#7", "F1"])
        assert out.exit_code == 0, out.output
        assert "Continue with `hive work '#7'`." in out.output

    def test_the_forge_store_is_refused(self, local_run):
        from hive_cli.config import reset_settings
        from hive_cli.services import work_ops

        repo, _ = local_run
        (repo / ".hive.yml").write_text("work:\n  artifacts:\n    backend: forge\n")
        reset_settings()
        with pytest.raises(HiveError, match="needs the local or s3") as exc:
            work_ops.dismiss("local:1", "F3", repo)
        assert "no dismissals yet" in exc.value.hint

    def test_a_states_run_uses_the_full_step_path(self, temp_git_repo, monkeypatch):
        from hive_cli.services import work_ops

        monkeypatch.chdir(temp_git_repo)
        run_dir = work_local.work_root(temp_git_repo) / "runs" / "1"
        store = work_local.LocalStore(run_dir)
        store.put(_artifact("development@2/verify/review", 1, 1, [_f("F1")]))
        done = work_ops.dismiss(
            "local:1", "F1", temp_git_repo, step="development@2/verify/review"
        )
        assert done.step == "development@2/verify/review"
        assert _statuses(run_dir) == {
            ("development@2/verify/review", "F1"): "dismissed"
        }
