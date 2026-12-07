from __future__ import annotations

import copy
import mimetypes
import time
from pathlib import Path

import httpx


class PublishError(RuntimeError):
    pass


class CloudflarePublisher:
    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 120,
    ):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.transport = transport
        self.timeout = timeout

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
                    raise PublishError(f"Cloudflare {method} {path}: {response.status_code}")
                last = PublishError(f"Cloudflare {method} {path}: {response.status_code}")
            except httpx.HTTPError as error:
                last = error
            if attempt < 2:
                time.sleep(0.5 * (2**attempt))
        raise PublishError(str(last or "Cloudflare publish failed"))

    def publish(self, bundle: dict, generation: str) -> dict:
        remote = copy.deepcopy(bundle)
        replacements = {}
        for media_url, local_path in bundle["media"].items():
            path = Path(local_path)
            if not path.is_file():
                raise PublishError(f"missing edition media: {path}")
            filename = Path(media_url).name
            key = f"editions/{generation}/{filename}"
            content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            response = self._request(
                "PUT",
                f"/api/media/{key}",
                content=path.read_bytes(),
                headers={"Content-Type": content_type},
            )
            public_url = response.json()["url"]
            head = self._request("HEAD", public_url[len(self.base_url) :])
            if head.status_code != 200:
                raise PublishError(f"public verification failed: {public_url}")
            replacements[media_url] = public_url
        for timeline in remote["channels"].values():
            for beat in timeline["beats"]:
                beat["audio"] = replacements[beat["audio"]]
                beat["image"] = replacements[beat["image"]]
        self._request(
            "POST",
            "/api/publish",
            json={
                "generation": generation,
                "default": "en",
                "channels": remote["channels"],
            },
        )
        return remote
