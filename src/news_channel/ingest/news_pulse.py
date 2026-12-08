from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from news_channel.ingest.rank import rank_stories
from news_channel.ingest.seen_store import SeenStore
from news_channel.models import PulseStory

log = logging.getLogger(__name__)

NS = {"atom": "http://www.w3.org/2005/Atom", "dc": "http://purl.org/dc/elements/1.1/"}
MAX_RSS_BYTES = 2 * 1024 * 1024
_DISALLOWED_XML_DECL = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)


def _source_from_url(url: str) -> str:
    host = urlparse(url).netloc.lower()
    parts = [p for p in urlparse(url).path.split("/") if p]
    if host.endswith(("x.com", "twitter.com")) and parts and parts[0] not in {"i", "intent"}:
        return parts[0]
    return host or "News Pulse"


def _engagement(item: dict[str, Any]) -> float:
    e = item.get("engagement") or {}
    if isinstance(e, dict) and e:
        return float(
            e.get("likes", 0)
            + e.get("reposts", 0) * 2
            + e.get("replies", 0)
            + (e.get("views", 0) or 0) / 1000.0
        )
    rank = item.get("rank")
    if isinstance(rank, int):
        return float(max(0, 100 - rank))
    return 0.0


def _parse_item(item: dict[str, Any], *, default_topics: list[str] | None = None) -> PulseStory | None:
    story_id = str(item.get("id") or item.get("slug") or item.get("guid") or "").strip()
    source_url = str(item.get("source_url") or item.get("url") or item.get("link") or "").strip()
    if not story_id and not source_url:
        return None
    headline = str(
        item.get("headline") or item.get("title") or item.get("name") or "Untitled"
    ).strip()
    summary_parts = [
        str(item.get(key) or "").strip()
        for key in ("synopsis", "whyItMatters", "why_it_matters", "summary", "description")
    ]
    summary = " ".join(part for part in summary_parts if part)
    source_name = str(
        item.get("source_account")
        or item.get("source_name")
        or item.get("source")
        or (_source_from_url(source_url) if source_url else "News Pulse")
    ).strip()
    topics = [str(t).lower() for t in (item.get("topics") or default_topics or []) if t]
    pulse = str(item.get("pulse") or "").strip().lower()
    if pulse and pulse not in topics:
        topics.append(pulse)
    published_raw = (
        item.get("publishedAt")
        or item.get("published_at")
        or item.get("pubDate")
        or item.get("added_at")
    )
    published_at = None
    if published_raw:
        try:
            published_at = datetime.fromisoformat(str(published_raw))
        except ValueError:
            published_at = None
    return PulseStory(
        id=story_id or source_url,
        headline=headline,
        summary=summary,
        source_name=source_name,
        source_url=source_url,
        topics=topics,
        published_at=published_at,
        engagement_score=_engagement(item),
        raw=item,
    )


def _parse_envelope(data: dict[str, Any], *, topic: str | None = None) -> list[PulseStory]:
    items = data.get("items")
    if items is None and isinstance(data.get("stories"), list):
        items = data["stories"]
    if not isinstance(items, list):
        return []
    default_topics = [topic] if topic else None
    out: list[PulseStory] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        story = _parse_item(item, default_topics=default_topics)
        if story:
            out.append(story)
    return out


def _parse_rss(xml_text: str, *, topic: str | None = None) -> list[PulseStory]:
    if len(xml_text.encode("utf-8")) > MAX_RSS_BYTES:
        raise ValueError(f"RSS feed exceeds maximum size of {MAX_RSS_BYTES} bytes")
    if _DISALLOWED_XML_DECL.search(xml_text):
        raise ValueError("RSS feed must not contain DOCTYPE or ENTITY declarations")
    root = ET.fromstring(xml_text)
    channel = root.find("channel")
    if channel is None:
        channel = root
    out: list[PulseStory] = []
    for item in channel.findall("item"):
        guid = (item.findtext("guid") or item.findtext("link") or "").strip()
        link = (item.findtext("link") or guid).strip()
        title = (item.findtext("title") or "").strip()
        desc = (item.findtext("description") or "").strip()
        pub = item.findtext("pubDate")
        published_at = None
        if pub:
            try:
                published_at = parsedate_to_datetime(pub)
            except (TypeError, ValueError):
                published_at = None
        source_name = (item.findtext("dc:source", namespaces=NS) or "Unknown").strip()
        out.append(
            PulseStory(
                id=guid or link,
                headline=title,
                summary=desc,
                source_name=source_name,
                source_url=link,
                topics=[topic] if topic else [],
                published_at=published_at,
                engagement_score=0.0,
                raw={"rss": True},
            )
        )
    return out


class NewsPulseClient:
    """News Pulse JSON API with RSS fallback (see docs_url in config)."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        self.base = cfg["base_url"].rstrip("/")
        self.timeout = float(cfg.get("request_timeout_sec", 30))
        self.prefer_json = bool(cfg.get("prefer_json", True))

    def _url(self, path: str) -> str:
        if path.startswith("http"):
            return path
        return urljoin(self.base + "/", path.lstrip("/"))

    def fetch_json(self, path: str) -> dict[str, Any] | None:
        url = self._url(path)
        try:
            with httpx.Client(timeout=self.timeout, follow_redirects=True) as client:
                r = client.get(url, headers={"Accept": "application/json"})
                if r.status_code != 200:
                    log.warning("News Pulse JSON %s -> %s", url, r.status_code)
                    return None
                data = r.json()
                return data if isinstance(data, dict) else None
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("News Pulse JSON fetch failed %s: %s", url, exc)
            return None

    def fetch_text(self, path: str) -> str | None:
        url = self._url(path)
        try:
            with httpx.Client(timeout=self.timeout, follow_redirects=True) as client:
                r = client.get(url)
                if r.status_code != 200:
                    return None
                return r.text
        except httpx.HTTPError as exc:
            log.warning("News Pulse text fetch failed %s: %s", url, exc)
            return None

    def discover_feed_path(self) -> str:
        index = self.fetch_json(self.cfg.get("index_path", "/api/v1/index.json"))
        if index:
            endpoints = index.get("endpoints") or {}
            if isinstance(endpoints, dict):
                feed = endpoints.get("latest") or endpoints.get("feed") or endpoints.get("stories")
                if isinstance(feed, str) and feed:
                    return feed
            if isinstance(endpoints, list):
                for ep in endpoints:
                    if not isinstance(ep, dict):
                        continue
                    path = str(ep.get("url") or ep.get("path") or "")
                    if path.endswith("latest.json"):
                        return path
        return self.cfg.get("latest_path") or self.cfg.get("feed_path") or "/api/v1/latest.json"

    def fetch_all_stories(self, topics: list[str]) -> list[PulseStory]:
        collected: list[PulseStory] = []
        allowed = {t.lower() for t in topics}

        if self.prefer_json:
            feed = self.fetch_json(self.discover_feed_path())
            if feed:
                collected.extend(_parse_envelope(feed))
            if allowed:
                collected = [s for s in collected if allowed.intersection(s.topics)]

        if not collected:
            log.info("JSON empty or unavailable; falling back to RSS")
            rss_paths = [self.cfg.get("combined_rss_path", "/feeds/all.xml")]
            rss_paths.extend(
                self.cfg.get("topic_rss_path", "/feeds/{slug}.xml").format(slug=s) for s in topics
            )
            for path in rss_paths:
                topic = None
                name = path.rstrip("/").split("/")[-1]
                if name.endswith(".xml") and name != "all.xml":
                    topic = name[: -len(".xml")]
                xml = self.fetch_text(path)
                if xml:
                    collected.extend(_parse_rss(xml, topic=topic))

        return collected


def fetch_unseen_stories(
    cfg: dict[str, Any],
    seen: SeenStore,
) -> list[PulseStory]:
    """Every fresh story in the latest edition, uncapped. The wheel assigns rooms."""
    pulse_cfg = cfg.get("news_pulse", {})
    client = NewsPulseClient(pulse_cfg)
    raw = client.fetch_all_stories([])
    fresh = [s for s in raw if not seen.is_seen(s.dedupe_key)]
    log.info("Ingest wheel: %d raw, %d fresh", len(raw), len(fresh))
    return fresh


def fetch_ranked_stories(
    cfg: dict[str, Any],
    seen: SeenStore,
) -> list[PulseStory]:
    ingest = cfg.get("ingest", {})
    pulse_cfg = cfg.get("news_pulse", {})
    client = NewsPulseClient(pulse_cfg)
    raw = client.fetch_all_stories(list(ingest.get("topics") or []))

    fresh = [s for s in raw if not seen.is_seen(s.dedupe_key)]
    ranked = rank_stories(
        fresh,
        limit_min=int(ingest.get("story_count_min", 5)),
        limit_max=int(ingest.get("story_count_max", 8)),
    )
    log.info("Ingest: %d raw, %d fresh, %d ranked", len(raw), len(fresh), len(ranked))
    return ranked