from __future__ import annotations

import hashlib
import hmac
import os
import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

import httpx


class R2Error(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"R2 PUT -> {status}: {detail[:200]}")
        self.status = status


def _sign(
    *,
    secret: str,
    access_key: str,
    region: str,
    service: str,
    amz_date: str,
    canonical_uri: str,
    headers: dict[str, str],
    payload_hash: str,
) -> str:
    signed = sorted(headers)
    canonical_headers = "".join(f"{name}:{headers[name].strip()}\n" for name in signed)
    signed_headers = ";".join(signed)
    canonical_request = "\n".join(
        ["PUT", canonical_uri, "", canonical_headers, signed_headers, payload_hash]
    )
    datestamp = amz_date[:8]
    scope = f"{datestamp}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            scope,
            hashlib.sha256(canonical_request.encode()).hexdigest(),
        ]
    )
    key = ("AWS4" + secret).encode()
    for part in (datestamp, region, service, "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, string_to_sign.encode(), hashlib.sha256).hexdigest()
    return (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )


class R2Store:
    """Path-style PUT to Cloudflare R2. Segments are immutable bytes."""

    def __init__(
        self,
        *,
        account_id: str,
        access_key: str,
        secret_key: str,
        bucket: str,
        public_base: str,
        transport: httpx.BaseTransport | None = None,
        sleeper: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._account_id = account_id
        self._access_key = access_key
        self._secret_key = secret_key
        self._bucket = bucket
        self._public_base = public_base.rstrip("/")
        self._transport = transport
        self._sleeper = sleeper
        self._now = now or (lambda: datetime.now(timezone.utc))

    def put(self, key: str, body: bytes, content_type: str) -> str:
        host = f"{self._account_id}.r2.cloudflarestorage.com"
        canonical_uri = "/" + "/".join(quote(part, safe="") for part in [self._bucket, *key.split("/")])
        url = f"https://{host}{canonical_uri}"
        payload_hash = hashlib.sha256(body).hexdigest()
        last: Exception | None = None
        for attempt in range(1, 4):
            amz_date = self._now().strftime("%Y%m%dT%H%M%SZ")
            signed = {
                "cache-control": "public, max-age=31536000, immutable",
                "content-type": content_type,
                "host": host,
                "x-amz-acl": "public-read",
                "x-amz-content-sha256": payload_hash,
                "x-amz-date": amz_date,
            }
            authorization = _sign(
                secret=self._secret_key,
                access_key=self._access_key,
                region="auto",
                service="s3",
                amz_date=amz_date,
                canonical_uri=canonical_uri,
                headers=signed,
                payload_hash=payload_hash,
            )
            headers = {**signed, "authorization": authorization}
            try:
                with httpx.Client(transport=self._transport, timeout=60.0) as client:
                    response = client.put(url, content=body, headers=headers)
            except httpx.HTTPError as exc:
                last = exc
            else:
                if response.status_code < 300:
                    return f"{self._public_base}/{key}"
                detail = response.text[:200]
                err = R2Error(response.status_code, detail)
                if 400 <= response.status_code < 500:
                    raise err
                last = err
            if attempt < 3:
                self._sleeper(0.5 * 2 ** (attempt - 1))
        raise last or R2Error(0, "failed")


def r2_from_config(
    cfg: dict[str, Any],
    *,
    transport: httpx.BaseTransport | None = None,
    sleeper: Callable[[float], None] = time.sleep,
) -> R2Store | None:
    media = (cfg.get("media") or {}).get("r2") or {}
    account = str(media.get("account_id") or "").strip()
    bucket = str(media.get("bucket") or "").strip()
    public_base = str(media.get("public_base") or "").strip()
    access = os.environ.get(str(media.get("access_key_env") or "R2_ACCESS_KEY_ID"), "")
    secret = os.environ.get(str(media.get("secret_key_env") or "R2_SECRET_ACCESS_KEY"), "")
    if not all((account, bucket, public_base, access, secret)):
        return None
    return R2Store(
        account_id=account,
        access_key=access,
        secret_key=secret,
        bucket=bucket,
        public_base=public_base,
        transport=transport,
        sleeper=sleeper,
    )
