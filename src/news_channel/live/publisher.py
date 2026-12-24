from __future__ import annotations

import copy
import hashlib
import mimetypes
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .editions import Edition


class PublishError(RuntimeError):
    pass


class PublishRejected(PublishError):
    """The coordinator will never accept this edition (stale, invalid or reused ID)."""


def _error_detail(response: httpx.Response) -> str:
    try:
        return str(response.json().get("error") or "")[:200]
    except (ValueError, AttributeError):
        return ""


def _is_permanent(status: int, detail: str) -> bool:
    """Only verdicts on the edition itself; an occupied pending slot stays retryable."""
    if status == 400:
        return bool(detail)
    return status == 409 and detail.startswith(
        ("stale edition", "generation ID was already used")
    )


def media_type(name: str) -> str:
    lower = name.lower()
    # Python guesses audio/mp4a-latm for .m4a and may omit .webp; browsers expect standard types.
    if lower.endswith(".m4a"):
        return "audio/mp4"
    if lower.endswith(".mp4"):
        return "video/mp4"
    if lower.endswith(".webp"):
        return "image/webp"
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


class CloudflarePublisher:
    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 120,
        upload_workers: int = 8,
    ):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.transport = transport
        self.timeout = timeout
        self.upload_workers = max(1, int(upload_workers))

    def _client(self):
        return httpx.Client(transport=self.transport, timeout=self.timeout)

    def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        headers = {**kwargs.pop("headers", {}), "Authorization": f"Bearer {self.token}"}
        last = None
        for attempt in range(3):
            try:
                with self._client() as client:
                    response = client.request(
                        method, self.base_url + path, headers=headers, **kwargs
                    )
                if response.status_code < 400:
                    return response
                if response.status_code < 500:
                    detail = _error_detail(response)
                    message = f"Cloudflare {method} {path}: {response.status_code} {detail}".strip()
                    if path == "/api/publish" and _is_permanent(response.status_code, detail):
                        raise PublishRejected(message)
                    raise PublishError(message)
                last = PublishError(f"Cloudflare {method} {path}: {response.status_code}")
            except httpx.HTTPError as error:
                last = error
            if attempt < 2:
                time.sleep(0.5 * (2**attempt))
        raise PublishError(str(last or "Cloudflare publish failed"))

    def _verify(self, public_url: str, expected_size: int) -> None:
        remote = urlsplit(public_url)
        base = urlsplit(self.base_url)
        if (remote.scheme, remote.netloc) != (base.scheme, base.netloc):
            raise PublishError("publisher returned an unexpected media origin")
        actual_size = -1
        for attempt in range(3):
            response = self._request(
                "HEAD",
                remote.path,
                params={"verify": time.time_ns()},
            )
            try:
                actual_size = int(response.headers.get("Content-Length", ""))
            except ValueError:
                actual_size = -1
            if actual_size < 0:
                ranged = self._request(
                    "GET",
                    remote.path,
                    headers={"Range": "bytes=0-0"},
                    params={"verify": time.time_ns()},
                )
                content_range = ranged.headers.get("Content-Range", "")
                total = content_range.rsplit("/", 1)[-1]
                if total.isdigit():
                    actual_size = int(total)
            if response.status_code == 200 and actual_size == expected_size:
                return
            if attempt < 2:
                time.sleep(0.5 * (2**attempt))
        raise PublishError(
            f"public verification failed: {public_url}; expected {expected_size} bytes, "
            f"received {actual_size}"
        )

    def _upload(self, key: str, content: bytes, content_type: str) -> dict:
        digest = hashlib.sha256(content).hexdigest()
        response = self._request(
            "PUT",
            f"/api/media/{key}",
            content=content,
            headers={"Content-Type": content_type, "X-Content-SHA256": digest},
        )
        public_url = response.json()["url"]
        self._verify(public_url, len(content))
        return {
            "url": public_url,
            "key": key,
            "bytes": len(content),
            "sha256": digest,
        }

    def channel_status(self) -> dict:
        response = self._request("GET", "/api/channel", params={"view": "status"})
        return response.json()

    def publish(self, bundle: dict, generation: str, *, edition: Edition | None = None) -> dict:
        remote = copy.deepcopy(bundle)
        replacements = {}
        assets = []
        items: list[tuple[str, str, Path, str]] = []
        for media_url, local_path in bundle["media"].items():
            path = Path(local_path)
            if not path.is_file():
                raise PublishError(f"missing edition media: {path}")
            filename = Path(media_url).name
            key = f"editions/{generation}/{filename}"
            items.append((media_url, key, path, media_type(path.name)))

        def _upload_item(item: tuple[str, str, Path, str]) -> tuple[str, dict]:
            media_url, key, path, content_type = item
            return media_url, self._upload(key, path.read_bytes(), content_type)

        workers = 1 if self.transport is not None else min(self.upload_workers, max(1, len(items)))
        if workers > 1 and len(items) > 1:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                results = list(pool.map(_upload_item, items))
        else:
            results = [_upload_item(item) for item in items]

        for media_url, uploaded in results:
            replacements[media_url] = uploaded["url"]
            assets.append(uploaded)
        for timeline in remote["channels"].values():
            for beat in timeline["beats"]:
                beat["audio"] = replacements[beat["audio"]]
                beat["image"] = replacements[beat["image"]]
                if beat.get("video"):
                    beat["video"] = replacements[beat["video"]]

        descriptor = {
            "generation": generation,
            "default": remote.get("default", "en"),
            "channels": remote["channels"],
            "assets": assets,
        }
        for key in ("editionAt", "pulse", "room"):
            if remote.get(key) is not None:
                descriptor[key] = remote[key]
        if edition is not None:
            root = Path(bundle["artifact_path"])
            documents = {}
            for name in ("edition.json", "source.json", "source-notes.json"):
                path = root / name
                if not path.is_file():
                    raise PublishError(f"missing source document: {path}")
                documents[name] = self._upload(
                    f"editions/{generation}/{name}",
                    path.read_bytes(),
                    "application/json",
                )
            descriptor.update(
                {
                    "editionAt": (
                        edition.edition_at.isoformat() if edition.edition_at else None
                    ),
                    "pulse": edition.pulse,
                    "room": edition.room,
                    "editionDocument": documents["edition.json"]["url"],
                    "sourceSnapshot": documents["source.json"]["url"],
                    "sourceNotes": documents["source-notes.json"]["url"],
                }
            )
        self._request("POST", "/api/publish", json=descriptor)
        return remote
