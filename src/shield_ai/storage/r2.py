"""Cloudflare R2 的最小 S3 client（只有備份用得到的操作）。

不用 boto3：botocore 安裝後超過 20 MB，主機的磁碟預算只剩約 17 MB（docs/09-deployment.md §4）。
這裡用已經是相依的 aiohttp 加上自己實作的 AWS Signature V4。簽章的正確性有單元測試
和 botocore 的結果比對（botocore 只在 dev 相依）。
"""

import hashlib
import hmac
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime
from urllib.parse import quote

import aiohttp
from yarl import URL

_REGION = "auto"
_SERVICE = "s3"
_EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
_S3_NS = "{http://s3.amazonaws.com/doc/2006-03-01/}"


def _q(value: str) -> str:
    return quote(value, safe="-_.~")


def canonical_query(params: Mapping[str, str]) -> str:
    return "&".join(f"{_q(k)}={_q(v)}" for k, v in sorted(params.items()))


def sign(
    *,
    method: str,
    host: str,
    path: str,
    query: str,
    payload_sha256: str,
    access_key_id: str,
    secret_access_key: str,
    now: datetime,
) -> dict[str, str]:
    """AWS Signature V4（S3）。回傳要加在請求上的 header。

    `path` 必須已經 URI 編碼，`query` 必須是 `canonical_query()` 的結果，
    實際送出的 URL 也要用同樣的字串，簽章才會對得上。
    """
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date = amz_date[:8]
    headers = {"host": host, "x-amz-content-sha256": payload_sha256, "x-amz-date": amz_date}
    signed_headers = ";".join(sorted(headers))
    canonical_headers = "".join(f"{k}:{headers[k]}\n" for k in sorted(headers))
    canonical_request = "\n".join(
        [method, path, query, canonical_headers, signed_headers, payload_sha256]
    )
    scope = f"{date}/{_REGION}/{_SERVICE}/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            scope,
            hashlib.sha256(canonical_request.encode()).hexdigest(),
        ]
    )
    key = f"AWS4{secret_access_key}".encode()
    for part in (date, _REGION, _SERVICE, "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, string_to_sign.encode(), hashlib.sha256).hexdigest()
    return {
        "x-amz-content-sha256": payload_sha256,
        "x-amz-date": amz_date,
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={access_key_id}/{scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        ),
    }


class R2Error(Exception):
    pass


class R2Client:
    """實作 `storage.backup.ObjectStore`。"""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        account_id: str,
        access_key_id: str,
        secret_access_key: str,
        bucket: str,
    ) -> None:
        self._session = session
        self._host = f"{account_id}.r2.cloudflarestorage.com"
        self._access_key_id = access_key_id
        self._secret_access_key = secret_access_key
        self._bucket = bucket

    async def _request(
        self,
        method: str,
        key: str = "",
        params: Mapping[str, str] | None = None,
        body: bytes = b"",
    ) -> tuple[bytes, Mapping[str, str]]:
        path = "/" + quote(self._bucket, safe="") + ("/" + quote(key, safe="/-_.~") if key else "")
        query = canonical_query(params or {})
        headers = sign(
            method=method,
            host=self._host,
            path=path,
            query=query,
            payload_sha256=hashlib.sha256(body).hexdigest() if body else _EMPTY_SHA256,
            access_key_id=self._access_key_id,
            secret_access_key=self._secret_access_key,
            now=datetime.now(UTC),
        )
        url = URL(f"https://{self._host}{path}" + (f"?{query}" if query else ""), encoded=True)
        async with self._session.request(method, url, headers=headers, data=body) as resp:
            data = await resp.read()
            if resp.status >= 300:
                # 只記狀態碼與 R2 的錯誤代碼，不含請求內容
                raise R2Error(
                    f"{method} {key or '(bucket)'} 失敗：HTTP {resp.status} {_code(data)}"
                )
            return data, resp.headers

    async def upload(self, key: str, parts: AsyncIterator[bytes]) -> None:
        """分段上傳；中途失敗會取消這次上傳，不在 R2 留下未完成的分段。"""
        data, _ = await self._request("POST", key, {"uploads": ""})
        upload_id = _find(data, "UploadId")
        etags: list[str] = []
        try:
            async for part in parts:
                params = {"partNumber": str(len(etags) + 1), "uploadId": upload_id}
                _, headers = await self._request("PUT", key, params, part)
                etags.append(headers["ETag"])
            body = "".join(
                f"<Part><PartNumber>{i}</PartNumber><ETag>{etag}</ETag></Part>"
                for i, etag in enumerate(etags, 1)
            )
            xml = f"<CompleteMultipartUpload>{body}</CompleteMultipartUpload>".encode()
            await self._request("POST", key, {"uploadId": upload_id}, xml)
        except BaseException:
            await self._request("DELETE", key, {"uploadId": upload_id})
            raise

    async def list_keys(self, prefix: str) -> list[str]:
        data, _ = await self._request("GET", params={"list-type": "2", "prefix": prefix})
        root = ET.fromstring(data)
        return sorted(el.text or "" for el in root.iter(f"{_S3_NS}Key"))

    async def delete(self, key: str) -> None:
        await self._request("DELETE", key)

    async def download(self, key: str) -> bytes:
        data, _ = await self._request("GET", key)
        return data


def _find(xml: bytes, tag: str) -> str:
    el = ET.fromstring(xml).find(f"{_S3_NS}{tag}")
    if el is None or not el.text:
        raise R2Error(f"R2 回應缺少 {tag}")
    return el.text


def _code(xml: bytes) -> str:
    try:
        el = ET.fromstring(xml).find("Code")
    except ET.ParseError:
        return ""
    return el.text or "" if el is not None else ""
