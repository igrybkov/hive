"""The s3 artifact store, against an in-memory fake client. No network."""

from __future__ import annotations

import os
import sys

import pytest
from fake_s3 import FakeClientError, FakeS3

from hive_cli.config.work import S3StoreConfig
from hive_cli.core.errors import HiveError
from hive_cli.services import work_local, work_s3
from hive_cli.work.artifacts import Artifact, ArtifactMeta


def _cfg(**kw) -> S3StoreConfig:
    return S3StoreConfig(bucket="b", **kw)


def _artifact(step="implement", r=1, a=1):
    return Artifact(
        meta=ArtifactMeta(
            ticket="local:1",
            workflow="default",
            step=step,
            kind="agent",
            round=r,
            attempt=a,
            outcome="pass",
        ),
        body="## Summary\nDid it.\n",
    )


@pytest.fixture
def cache(tmp_path):
    return tmp_path / "probes.json"


class TestKeys:
    @pytest.mark.parametrize("prefix", ["hive/", "hive", "/hive/"])
    def test_prefix_slashes_do_not_matter(self, prefix, tmp_path):
        store = work_s3.S3Store(FakeS3(), _cfg(prefix=prefix), "1", tmp_path)
        assert store.key("verify/fix", 2, 1, "md") == "hive/1/verify/fix/2-1.md"

    def test_empty_prefix(self, tmp_path):
        store = work_s3.S3Store(FakeS3(), _cfg(prefix=""), "7", tmp_path)
        assert store.key("implement", 1, 1, "log") == "7/implement/1-1.log"


class TestStore:
    def test_put_writes_md_and_log_with_if_none_match(self, tmp_path):
        s3 = FakeS3()
        store = work_s3.S3Store(s3, _cfg(), "1", tmp_path / "run")
        where = store.put(_artifact(), log="full log")
        assert where == "s3://b/hive/1/implement/1-1.md"
        assert s3.keys() == ["hive/1/implement/1-1.log", "hive/1/implement/1-1.md"]
        assert store.log("implement", 1, 1) == "full log"
        assert store.log("implement", 1, 2) is None

    def test_second_put_is_file_exists(self, tmp_path):
        s3 = FakeS3()
        store = work_s3.S3Store(s3, _cfg(), "1", tmp_path / "run")
        store.put(_artifact())
        with pytest.raises(FileExistsError):
            store.put(_artifact())

    def test_other_errors_are_hive_errors(self, tmp_path):
        class Denied(FakeS3):
            def put_object(self, **kw):
                raise FakeClientError(403, "AccessDenied")

        store = work_s3.S3Store(Denied(), _cfg(), "1", tmp_path / "run")
        with pytest.raises(HiveError, match=r"AccessDenied \(HTTP 403\)"):
            store.put(_artifact())

    def test_all_reads_the_bucket_and_fills_the_mirror(self, tmp_path):
        s3 = FakeS3(page_size=2)
        writer = work_s3.S3Store(s3, _cfg(), "1", tmp_path / "elsewhere")
        writer.put(_artifact(), log="log 1")
        writer.put(_artifact("verify/test", 1, 1))
        writer.put(_artifact("verify/test", 2, 1))
        # Another ticket and a stray object are not this ticket's artifacts.
        work_s3.S3Store(s3, _cfg(), "2", tmp_path / "x").put(_artifact())
        s3.put_object(Bucket="b", Key="hive/1/notes.md", Body=b"no frontmatter")

        reader = work_s3.S3Store(s3, _cfg(), "1", tmp_path / "run")
        found = reader.all()
        assert sorted(a.meta.key for a in found) == [
            ("implement", 1, 1),
            ("verify/test", 1, 1),
            ("verify/test", 2, 1),
        ]
        mirrored = reader.path_of("verify/test", 2, 1)
        assert mirrored == tmp_path / "run" / "verify/test" / "2-1.md"
        assert mirrored.read_text().startswith("---\n")

    def test_all_fetches_each_object_once(self, tmp_path):
        s3 = FakeS3()
        store = work_s3.S3Store(s3, _cfg(), "1", tmp_path / "run")
        work_s3.S3Store(s3, _cfg(), "1", tmp_path / "w").put(_artifact())
        store.all()
        store.all()
        assert [c for c in s3.calls if c[0] == "get"] == [
            ("get", "hive/1/implement/1-1.md"),
            ("get", "hive/1/implement/1-1.log"),  # mirrored with it
        ]

    def test_mirror_tolerates_existing_files(self, tmp_path):
        s3 = FakeS3()
        store = work_s3.S3Store(s3, _cfg(), "1", tmp_path / "run")
        store.put(_artifact(), log="x")
        fresh = work_s3.S3Store(s3, _cfg(), "1", tmp_path / "run")
        assert [a.meta.key for a in fresh.all()] == [("implement", 1, 1)]
        assert (tmp_path / "run" / "implement" / "1-1.log").read_text() == "x"

    def test_mirror_takes_the_bucket_version_when_they_differ(self, tmp_path):
        s3 = FakeS3()
        run = tmp_path / "run"
        work_s3.S3Store(s3, _cfg(), "1", tmp_path / "w").put(_artifact())
        stale = run / "implement" / "1-1.md"
        stale.parent.mkdir(parents=True)
        stale.write_text("stale local artifact")
        work_s3.S3Store(s3, _cfg(), "1", run).all()
        remote = s3.objects[("b", "hive/1/implement/1-1.md")].decode()
        assert stale.read_text() == remote

    @pytest.mark.parametrize(
        ("key", "step"),
        [
            ("hive/1/../../escape/1-1.md", "../../escape"),
            ("hive/1/a//b/1-1.md", "a//b"),
            ("hive/1/implement/notes.md", "implement"),
        ],
    )
    def test_objects_outside_artifact_slots_are_skipped(self, key, step, tmp_path):
        from hive_cli.work import artifacts as art

        s3 = FakeS3()
        body = art.dump(_artifact(step=step)).encode()
        s3.put_object(Bucket="b", Key=key, Body=body)
        box = tmp_path / "box"
        run = box / "deep" / "run"
        assert work_s3.S3Store(s3, _cfg(), "1", run).all() == []
        written = [p for p in box.rglob("*") if p.is_file()]
        assert written == []

    @pytest.mark.parametrize(
        "body",
        [
            b"no frontmatter",
            b"---\nnot: an artifact\n---\n",
            b"STEP:../../escape",  # meta disagrees with the key
            b"STEP:/tmp/abs",
            b"STEP:verify/test",
            b"ROUND:2",
        ],
    )
    def test_bad_object_in_an_artifact_slot_is_an_error(self, body, tmp_path):
        # It holds the key, so a new attempt there would get 412 forever.
        from hive_cli.work import artifacts as art

        text = body.decode()
        if text.startswith("STEP:"):
            body = art.dump(_artifact(step=text[5:])).encode()
        elif text.startswith("ROUND:"):
            body = art.dump(_artifact(r=int(text[6:]))).encode()
        s3 = FakeS3()
        s3.put_object(Bucket="b", Key="hive/1/implement/1-1.md", Body=body)
        box = tmp_path / "box"
        store = work_s3.S3Store(s3, _cfg(), "1", box / "run")
        with pytest.raises(HiveError, match=r"s3://b/hive/1/implement/1-1\.md") as e:
            store.all()
        assert "\n" not in str(e.value)
        assert not [p for p in box.rglob("*") if p.is_file()]

    @pytest.mark.parametrize(
        "body",
        [
            b"---\nstep: [unclosed\n---\n",  # yaml.YAMLError
            b"---\n- a list\n---\n",
            b"\xff\xfe not utf-8",
        ],
    )
    def test_unreadable_object_in_a_slot_names_the_key(self, body, tmp_path):
        s3 = FakeS3()
        s3.put_object(Bucket="b", Key="hive/1/implement/1-1.md", Body=body)
        store = work_s3.S3Store(s3, _cfg(), "1", tmp_path / "run")
        with pytest.raises(HiveError, match=r"s3://b/hive/1/implement/1-1\.md"):
            store.all()

    def test_stream_error_names_the_key(self, tmp_path):
        class Broken:
            def read(self):
                raise OSError("connection reset")

        class Streaming(FakeS3):
            def get_object(self, **kw):
                return {"Body": Broken()}

        s3 = Streaming()
        s3.put_object(Bucket="b", Key="hive/1/implement/1-1.md", Body=b"x")
        store = work_s3.S3Store(s3, _cfg(), "1", tmp_path / "run")
        with pytest.raises(HiveError, match=r"s3://b/hive/1/implement/1-1\.md"):
            store.all()

    def test_all_mirrors_logs_too(self, tmp_path):
        s3 = FakeS3()
        work_s3.S3Store(s3, _cfg(), "1", tmp_path / "w").put(_artifact(), log="L")
        work_s3.S3Store(s3, _cfg(), "1", tmp_path / "w").put(_artifact(a=2))
        run = tmp_path / "run"
        stale = run / "implement" / "1-1.log"
        stale.parent.mkdir(parents=True)
        stale.write_text("old store's log")
        work_s3.S3Store(s3, _cfg(), "1", run).all()
        assert stale.read_text() == "L"
        assert not (run / "implement" / "1-2.log").exists()

    def test_artifact_is_written_before_its_log(self, tmp_path):
        s3 = FakeS3()
        store = work_s3.S3Store(s3, _cfg(), "1", tmp_path / "run")
        store.put(_artifact(), log="full log")
        puts = [k for op, k in s3.calls if op == "put"]
        assert puts == ["hive/1/implement/1-1.md", "hive/1/implement/1-1.log"]

    def test_lost_race_writes_no_log(self, tmp_path):
        s3 = FakeS3()
        store = work_s3.S3Store(s3, _cfg(), "1", tmp_path / "run")
        store.put(_artifact(), log="first run")
        with pytest.raises(FileExistsError):
            store.put(_artifact(), log="second run")
        assert store.log("implement", 1, 1) == "first run"
        assert (tmp_path / "run/implement/1-1.log").read_text() == "first run"

    def test_retry_after_md_failure_pairs_the_new_log(self, tmp_path):
        class Flaky(FakeS3):
            fail_next_md = True

            def put_object(self, **kw):
                if kw["Key"].endswith(".md") and self.fail_next_md:
                    self.fail_next_md = False
                    raise FakeClientError(503, "SlowDown")
                return super().put_object(**kw)

        s3 = Flaky()
        store = work_s3.S3Store(s3, _cfg(), "1", tmp_path / "run")
        with pytest.raises(HiveError, match="SlowDown"):
            store.put(_artifact(), log="first run")
        assert s3.keys() == []  # nothing half-written
        store.put(_artifact(), log="second run")
        assert store.log("implement", 1, 1) == "second run"
        assert (tmp_path / "run/implement/1-1.log").read_text() == "second run"

    def test_failed_log_write_leaves_no_wrong_log(self, tmp_path):
        class Flaky(FakeS3):
            def put_object(self, **kw):
                if kw["Key"].endswith(".log"):
                    raise FakeClientError(503, "SlowDown")
                return super().put_object(**kw)

        s3 = Flaky()
        store = work_s3.S3Store(s3, _cfg(), "1", tmp_path / "run")
        with pytest.raises(HiveError, match="SlowDown"):
            store.put(_artifact(), log="first run")
        # The artifact is recorded; its log is missing, never another run's.
        with pytest.raises(FileExistsError):
            store.put(_artifact(), log="second run")
        assert store.log("implement", 1, 1) is None
        assert [a.meta.key for a in store.all()] == [("implement", 1, 1)]


class TestCheckMirror:
    def test_local_artifact_missing_from_the_bucket_is_refused(self, tmp_path):
        run = tmp_path / "run"
        work_local.LocalStore(run).put(_artifact("verify/review"))
        store = work_s3.S3Store(FakeS3(), _cfg(), "1", run)
        with pytest.raises(HiveError, match="not in s3://b/hive/1/") as err:
            store.check_mirror()
        assert "verify/review/1-1.md" in str(err.value)
        assert "\n" not in str(err.value)
        assert (run / "verify/review/1-1.md").is_file()  # nothing deleted

    def test_local_log_missing_from_the_bucket_is_refused(self, tmp_path):
        s3 = FakeS3()
        run = tmp_path / "run"
        work_s3.S3Store(s3, _cfg(), "1", run).put(_artifact())  # no log
        (run / "implement" / "1-1.log").write_text("old store's log")
        store = work_s3.S3Store(s3, _cfg(), "1", run)
        with pytest.raises(HiveError, match=r"implement/1-1\.log"):
            store.check_mirror()

    def test_mirror_of_the_bucket_passes(self, tmp_path):
        s3 = FakeS3()
        run = tmp_path / "run"
        work_s3.S3Store(s3, _cfg(), "1", run).put(_artifact(), log="x")
        (run / "claims").mkdir()
        (run / "claims" / "start.json").write_text("{}")
        work_s3.S3Store(s3, _cfg(), "1", run).check_mirror()

    def test_an_artifact_published_during_the_check_is_not_refused(self, tmp_path):
        """show/findings beside a running runner: the bucket gets the put,
        then the mirror, while the check lists the bucket."""
        s3 = FakeS3()
        run = tmp_path / "run"
        store = work_s3.S3Store(s3, _cfg(), "1", run)
        store.put(_artifact())
        real = store._keys

        def keys_then_publish():
            listed = real()
            work_s3.S3Store(s3, _cfg(), "1", run).put(_artifact("verify/review"))
            return listed

        store._keys = keys_then_publish
        store.check_mirror()

    def test_empty_or_missing_run_folder_passes(self, tmp_path):
        work_s3.S3Store(FakeS3(), _cfg(), "1", tmp_path / "none").check_mirror()


class TestProbe:
    def test_honoring_bucket_passes_once_and_cleans_up(self, cache):
        s3 = FakeS3("honor")
        work_s3.probe(s3, _cfg(), cache)
        assert s3.keys() == []  # the probe key was deleted
        puts = [c for c in s3.calls if c[0] == "put"]
        assert len(puts) == 2 and puts[0][1].startswith("hive/.hive-probe/")
        s3.calls.clear()
        work_s3.probe(s3, _cfg(), cache)
        assert s3.calls == []  # remembered: no second probe

    def test_overwriting_bucket_is_refused(self, cache):
        with pytest.raises(HiveError, match="overwrote an existing key") as err:
            work_s3.probe(FakeS3("ignore"), _cfg(), cache)
        assert "\n" not in str(err.value)
        assert not cache.exists()

    def test_bucket_rejecting_the_header_is_refused(self, cache):
        with pytest.raises(HiveError, match=r"NotImplemented \(HTTP 501\)"):
            work_s3.probe(FakeS3("reject"), _cfg(), cache)
        assert not cache.exists()

    @pytest.mark.parametrize(
        "exc",
        [
            FakeClientError(403, "AccessDenied"),
            FakeClientError(404, "NoSuchBucket"),
            Exception("Unable to locate credentials"),
        ],
    )
    def test_access_problems_are_not_blamed_on_the_header(self, exc, cache):
        class Broken(FakeS3):
            def put_object(self, **kw):
                raise exc

        with pytest.raises(HiveError, match="could not write to s3://b") as err:
            work_s3.probe(Broken(), _cfg(), cache)
        assert "cannot hold" not in str(err.value)
        assert "credentials" in (err.value.hint or "")
        assert not cache.exists()

    def test_precondition_code_without_412_status_is_refused(self, cache):
        class Odd(FakeS3):
            def put_object(self, **kw):
                if (kw["Bucket"], kw["Key"]) in self.objects:
                    raise FakeClientError(400, "PreconditionFailed")
                return super().put_object(**kw)

        with pytest.raises(HiveError, match="not 412"):
            work_s3.probe(Odd(), _cfg(), cache)
        assert not cache.exists()

    def test_remembering_keeps_entries_written_meanwhile(self, cache, monkeypatch):
        # Another process records bucket "x" while this one probes "b".
        real = work_s3._probe_writes

        def racing(client, cfg, key):
            real(client, cfg, key)
            cache.write_text('["https://elsewhere|x"]')

        monkeypatch.setattr(work_s3, "_probe_writes", racing)
        work_s3.probe(FakeS3(), _cfg(), cache)
        assert work_s3.probe_passes(cache) == {
            "https://elsewhere|x",
            "https://s3.us-east-1.amazonaws.com|b",
        }

    def test_probe_holds_a_lock(self, cache, monkeypatch):
        import fcntl

        seen = []

        def check(client, cfg, key):
            lock = cache.with_suffix(".lock")
            fd = os.open(lock, os.O_RDWR)
            try:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                seen.append(True)
            finally:
                os.close(fd)

        monkeypatch.setattr(work_s3, "_probe_writes", check)
        work_s3.probe(FakeS3(), _cfg(), cache)
        assert seen == [True]

    def test_remembered_per_endpoint_and_bucket(self, cache):
        work_s3.probe(FakeS3(), _cfg(), cache)
        other = FakeS3("ignore", endpoint="https://garage.lan")
        with pytest.raises(HiveError):
            work_s3.probe(other, _cfg(endpoint="https://garage.lan"), cache)
        with pytest.raises(HiveError):
            work_s3.probe(other, S3StoreConfig(bucket="other"), cache)

    def test_keyed_by_the_endpoint_the_client_really_uses(self, cache):
        # No endpoint in hive config, but AWS_ENDPOINT_URL (or a profile)
        # points boto3 elsewhere: the AWS pass must not cover that store.
        work_s3.probe(FakeS3(), _cfg(), cache)
        garage = FakeS3("ignore", endpoint="https://garage.lan")
        with pytest.raises(HiveError, match="overwrote an existing key"):
            work_s3.probe(garage, _cfg(), cache)

    def test_default_cache_is_in_state_home(self, tmp_path):
        assert work_s3.probe_cache() == tmp_path / "state" / "hive" / "s3-probes.json"


ENV = {"AWS_ACCESS_KEY_ID": "id", "AWS_SECRET_ACCESS_KEY": "secret"}


class FakeBoto3:
    def __init__(self, client=None):
        self.kwargs = None
        self._client = client or FakeS3()

    def client(self, service, **kw):
        assert service == "s3"
        self.kwargs = kw
        return self._client


class TestClient:
    def test_missing_boto3_is_a_clear_error(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "boto3", None)
        with pytest.raises(HiveError, match="needs boto3") as err:
            work_s3.make_client(_cfg(), ENV)
        assert "hive-cli[s3]" in (err.value.hint or "")

    def test_credentials_come_only_from_the_runner_env(self, monkeypatch):
        fake = FakeBoto3()
        monkeypatch.setitem(sys.modules, "boto3", fake)
        env = ENV | {"AWS_SESSION_TOKEN": "tok", "AWS_PROFILE": "p"}
        work_s3.make_client(_cfg(endpoint="https://s3.lan", region="r"), env)
        assert sorted(fake.kwargs) == [
            "aws_access_key_id",
            "aws_secret_access_key",
            "aws_session_token",
            "endpoint_url",
            "region_name",
        ]

    @pytest.mark.parametrize("missing", sorted(ENV))
    def test_missing_env_credentials_are_a_clear_error(self, monkeypatch, missing):
        monkeypatch.setitem(sys.modules, "boto3", FakeBoto3())
        env = {k: v for k, v in ENV.items() if k != missing}
        with pytest.raises(HiveError, match=missing) as err:
            work_s3.make_client(_cfg(), env)
        assert "~/.aws" in (err.value.hint or "")

    def test_open_store_probes_before_returning(self, monkeypatch, tmp_path):
        monkeypatch.setattr(work_s3, "make_client", lambda cfg, env: FakeS3("ignore"))
        with pytest.raises(HiveError, match="cannot hold hive work artifacts"):
            work_s3.open_store(_cfg(), "1", tmp_path / "run", ENV)

    def test_open_store_leaves_the_mirror_check_to_the_runner(
        self, monkeypatch, tmp_path, cache
    ):
        # The runner checks it while it holds the claim (work_run.run).
        monkeypatch.setattr(work_s3, "make_client", lambda cfg, env: FakeS3())
        monkeypatch.setattr(work_s3, "probe_cache", lambda: cache)
        work_local.LocalStore(tmp_path / "run").put(_artifact())
        work_s3.open_store(_cfg(), "1", tmp_path / "run", ENV)


def test_answers_live_in_the_mirror(tmp_path):
    store = work_s3.S3Store(FakeS3(), _cfg(), "1", tmp_path / "run")
    store.put_answer("plan", 1, 1, "yes")
    assert store.answers() == {("plan", 1, 1): "yes"}
    assert work_local.LocalStore(tmp_path / "run").answers() == store.answers()


def test_has_keys_needs_both_names():
    assert work_s3.has_keys({"AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "y"})
    assert not work_s3.has_keys({"AWS_ACCESS_KEY_ID": "x"})
    assert not work_s3.has_keys({"AWS_SECRET_ACCESS_KEY": "y"})
    assert not work_s3.has_keys({"AWS_ACCESS_KEY_ID": "", "AWS_SECRET_ACCESS_KEY": "y"})
