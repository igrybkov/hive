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


def _put(run_dir, key, fid, seq):
    path = run_dir / work_dismiss.rel_path(key, fid, seq)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(work_dismiss.record(fid, "", "t"))
    return path


class TestSequence:
    KEY = ("verify/review", 2, 1)

    def test_names(self):
        h = work_dismiss.id_hash("F1")
        assert [work_dismiss.rel_path(self.KEY, "F1", n) for n in (1, 2, 3)] == [
            f"verify/review/2-1.{h}.dismissed.json",
            f"verify/review/2-1.{h}.2.undismissed.json",
            f"verify/review/2-1.{h}.3.dismissed.json",
        ]

    def test_read_record(self):
        text = work_dismiss.record("F1", "", "t")
        for n in (1, 2, 3, 12):
            rel = work_dismiss.rel_path(self.KEY, "F1", n)
            assert work_dismiss.read_record(rel, text) == ((*self.KEY, "F1"), n)

    @pytest.mark.parametrize(
        "tail", ["1.dismissed", "2.dismissed", "3.undismissed", "undismissed", "0"]
    )
    def test_a_name_that_breaks_the_sequence_is_no_record(self, tail):
        rel = f"s/1-1.{work_dismiss.id_hash('F1')}.{tail}.json"
        assert work_dismiss.read_record(rel, work_dismiss.record("F1", "", "")) is None

    def test_the_id_must_match_the_name(self):
        rel = work_dismiss.rel_path(self.KEY, "F1", 2)
        assert work_dismiss.read_record(rel, work_dismiss.record("F2", "", "")) is None

    def test_the_newest_record_of_a_finding_wins(self, tmp_path):
        _put(tmp_path, self.KEY, "F2", 1)
        seen = []
        for n in (1, 2, 3):
            _put(tmp_path, self.KEY, "F1", n)
            seen.append((*self.KEY, "F1") in work_dismiss.marks(tmp_path))
        assert seen == [True, False, True]
        assert (*self.KEY, "F2") in work_dismiss.marks(tmp_path)

    def test_next_seq(self):
        mark = (*self.KEY, "F1")
        assert work_dismiss.next_seq([], mark) == 1
        records = [(mark, 1), (mark, 2), ((*self.KEY, "F2"), 5)]
        assert work_dismiss.next_seq(records, mark) == 3

    def test_delete_local_removes_only_that_finding(self, tmp_path):
        for n in (1, 2, 3):
            _put(tmp_path, self.KEY, "F1", n)
        kept = [_put(tmp_path, self.KEY, "F2", 1), _put(tmp_path, ("s", 1, 1), "F1", 1)]
        work_dismiss.delete_local(tmp_path, self.KEY, "F1")
        assert sorted(tmp_path.rglob("*.json")) == sorted(kept)
        with pytest.raises(FileNotFoundError):
            work_dismiss.delete_local(tmp_path, self.KEY, "F1")

    def test_sync_local_makes_the_folder_match(self, tmp_path):
        reason = work_dismiss.record("F1", "not ours", "t")
        work_dismiss.put_local(tmp_path, self.KEY, "F1", reason)
        _put(tmp_path, self.KEY, "F2", 1)
        _put(tmp_path, self.KEY, "F4", 2)
        broken = _put(tmp_path, self.KEY, "F3", 1)
        broken.write_text("{not json")
        want = {(*self.KEY, "F1"), (*self.KEY, "F3")}
        work_dismiss.sync_local(tmp_path, want)
        assert work_dismiss.marks(tmp_path) == want
        assert len(list(tmp_path.rglob("*.json"))) == 2
        kept = tmp_path / work_dismiss.rel_path(self.KEY, "F1")
        assert kept.read_text() == reason  # a record with a reason stays
        work_dismiss.sync_local(tmp_path, set())
        assert list(tmp_path.rglob("*.json")) == []

    def test_sync_local_leaves_what_is_no_record(self, tmp_path):
        """A step may be named `review.dismissed.json`: that is a folder."""
        folder = tmp_path / "verify" / "review.dismissed.json"
        folder.mkdir(parents=True)
        (folder / "1-1.md").write_text("x")
        notes = tmp_path / "notes.dismissed.json"
        notes.write_text("{}")
        inside = {("verify/review.dismissed.json", 1, 1, "F1")}
        work_dismiss.sync_local(tmp_path, inside)
        assert work_dismiss.marks(tmp_path) == inside
        work_dismiss.sync_local(tmp_path, set())
        assert (folder / "1-1.md").is_file() and notes.is_file()

    def test_sync_local_makes_no_folder_for_nothing(self, tmp_path):
        work_dismiss.sync_local(tmp_path / "nope", set())
        assert not (tmp_path / "nope").exists()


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

    def test_check_mirror_refuses_a_stray_undismissal(self, tmp_path):
        store = self._store(FakeS3(), tmp_path / "run")
        store.put(_artifact(findings=[_f("F1")]))
        _put(tmp_path / "run", ("verify/review", 1, 1), "F1", 2)
        with pytest.raises(HiveError, match="not in"):
            store.check_mirror()

    def test_dismiss_undismiss_dismiss_writes_numbered_records(self, tmp_path):
        s3, key = FakeS3(), ("verify/review", 1, 1)
        store = self._store(s3, tmp_path / "run")
        store.put(_artifact(findings=[_f("F1")]))
        text = work_dismiss.record("F1", "", "t")

        def status(root):
            stores = (store, self._store(s3, root), work_local.LocalStore(root))
            got = {s.all()[0].meta.findings[0].status for s in stores}
            assert len(got) == 1, got  # this host, another host, its mirror
            return got.pop()

        seen = []
        for n, write in enumerate((store.dismiss, store.undismiss, store.dismiss)):
            write(key, "F1", text)
            seen.append(status(tmp_path / f"host{n}"))
        assert seen == ["dismissed", "open", "dismissed"]
        for n in (1, 2, 3):
            rel = work_dismiss.rel_path(key, "F1", n)
            assert f"hive/1/{rel}" in s3.keys()
            assert (tmp_path / "run" / rel).is_file()
        assert all(p["IfNoneMatch"] == "*" for p in s3.puts)

    def test_undismiss_needs_a_dismissal(self, tmp_path):
        store, key = self._store(FakeS3(), tmp_path), ("verify/review", 1, 1)
        text = work_dismiss.record("F1", "", "t")
        with pytest.raises(FileNotFoundError):
            store.undismiss(key, "F1", text)
        store.dismiss(key, "F1", text)
        store.undismiss(key, "F1", text)
        with pytest.raises(FileExistsError):
            store.undismiss(key, "F1", text)

    def test_two_hosts_undismiss_at_once(self, tmp_path):
        """Both write record 2: the bucket lets one of them win."""
        s3, key = FakeS3(), ("verify/review", 1, 1)
        one, two = self._store(s3, tmp_path / "a"), self._store(s3, tmp_path / "b")
        one.put(_artifact(findings=[_f("F1")]))
        text = work_dismiss.record("F1", "", "t")
        one.dismiss(key, "F1", text)
        two.all()
        one.undismiss(key, "F1", text)
        with pytest.raises(FileExistsError):
            two.undismiss(key, "F1", text)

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

    def test_the_forge_store_needs_a_github_ticket(self, local_run):
        from hive_cli.config import reset_settings
        from hive_cli.services import work_ops

        repo, _ = local_run
        (repo / ".hive.yml").write_text("work:\n  artifacts:\n    backend: forge\n")
        reset_settings()
        for ref in ("local:1", "gitea:o/r#1"):
            for change in (work_ops.dismiss, work_ops.undismiss):
                with pytest.raises(HiveError, match="needs a GitHub ticket") as exc:
                    change(ref, "F3", repo)
                assert "backend local or s3" in exc.value.hint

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


class TestUndismissService:
    def test_the_finding_is_open_again(self, local_run):
        from hive_cli.services import work_ops

        repo, run_dir = local_run
        work_ops.dismiss("local:1", "F1", repo, step="verify/review")
        with pytest.raises(HiveError, match="pick|2 steps have a finding F1"):
            work_ops.undismiss("local:1", "F1", repo)
        done = work_ops.undismiss("local:1", "F1", repo, step="verify/review")
        assert (done.step, done.round, done.attempt) == ("verify/review", 2, 1)
        assert set(_statuses(run_dir).values()) == {"open"}
        assert not list(run_dir.rglob("*dismissed.json"))
        work_ops.dismiss("local:1", "F1", repo, step="verify/review")  # and again
        assert _statuses(run_dir)[("verify/review", "F1")] == "dismissed"

    def test_an_open_finding_is_refused(self, local_run):
        from hive_cli.services import work_ops

        with pytest.raises(HiveError) as exc:
            work_ops.undismiss("local:1", "F3", local_run[0])
        assert str(exc.value) == "F3 of verify/review is not dismissed (it is open)"

    def test_a_status_the_step_itself_reported_is_not_a_dismissal(self, local_run):
        from hive_cli.services import work_ops

        repo, run_dir = local_run
        own = _artifact("lint", 1, 1, [_f("F9", status="dismissed")])
        work_local.LocalStore(run_dir).put(own)
        with pytest.raises(HiveError) as exc:
            work_ops.undismiss("local:1", "F9", repo)
        assert str(exc.value) == ("F9 of lint was not dismissed with hive work dismiss")

    def test_a_step_never_undismisses(self, local_run, monkeypatch):
        from hive_cli.services import work_ops

        repo, run_dir = local_run
        work_ops.dismiss("local:1", "F3", repo)
        monkeypatch.setenv("HIVE_WORK_STEP", "x")
        with pytest.raises(HiveError, match="undismiss is a person's call"):
            work_ops.undismiss("local:1", "F3", repo)
        assert list(run_dir.rglob("*.dismissed.json"))

    def test_the_cli(self, local_run):
        from conftest import CycloptsTestRunner

        from hive_cli.app import app

        cli = CycloptsTestRunner()
        cli.invoke(app, ["work", "dismiss", "local:1", "F3"])
        out = cli.invoke(app, ["work", "undismiss", "local:1", "F3"])
        assert out.exit_code == 0, out.output
        assert out.output == (
            "Undismissed F3 of verify/review (round 2, attempt 1). "
            "Continue with `hive work local:1`.\n"
        )
        again = cli.invoke(app, ["work", "undismiss", "local:1", "F3"])
        assert again.exit_code != 0 and "is not dismissed" in again.output
