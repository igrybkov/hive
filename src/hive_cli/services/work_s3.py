"""The `s3` artifact store for `hive work`: write-once objects in a bucket.

Keys: `<prefix>/<ticket-id>/<step path>/<round>-<attempt>.md` (and `.log`).
Every write sends `If-None-Match: *`, so the bucket itself refuses to
overwrite an artifact; a 412 becomes FileExistsError, like O_EXCL locally.

Not every "S3" honors that header: Garage ignores it and overwrites, B2
rejects it. So before a bucket is first used, `probe` writes one test key
twice and needs a 412 on the second write. A bucket that passes is
remembered (per endpoint and bucket) so the probe runs once.
`probe_capability` runs other probes the same way, cached per capability:
work_s3_lock probes If-Match for its admission lease.

The bucket is the truth; the run folder holds a mirror of it. Agents have
no S3 credentials (`AWS_*` is never passed to them), so template paths and
`hive work show|findings` inside a step read the mirror. Dismissal records
(work_dismiss) live beside the artifacts in the bucket, written once, and
are mirrored the same way. An undismissal is a newer, numbered record.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import uuid
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any, Protocol

import yaml

from ..config.work import S3StoreConfig
from ..core import paths
from ..core.errors import HiveError
from ..work import artifacts as art
from ..work.ports import StoreCapabilities
from . import work_dismiss, work_local

INSTALL_HINT = (
    "install hive with the s3 extra: uv tool install --reinstall "
    "--from git+https://github.com/igrybkov/hive.git 'hive-cli[s3]'"
)
PROBE_DIR = ".hive-probe"
SLOT = re.compile(r"(?P<step>.+)/(?P<round>\d+)-(?P<attempt>\d+)\.md")


class S3Client(Protocol):
    """The part of boto3's S3 client the store uses."""

    def put_object(self, **kw: Any) -> Any: ...

    def get_object(self, **kw: Any) -> Any: ...

    def delete_object(self, **kw: Any) -> Any: ...

    def list_objects_v2(self, **kw: Any) -> Any: ...


def error_of(exc: Exception) -> tuple[int | None, str]:
    """(HTTP status, error code) of a botocore ClientError; (None, "") for
    anything else. Read by shape so botocore need not be imported."""
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return None, ""
    status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return status, str(response.get("Error", {}).get("Code", ""))


def precondition_failed(exc: Exception) -> bool:
    status, code = error_of(exc)
    return status == 412 or code == "PreconditionFailed"


def not_found(exc: Exception) -> bool:
    status, code = error_of(exc)
    return status == 404 or code in ("NoSuchKey", "404", "NotFound")


def describe(exc: Exception) -> str:
    status, code = error_of(exc)
    if status is None and not code:
        return str(exc) or type(exc).__name__
    return f"{code or 'error'} (HTTP {status})"


def join_key(prefix: str, *parts: str) -> str:
    """`hive/` and `hive` give the same key; an empty prefix adds nothing."""
    head = prefix.strip("/")
    return "/".join([head, *parts] if head else parts)


CREDENTIAL_VARS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")


def has_keys(env: Mapping[str, str]) -> bool:
    """Both S3 keys are in this env: a runner's shell (steps never get them)."""
    return all(env.get(name) for name in CREDENTIAL_VARS)


def _credentials(env: Mapping[str, str]) -> dict[str, str]:
    """Keys from the runner's env only. clean_env drops every AWS_* name, so
    agents never see them. boto3's chain is not used: it would also read
    ~/.aws, which agents (running as the same user) can read too."""
    missing = [name for name in CREDENTIAL_VARS if not env.get(name)]
    if missing:
        raise HiveError(
            f"the s3 artifact store needs {' and '.join(missing)} in the "
            "environment of the shell that runs hive",
            hint="hive reads S3 keys only from AWS_ACCESS_KEY_ID, "
            "AWS_SECRET_ACCESS_KEY and AWS_SESSION_TOKEN, never from ~/.aws, "
            "so agents cannot read them",
        )
    keys = {
        "aws_access_key_id": env["AWS_ACCESS_KEY_ID"],
        "aws_secret_access_key": env["AWS_SECRET_ACCESS_KEY"],
    }
    if env.get("AWS_SESSION_TOKEN"):
        keys["aws_session_token"] = env["AWS_SESSION_TOKEN"]
    return keys


def make_client(cfg: S3StoreConfig, env: Mapping[str, str]) -> S3Client:
    """A boto3 S3 client with keys from the runner's env (see _credentials)."""
    try:
        import boto3
    except ImportError:
        raise HiveError(
            "the s3 artifact store needs boto3, which is not installed",
            hint=INSTALL_HINT,
        ) from None
    return boto3.client(
        "s3",
        endpoint_url=cfg.endpoint,
        region_name=cfg.region,
        **_credentials(env),
    )


# ---------------------------------------------------------------------------
# Probe
# ---------------------------------------------------------------------------


def probe_cache() -> Path:
    return paths.xdg_state_home() / "hive" / "s3-probes.json"


def bucket_id(client: S3Client, cfg: S3StoreConfig) -> str:
    """The endpoint the client really talks to, not the configured one:
    boto3 also takes it from AWS_ENDPOINT_URL(_S3) or a profile, and a pass
    on one store must never cover another."""
    meta = getattr(client, "meta", None)
    endpoint = getattr(meta, "endpoint_url", None) or cfg.endpoint or "aws"
    return f"{endpoint}|{cfg.bucket}"


def probe_passes(cache: Path) -> set[str]:
    try:
        return set(json.loads(cache.read_text(encoding="utf-8")))
    except OSError, ValueError, TypeError:
        return set()


def remember_probe(cache: Path, bucket_id: str) -> None:
    known = probe_passes(cache) | {bucket_id}
    cache.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache.with_suffix(f".{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(json.dumps(sorted(known)), encoding="utf-8")
    tmp.replace(cache)


def _refuse(cfg: S3StoreConfig, why: str) -> HiveError:
    return HiveError(
        f"S3 bucket {cfg.bucket!r} cannot hold hive work artifacts: {why}",
        hint="use a store that honors If-None-Match: * (AWS S3 does), "
        "or set work.artifacts.backend to local",
    )


def _access_problem(exc: Exception) -> bool:
    """No credentials, no access, no such bucket, no endpoint: the store
    was never reached, so the header is not to blame."""
    status, _ = error_of(exc)
    reached = status in (301, 400, 403, 404) and not header_rejected(exc)
    return status is None or reached


def header_rejected(exc: Exception) -> bool:
    """The store refused a header it does not support."""
    _, code = error_of(exc)
    return code in ("NotImplemented", "InvalidArgument", "InvalidRequest")


def _probe_writes(client: S3Client, cfg: S3StoreConfig, key: str) -> str | None:
    """None on a pass; a bucket that fails raises HiveError."""
    put = {"Bucket": cfg.bucket, "Key": key, "Body": b"probe", "IfNoneMatch": "*"}
    try:
        client.put_object(**put)
    except Exception as exc:
        if _access_problem(exc):
            raise HiveError(
                f"could not write to s3://{cfg.bucket}: {describe(exc)}",
                hint="check the AWS credentials, the endpoint and the bucket name",
            ) from None
        raise _refuse(cfg, f"a conditional write failed with {describe(exc)}") from None
    try:
        client.put_object(**put)
    except Exception as exc:
        if error_of(exc)[0] == 412:
            return None
        raise _refuse(
            cfg, f"a second conditional write failed with {describe(exc)}, not 412"
        ) from None
    raise _refuse(cfg, "it overwrote an existing key despite If-None-Match: *")


@contextlib.contextmanager
def probe_locked(cache: Path) -> Iterator[None]:
    """One probe per machine at a time, so two runs neither probe the same
    bucket twice nor drop each other's entry from the cache."""
    cache.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(cache.with_suffix(".lock"), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def probe(client: S3Client, cfg: S3StoreConfig, cache: Path | None = None) -> None:
    """Make sure the bucket refuses overwrites; raise HiveError if not."""
    cache = cache or probe_cache()
    with probe_locked(cache):
        _probe_once(client, cfg, cache, bucket_id(client, cfg), _probe_writes)


def probe_capability(
    client: S3Client,
    cfg: S3StoreConfig,
    name: str,
    writes: Callable[[S3Client, S3StoreConfig, str], str | None],
    cache: Path | None = None,
) -> str | None:
    """None when the bucket has capability `name`; else why not. `writes`
    runs on a fresh key under PROBE_DIR (deleted after) and returns None on
    a pass. Passes are cached as '<bucket_id>|<name>'; failures are not."""
    cache = cache or probe_cache()
    with probe_locked(cache):
        known = f"{bucket_id(client, cfg)}|{name}"
        return _probe_once(client, cfg, cache, known, writes)


def _probe_once(
    client: S3Client,
    cfg: S3StoreConfig,
    cache: Path,
    known: str,
    writes: Callable[[S3Client, S3StoreConfig, str], str | None],
) -> str | None:
    if known in probe_passes(cache):
        return None
    key = join_key(cfg.prefix, PROBE_DIR, uuid.uuid4().hex)
    try:
        why = writes(client, cfg, key)
    finally:
        try:
            client.delete_object(Bucket=cfg.bucket, Key=key)
        except Exception:  # noqa: BLE001 - a leftover probe key is harmless
            pass
    if why is None:
        remember_probe(cache, known)
    return why


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------


def _mirror(path: Path, text: str) -> None:
    """Copy an object into the mirror. The bucket is the truth: a local
    file with other content (left by the local store or another bucket)
    is replaced, so agents never read a stale artifact."""
    try:
        if path.read_text(encoding="utf-8") == text:
            return
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _safe_step(step: str) -> bool:
    """A relative slash path with plain segments: it stays inside the
    mirror folder."""
    parts = step.split("/")
    return "\\" not in step and all(p not in ("", ".", "..") for p in parts)


class S3Store:
    """Artifacts as write-once S3 objects, mirrored into `mirror_dir`."""

    capabilities = StoreCapabilities(conditional_writes=True)
    # The runner holds the S3 keys in its env. Shell steps run code that
    # agents may have edited, so they get no AWS_* names either.
    runner_only_env = ("AWS_",)

    def __init__(
        self, client: S3Client, cfg: S3StoreConfig, ticket_id: str, mirror_dir: Path
    ):
        self.client = client
        self.bucket = cfg.bucket
        self.root = join_key(cfg.prefix, ticket_id)
        self.mirror = work_local.LocalStore(mirror_dir)
        self._seen: dict[str, art.Artifact] = {}
        # key -> its dismissal record; None: a bad one
        self._dismissed: dict[str, work_dismiss.Record | None] = {}

    def key(self, step: str, round_: int, attempt: int, ext: str) -> str:
        return f"{self.root}/{step}/{round_}-{attempt}.{ext}"

    def _put_new(self, key: str, text: str) -> None:
        try:
            self.client.put_object(
                Bucket=self.bucket,
                Key=key,
                Body=text.encode("utf-8"),
                IfNoneMatch="*",
                ContentType="text/markdown; charset=utf-8",
            )
        except Exception as exc:
            if precondition_failed(exc):
                raise FileExistsError(f"s3://{self.bucket}/{key}") from None
            raise HiveError(
                f"could not write s3://{self.bucket}/{key}: {describe(exc)}"
            ) from None

    def _get(self, key: str) -> str | None:
        try:
            obj = self.client.get_object(Bucket=self.bucket, Key=key)
        except Exception as exc:
            if not_found(exc):
                return None
            raise HiveError(
                f"could not read s3://{self.bucket}/{key}: {describe(exc)}"
            ) from None
        try:
            return obj["Body"].read().decode("utf-8")
        except Exception as exc:  # stream reset, not UTF-8, ...
            raise HiveError(f"could not read s3://{self.bucket}/{key}: {exc}") from None

    def put(self, artifact: art.Artifact, log: str | None = None) -> str:
        m = artifact.meta
        key = self.key(m.step, m.round, m.attempt, "md")
        text = art.dump(artifact)
        # The `.md` goes first and decides who owns the attempt. The log is
        # written only by the put that won, so a log in the bucket always
        # belongs to its `.md`. If the log write fails, the log is missing,
        # never another run's.
        self._put_new(key, text)
        _mirror(self.mirror.path_of(m.step, m.round, m.attempt), text)
        self._seen[key] = artifact
        if log is not None:
            self._put_new(self.key(m.step, m.round, m.attempt, "log"), log)
            _mirror(self.mirror.log_path_of(m.step, m.round, m.attempt), log)
        return f"s3://{self.bucket}/{key}"

    def _keys(self) -> list[str]:
        keys: list[str] = []
        kw: dict[str, Any] = {"Bucket": self.bucket, "Prefix": f"{self.root}/"}
        while True:
            try:
                page = self.client.list_objects_v2(**kw)
            except Exception as exc:
                raise HiveError(
                    f"could not list s3://{self.bucket}/{self.root}/: {describe(exc)}"
                ) from None
            keys += [item["Key"] for item in page.get("Contents", [])]
            if not page.get("IsTruncated"):
                return sorted(keys)
            kw["ContinuationToken"] = page["NextContinuationToken"]

    def check_mirror(self) -> None:
        """Refuse a run folder that holds artifacts the bucket does not, for
        example after a switch from the local store or to another bucket.
        `hive work show|findings` read the folder, so such files would mix
        two stores. Nothing is deleted: the user moves the folder."""
        root = self.mirror.run_dir
        if not root.is_dir():
            return
        # Local files first: one mirrored after this walk is not judged, and
        # one in it was put in the bucket before it was mirrored.
        local = sorted(
            [
                *root.rglob("*-*.md"),
                *root.rglob("*-*.log"),
                *work_dismiss.record_paths(root),
            ]
        )
        keys = set(self._keys())
        extra = [
            rel
            for path in local
            if f"{self.root}/{(rel := path.relative_to(root).as_posix())}" not in keys
        ]
        if extra:
            raise HiveError(
                f"the run folder {root} has {len(extra)} artifact(s) not in "
                f"s3://{self.bucket}/{self.root}/ (first: {extra[0]}); they come "
                "from another store",
                hint="move that folder away, or set work.artifacts.backend "
                "back to the store that wrote it",
            )

    def _slot(self, key: str) -> tuple[str, int, int] | None:
        """(step, round, attempt) when `key` is where hive writes an
        artifact; None for anything else under the ticket's prefix."""
        match = SLOT.fullmatch(key.removeprefix(f"{self.root}/"))
        if not match or not _safe_step(match["step"]):
            return None
        return match["step"], int(match["round"]), int(match["attempt"])

    def _load(self, key: str, slot: tuple[str, int, int]) -> art.Artifact | None:
        """The artifact in an artifact slot. A slot taken by something else
        is an error: the runner would retry that attempt, get 412 on every
        write, and run the step again and again."""
        text = self._get(key)
        if text is None:
            return None
        try:
            found = art.parse(text)
        except ValueError, yaml.YAMLError:
            found = None
        if found is None or found.meta.key != slot:
            raise HiveError(
                f"s3://{self.bucket}/{key} is not the artifact for "
                f"{slot[0]} round {slot[1]} attempt {slot[2]}, and it blocks "
                "that attempt",
                hint="delete or fix that object, then run again",
            )
        _mirror(self.mirror.path_of(*slot), text)
        log = self._get(self.key(*slot, "log"))
        if log is not None:
            _mirror(self.mirror.log_path_of(*slot), log)
        return found

    def put_answer(self, step: str, round_: int, attempt: int, text: str) -> None:
        """Answers stay in the mirror: they are for local tickets, and
        `hive work answer` writes them to that folder under the claim."""
        self.mirror.put_answer(step, round_, attempt, text)

    def answers(self) -> dict[tuple[str, int, int], str]:
        return self.mirror.answers()

    def all(self) -> list[art.Artifact]:
        keys = self._keys()
        for key in keys:
            slot = self._slot(key)
            if slot is None or key in self._seen:
                continue  # not an artifact slot: never read or mirrored
            found = self._load(key, slot)
            if found is not None:
                self._seen[key] = found
        found = [self._seen[k] for k in sorted(self._seen)]
        return art.with_dismissed(found, self._marks(keys))

    def _marks(self, keys: list[str]) -> set[art.Dismissal]:
        """Dismissal records in the bucket; each read and mirrored once."""
        suffixes = (work_dismiss.SUFFIX, work_dismiss.UNDO_SUFFIX)
        for key in keys:
            if key.endswith(suffixes) and key not in self._dismissed:
                self._dismissed[key] = self._load_mark(key)
        return work_dismiss.newest(self._records())

    def _records(self) -> list[work_dismiss.Record]:
        return [r for r in self._dismissed.values() if r is not None]

    def _load_mark(self, key: str) -> work_dismiss.Record | None:
        rel = key.removeprefix(f"{self.root}/")
        text = self._get(key)
        found = work_dismiss.read_record(rel, text) if text is not None else None
        if found is None or text is None or not _safe_step(found[0][0]):
            return None
        _mirror(self.mirror.run_dir / rel, text)
        return found

    def dismiss(self, key: tuple[str, int, int], finding_id: str, text: str) -> None:
        """Write a dismissal once in the bucket (FileExistsError: it is
        dismissed already), then into the mirror."""
        seq = work_dismiss.next_seq(self._records(), (*key, finding_id))
        if seq % 2 == 0:
            raise FileExistsError(work_dismiss.rel_path(key, finding_id, seq - 1))
        self._put_mark(key, finding_id, seq, text)

    def undismiss(self, key: tuple[str, int, int], finding_id: str, text: str) -> None:
        """Write the record that undoes a dismissal. FileNotFoundError: it
        has none. FileExistsError: another host undid it first."""
        seq = work_dismiss.next_seq(self._records(), (*key, finding_id))
        if seq == 1:
            raise FileNotFoundError(work_dismiss.rel_path(key, finding_id))
        if seq % 2:
            raise FileExistsError(work_dismiss.rel_path(key, finding_id, seq - 1))
        self._put_mark(key, finding_id, seq, text)

    def _put_mark(
        self, key: tuple[str, int, int], finding_id: str, seq: int, text: str
    ) -> None:
        rel = work_dismiss.rel_path(key, finding_id, seq)
        self._put_new(f"{self.root}/{rel}", text)
        _mirror(self.mirror.run_dir / rel, text)
        self._dismissed[f"{self.root}/{rel}"] = ((*key, finding_id), seq)

    def log(self, step: str, round_: int, attempt: int) -> str | None:
        return self._get(self.key(step, round_, attempt, "log"))

    def path_of(self, step: str, round_: int, attempt: int) -> Path:
        return self.mirror.path_of(step, round_, attempt)


def open_store(
    cfg: S3StoreConfig, ticket_id: str, mirror_dir: Path, env: Mapping[str, str]
) -> S3Store:
    """A probed S3 store for one ticket: raises HiveError before any step
    runs when boto3 or the keys are missing or the bucket would overwrite
    artifacts. The runner calls check_mirror once it holds the claim."""
    client = make_client(cfg, env)
    probe(client, cfg)
    return S3Store(client, cfg, ticket_id, mirror_dir)
