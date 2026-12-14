"""An in-memory S3 client for tests: no network, no boto3.

mode "honor": If-None-Match: * is enforced (AWS, MinIO, R2).
mode "ignore": the header is ignored and objects are overwritten (Garage).
mode "reject": any write with the header fails with 501 (B2).
`if_match` is the same for If-Match: "honor" (412 on a wrong ETag, 404 on
a missing key), "ignore" (writes anyway) or "reject" (501). `faults`:
(status, code) errors the next conditional puts raise, one each. ETags are the
quoted md5 of the body, as S3 returns them. `before_put(kwargs)` runs at
the start of each put, to stage races; `puts` records every put's kwargs.
Errors carry botocore's `.response` shape.
"""

from __future__ import annotations

import hashlib
import io
import sys
from collections.abc import Callable
from types import SimpleNamespace

S3_CONFIG = "work:\n  artifacts:\n    backend: s3\n    s3: {bucket: b, prefix: hive/}\n"


def use_s3(repo, monkeypatch, s3, config: str = S3_CONFIG, path: str = ".hive.yml"):
    """Point hive at `s3` (a FakeS3) through a fake boto3: writes `config`
    to `repo/path`, keeps probe results in the repo, sets fake AWS keys.
    Returns the fake boto3 (its `calls` hold each client's keyword names)."""
    from hive_cli.config import reset_settings
    from hive_cli.services import work_s3

    (repo / path).write_text(config)
    reset_settings()
    boto3 = SimpleNamespace(calls=[])

    def client(service, **kw):
        boto3.calls.append(sorted(kw))
        return s3

    boto3.client = client
    monkeypatch.setitem(sys.modules, "boto3", boto3)
    monkeypatch.setattr(work_s3, "probe_cache", lambda: repo / "probes.json")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    return boto3


class FakeClientError(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(f"{code} ({status})")
        self.response = {
            "Error": {"Code": code},
            "ResponseMetadata": {"HTTPStatusCode": status},
        }


class FakeS3:
    def __init__(
        self,
        mode: str = "honor",
        page_size: int = 1000,
        endpoint: str = "https://s3.us-east-1.amazonaws.com",
        if_match: str = "honor",
        before_put: Callable[[dict], None] | None = None,
    ):
        # boto3 clients expose the endpoint they really use here.
        self.meta = SimpleNamespace(endpoint_url=endpoint)
        self.mode = mode
        self.page_size = page_size
        self.objects: dict[tuple[str, str], bytes] = {}
        self.calls: list[tuple[str, str]] = []
        self.if_match = if_match
        self.before_put = before_put
        self.puts: list[dict] = []
        self.faults: list[tuple[int, str]] = []  # next conditional puts fail

    def etag(self, key: str, bucket: str = "b") -> str | None:
        body = self.objects.get((bucket, key))
        return None if body is None else f'"{hashlib.md5(body).hexdigest()}"'

    def put_object(self, *, Bucket, Key, Body, IfNoneMatch=None, IfMatch=None, **kw):
        put = {"Key": Key, "IfNoneMatch": IfNoneMatch, "IfMatch": IfMatch}
        if self.before_put is not None:
            self.before_put(dict(put))
        self.calls.append(("put", Key))
        self.puts.append(put)
        self._check(Bucket, Key, IfNoneMatch, IfMatch)
        self.objects[(Bucket, Key)] = Body if isinstance(Body, bytes) else Body.encode()
        return {"ETag": self.etag(Key, Bucket)}

    def _check(self, bucket, key, none_match, match) -> None:
        """Raise what the store would for these conditions."""
        if (none_match or match) and self.faults:
            raise FakeClientError(*self.faults.pop(0))
        rejected = (none_match is not None and self.mode == "reject") or (
            match is not None and self.if_match == "reject"
        )
        if rejected:
            raise FakeClientError(501, "NotImplemented")
        exists = (bucket, key) in self.objects
        if none_match == "*" and self.mode == "honor" and exists:
            raise FakeClientError(412, "PreconditionFailed")
        if match is None or self.if_match != "honor":
            return
        if not exists:
            raise FakeClientError(404, "NoSuchKey")
        if match != self.etag(key, bucket):
            raise FakeClientError(412, "PreconditionFailed")

    def get_object(self, *, Bucket, Key, **_):
        self.calls.append(("get", Key))
        if (Bucket, Key) not in self.objects:
            raise FakeClientError(404, "NoSuchKey")
        body = self.objects[(Bucket, Key)]
        return {"Body": io.BytesIO(body), "ETag": self.etag(Key, Bucket)}

    def delete_object(self, *, Bucket, Key, **_):
        self.calls.append(("delete", Key))
        self.objects.pop((Bucket, Key), None)
        return {}

    def list_objects_v2(self, *, Bucket, Prefix, ContinuationToken=None, **_):
        self.calls.append(("list", Prefix))
        keys = sorted(
            k for b, k in self.objects if b == Bucket and k.startswith(Prefix)
        )
        start = int(ContinuationToken or 0)
        page = keys[start : start + self.page_size]
        out = {"Contents": [{"Key": k} for k in page]}
        if start + self.page_size < len(keys):
            out |= {
                "IsTruncated": True,
                "NextContinuationToken": str(start + self.page_size),
            }
        return out

    def keys(self, bucket: str = "b") -> list[str]:
        return sorted(k for b, k in self.objects if b == bucket)
