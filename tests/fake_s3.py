"""An in-memory S3 client for tests: no network, no boto3.

mode "honor": If-None-Match: * is enforced (AWS, MinIO, R2).
mode "ignore": the header is ignored and objects are overwritten (Garage).
mode "reject": any write with the header fails with 501 (B2).
Errors carry botocore's `.response` shape.
"""

from __future__ import annotations

import io
from types import SimpleNamespace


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
    ):
        # boto3 clients expose the endpoint they really use here.
        self.meta = SimpleNamespace(endpoint_url=endpoint)
        self.mode = mode
        self.page_size = page_size
        self.objects: dict[tuple[str, str], bytes] = {}
        self.calls: list[tuple[str, str]] = []

    def put_object(self, *, Bucket, Key, Body, IfNoneMatch=None, **_):
        self.calls.append(("put", Key))
        if IfNoneMatch is not None and self.mode == "reject":
            raise FakeClientError(501, "NotImplemented")
        if (
            IfNoneMatch == "*"
            and self.mode == "honor"
            and (Bucket, Key) in self.objects
        ):
            raise FakeClientError(412, "PreconditionFailed")
        self.objects[(Bucket, Key)] = Body if isinstance(Body, bytes) else Body.encode()
        return {}

    def get_object(self, *, Bucket, Key, **_):
        self.calls.append(("get", Key))
        if (Bucket, Key) not in self.objects:
            raise FakeClientError(404, "NoSuchKey")
        return {"Body": io.BytesIO(self.objects[(Bucket, Key)])}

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
