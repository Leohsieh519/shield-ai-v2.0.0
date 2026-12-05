from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import TracebackType
from typing import Any

import pytest
from botocore.auth import S3SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials

from shield_ai.storage.r2 import R2Client, R2Error, canonical_query, sign

AK, SK = "AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY"
HOST = "acct.r2.cloudflarestorage.com"


@pytest.mark.parametrize(
    ("method", "path", "params", "body"),
    [
        ("GET", "/bucket", {"list-type": "2", "prefix": "backups/"}, b""),
        ("POST", "/bucket/backups/shield-1.sql.z.enc", {"uploads": ""}, b""),
        ("PUT", "/bucket/backups/a.enc", {"partNumber": "1", "uploadId": "x~y/z+"}, b"data"),
        ("DELETE", "/bucket/backups/a.enc", {}, b""),
    ],
)
def test_signature_matches_botocore(
    method: str, path: str, params: dict[str, str], body: bytes
) -> None:
    """和 botocore 的 SigV4 結果比對（用 http 讓 botocore 也簽 payload）。"""
    query = canonical_query(params)
    request = AWSRequest(
        method=method, url=f"http://{HOST}{path}" + (f"?{query}" if query else ""), data=body
    )
    S3SigV4Auth(Credentials(AK, SK), "s3", "auto").add_auth(request)
    now = datetime.strptime(request.headers["X-Amz-Date"], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)

    import hashlib

    ours = sign(
        method=method,
        host=HOST,
        path=path,
        query=query,
        payload_sha256=hashlib.sha256(body).hexdigest(),
        access_key_id=AK,
        secret_access_key=SK,
        now=now,
    )
    assert ours["Authorization"] == request.headers["Authorization"]


class FakeResponse:
    def __init__(self, status: int, body: bytes = b"", headers: dict[str, str] | None = None):
        self.status = status
        self._body = body
        self.headers = headers or {}

    async def read(self) -> bytes:
        return self._body

    async def __aenter__(self) -> "FakeResponse":
        return self

    async def __aexit__(
        self, t: type[BaseException] | None, e: BaseException | None, tb: TracebackType | None
    ) -> None:
        return None


NS = 'xmlns="http://s3.amazonaws.com/doc/2006-03-01/"'


class FakeSession:
    def __init__(self, fail_part: int | None = None) -> None:
        self.calls: list[tuple[str, str]] = []
        self.fail_part = fail_part

    def request(self, method: str, url: Any, headers: dict[str, str], data: bytes) -> FakeResponse:
        self.calls.append((method, str(url)))
        assert headers["Authorization"].startswith("AWS4-HMAC-SHA256 Credential=")
        q = url.query
        if method == "POST" and "uploads" in q:
            return FakeResponse(200, f"<R {NS}><UploadId>up1</UploadId></R>".encode())
        if method == "PUT":
            if q["partNumber"] == str(self.fail_part):
                return FakeResponse(500, b"<Error><Code>InternalError</Code></Error>")
            return FakeResponse(200, headers={"ETag": f'"etag{q["partNumber"]}"'})
        if method == "GET" and "list-type" in q:
            keys = "".join(f"<Contents><Key>{k}</Key></Contents>" for k in ["b", "a"])
            return FakeResponse(200, f"<L {NS}>{keys}</L>".encode())
        return FakeResponse(200)


async def _parts(*parts: bytes) -> AsyncIterator[bytes]:
    for p in parts:
        yield p


def _client(session: FakeSession) -> R2Client:
    return R2Client(
        session,  # type: ignore[arg-type]
        account_id="acct",
        access_key_id=AK,
        secret_access_key=SK,
        bucket="bucket",
    )


async def test_upload_multipart_flow() -> None:
    session = FakeSession()
    await _client(session).upload("backups/x.enc", _parts(b"1", b"2"))
    assert [m for m, _ in session.calls] == ["POST", "PUT", "PUT", "POST"]
    assert session.calls[0][1] == f"https://{HOST}/bucket/backups/x.enc?uploads="
    assert "partNumber=2&uploadId=up1" in session.calls[2][1]


async def test_upload_failure_aborts() -> None:
    session = FakeSession(fail_part=2)
    with pytest.raises(R2Error, match="InternalError"):
        await _client(session).upload("k", _parts(b"1", b"2"))
    assert session.calls[-1] == ("DELETE", f"https://{HOST}/bucket/k?uploadId=up1")


async def test_list_keys_sorted() -> None:
    assert await _client(FakeSession()).list_keys("") == ["a", "b"]
