from __future__ import annotations

from pathlib import Path

import httpx

from news_channel.distribute.records import Channel, Receipt, SubmitJob
from news_channel.media.settle import mp4_for_post

# Upload-Post video upload. Field names and the success body are from
# https://docs.upload-post.com/api/upload-video
# Daily caps are rolling 24h per connected account:
# https://docs.upload-post.com/guides/limit-of-uploads
DEFAULT_UPLOAD_POST_BASE = "https://api.upload-post.com"
YOUTUBE_TITLE_MAX = 100
TIKTOK_CAPTION_MAX = 2200
EXTERNAL_ID_MAX = 255

DAILY_CAP = "daily_cap"
MONTHLY_LIMIT = "monthly_limit"
RATE_LIMIT = "rate_limit"


class PosterError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def post_text(headline: str, caption: str, source_url: str) -> str:
    text = (headline or caption).strip()
    if source_url and source_url not in text:
        text = f"{text}\n{source_url}".strip()
    return text


def upload_form(job: SubmitJob) -> dict[str, str]:
    """Multipart fields for one platform. One channel per request, so caps stay separate."""
    text = post_text(job.headline, job.caption, job.source_url)
    title = (job.headline or job.caption or "Alice's News").strip()
    fields = {
        "user": job.profile,
        "platform[]": job.platform,
        "is_ai_generated": "true",
        "external_id": f"{job.channel_id}:{job.clip_id}"[:EXTERNAL_ID_MAX],
    }
    if job.platform == "youtube":
        short = title[:YOUTUBE_TITLE_MAX]
        fields["title"] = short
        fields["youtube_title"] = short
        fields["description"] = text
    elif job.platform == "tiktok":
        caption = text[:TIKTOK_CAPTION_MAX]
        fields["title"] = caption
        fields["tiktok_title"] = caption
        fields["disable_inbox_fallback"] = "true"
    elif job.platform == "linkedin":
        fields["title"] = title
        fields["linkedin_description"] = text
    elif job.platform == "x":
        fields["title"] = text
    else:
        fields["title"] = title
        fields["description"] = text
    return fields


def parse_upload_response(status_code: int, body: dict) -> Receipt:
    """Parse a body shaped like the documented upload responses."""
    if not isinstance(body, dict):
        raise PosterError("bad_response")
    if status_code == 429:
        message = str(body.get("message") or "")
        lowered = message.lower()
        if "monthly" in lowered:
            raise PosterError(MONTHLY_LIMIT)
        if body.get("used_last_24h") is not None or "daily posting cap" in lowered:
            raise PosterError(DAILY_CAP)
        raise PosterError(RATE_LIMIT)
    if status_code >= 400 or body.get("success") is False:
        code = body.get("error_code") or body.get("message") or body.get("error") or status_code
        raise PosterError(str(code)[:200])
    results = body.get("results")
    if isinstance(results, dict) and results:
        for row in results.values():
            if not isinstance(row, dict):
                continue
            if row.get("fallback_to_inbox"):
                raise PosterError("fallback_to_inbox")
            if row.get("skipped") or row.get("success") is False:
                code = (
                    row.get("error_code")
                    or row.get("skip_reason")
                    or row.get("error")
                    or "platform_failed"
                )
                raise PosterError(str(code)[:200])
            external = row.get("url") or row.get("post_id") or row.get("publish_id") or ""
            return Receipt(ok=True, external_id=str(external))
    external = body.get("request_id") or body.get("job_id") or ""
    return Receipt(ok=True, external_id=str(external), detail="accepted")


class RecordingPoster:
    """Accepts every job. Tests use this to prove the ledger without a network."""

    def __init__(self, fail_ids: set[str] | None = None, fail_code: str = "failed") -> None:
        self.fail_ids = fail_ids or set()
        self.fail_code = fail_code
        self.sent: list[SubmitJob] = []

    def submit(self, job: SubmitJob) -> Receipt:
        if job.clip_id in self.fail_ids:
            raise PosterError(self.fail_code)
        self.sent.append(job)
        return Receipt(ok=True, external_id="recorded")


class UploadPostPoster:
    def __init__(
        self,
        api_key: str,
        profile: str,
        base_url: str = DEFAULT_UPLOAD_POST_BASE,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 120.0,
    ) -> None:
        self.api_key = api_key
        self.profile = profile
        self.base_url = base_url.rstrip("/")
        self._transport = transport
        self._timeout = timeout

    def block_reason(self, channel: Channel, cfg: dict) -> str:
        del cfg
        if not self.api_key:
            return "missing_api_key"
        if not (channel.profile or self.profile):
            return "missing_profile"
        return ""

    def submit(self, job: SubmitJob) -> Receipt:
        url = f"{self.base_url}/api/upload"
        headers = {
            "Authorization": f"Apikey {self.api_key}",
            "Idempotency-Key": f"{job.channel_id}:{job.clip_id}"[:EXTERNAL_ID_MAX],
        }
        try:
            mp4, cleanup = mp4_for_post(job.path)
        except OSError as exc:
            raise PosterError("missing_file") from exc
        except Exception as exc:
            raise PosterError("remux") from exc
        try:
            video = mp4.read_bytes()
        except OSError as exc:
            cleanup()
            raise PosterError("missing_file") from exc
        name = Path(job.path).with_suffix(".mp4").name or mp4.name
        files = {"video": (name, video, "video/mp4")}
        cleanup()
        try:
            with httpx.Client(transport=self._transport, timeout=self._timeout) as client:
                response = client.post(
                    url,
                    headers=headers,
                    data=upload_form(job),
                    files=files,
                )
        except httpx.HTTPError as exc:
            raise PosterError("transport") from exc
        try:
            body = response.json()
        except ValueError as exc:
            raise PosterError("bad_response") from exc
        return parse_upload_response(response.status_code, body)
