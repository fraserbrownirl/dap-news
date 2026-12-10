from __future__ import annotations

import hashlib
import json
import logging
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx

from .types import Story

log = logging.getLogger(__name__)

# Cap RSS XML payloads and reject DTD/entity declarations before parsing.
MAX_RSS_BYTES = 2 * 1024 * 1024
_DISALLOWED_XML_DECL = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)


def _parse_rss_xml(text: str) -> ET.Element:
    if len(text.encode("utf-8")) > MAX_RSS_BYTES:
        raise ValueError(f"RSS feed exceeds maximum size of {MAX_RSS_BYTES} bytes")
    if _DISALLOWED_XML_DECL.search(text):
        raise ValueError("RSS feed must not contain DOCTYPE or ENTITY declarations")
    return ET.fromstring(text)


DEFAULT_ROOMS = {
    "top-20": "desk",
    "pr-comms": "desk",
    "ai-community": "technology",
    "ai-companies": "technology",
    "ai-industry": "technology",
    "ai-influencers": "technology",
    "ai-organizations": "technology",
    "creative-ai": "technology",
    "developer-designer": "technology",
    "general-tech": "technology",
    "robotics": "technology",
    "spatial-computing": "technology",
    "x-spacex-insiders": "technology",
    "world-news": "world",
    "crypto-web3": "markets",
    "investor": "markets",
    "tesla-ev": "markets",
    "cybersecurity": "security",
    "brain-neuroscience": "planet",
    "quantum-computing": "planet",
    "weather-climate": "planet",
}


def parse_time(value) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        try:
            parsed = parsedate_to_datetime(str(value))
        except (TypeError, ValueError):
            return None
    return parsed.replace(tzinfo=parsed.tzinfo or UTC).astimezone(UTC)


def canonical_id(pulse: str, guid: str) -> str:
    return hashlib.sha256(f"{pulse}\n{guid}".encode()).hexdigest()[:16]


@dataclass(frozen=True)
class Edition:
    id: str
    pulse: str
    room: str
    edition_at: datetime | None
    items: tuple[Story, ...]
    raw: dict

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "pulse": self.pulse,
            "room": self.room,
            "editionAt": self.edition_at.isoformat() if self.edition_at else None,
            "items": [
                {
                    "id": item.id,
                    "title": item.title,
                    "synopsis": item.synopsis,
                    "whyItMatters": item.why_it_matters,
                    "url": item.url,
                    "pulse": item.pulse,
                    "room": item.room,
                    **({"also": list(item.also)} if item.also else {}),
                    **({"publishedAt": item.published_at} if item.published_at else {}),
                }
                for item in self.items
            ],
            "raw": self.raw,
        }


def room_mapping(config: dict | None = None) -> dict[str, str]:
    rooms = (config or {}).get("rooms")
    if rooms:
        return {
            str(pulse): str(room["id"])
            for room in rooms
            for pulse in room.get("pulses") or []
        }
    return dict(DEFAULT_ROOMS)


def make_edition(
    pulse: str,
    edition_at: datetime | None,
    rows: list[dict],
    rooms: dict[str, str],
    *,
    raw: dict | None = None,
) -> Edition | None:
    if pulse not in rooms or not rows:
        return None
    ordered = list(rows)
    ranks = [row.get("rank") for row in ordered]
    if all(isinstance(rank, int) for rank in ranks) and len(set(ranks)) == len(ranks):
        ordered.sort(key=lambda row: row["rank"])
    room = rooms[pulse]
    items = []
    for row in ordered:
        guid = str(row.get("guid") or row.get("id") or row.get("url") or "").strip()
        title = str(row.get("title") or row.get("headline") or "").strip()
        url = str(row.get("url") or row.get("link") or "").strip()
        if not guid or not title or not url:
            raise ValueError(f"{pulse}: every edition item needs id, title, and url")
        synopsis = str(row.get("synopsis") or row.get("description") or title).strip()
        raw_also = row.get("also") or ()
        also = tuple(str(u).strip() for u in raw_also if isinstance(u, str) and u.strip())
        items.append(
            Story(
                id=str(row.get("id") or canonical_id(pulse, guid)),
                title=title,
                synopsis=synopsis,
                why_it_matters=str(row.get("whyItMatters") or ""),
                url=url,
                pulse=pulse,
                room=room,
                also=also,
                published_at=str(row.get("publishedAt") or row.get("published_at") or ""),
            )
        )
    identity = json.dumps(
        [pulse, edition_at.isoformat() if edition_at else None, [item.id for item in items]],
        ensure_ascii=False,
    )
    edition_id = hashlib.sha256(identity.encode()).hexdigest()[:20]
    return Edition(
        id=edition_id,
        pulse=pulse,
        room=room,
        edition_at=edition_at,
        items=tuple(items),
        raw=raw or {"items": rows},
    )


def parse_latest(
    data: dict, catalog: dict | None = None, config: dict | None = None
) -> list[Edition]:
    rooms = room_mapping(config)
    catalog_times = {
        row.get("slug"): parse_time(row.get("lastEditionAt"))
        for row in (catalog or {}).get("pulses") or []
    }
    groups: dict[tuple[str, str], list[dict]] = {}
    times: dict[tuple[str, str], datetime | None] = {}
    for row in data.get("items") or []:
        pulse = str(row.get("pulse") or "")
        moment = parse_time(row.get("editionAt")) or catalog_times.get(pulse)
        key = (pulse, moment.isoformat() if moment else "")
        groups.setdefault(key, []).append(row)
        times[key] = moment
    editions = []
    for (pulse, _moment), rows in groups.items():
        edition = make_edition(
            pulse,
            times[(pulse, _moment)],
            rows,
            rooms,
            raw={"snapshot": data, "items": rows},
        )
        if edition:
            editions.append(edition)
    return editions


def parse_topic_rss(text: str, pulse: str, config: dict | None = None) -> Edition | None:
    root = _parse_rss_xml(text)
    channel = root.find("channel") or root
    rows = []
    for rank, item in enumerate(channel.findall("item"), 1):
        guid = (item.findtext("guid") or item.findtext("link") or "").strip()
        rows.append(
            {
                "id": canonical_id(pulse, guid),
                "guid": guid,
                "title": item.findtext("title") or "",
                "description": item.findtext("description") or "",
                "url": item.findtext("link") or guid,
                "publishedAt": item.findtext("pubDate"),
                "rank": rank,
            }
        )
    moment = parse_time(channel.findtext("lastBuildDate")) or parse_time(
        channel.findtext("pubDate")
    )
    if moment is None:
        moments = [parse_time(row["publishedAt"]) for row in rows]
        moments = [value for value in moments if value]
        moment = max(moments) if moments else None
    return make_edition(pulse, moment, rows, room_mapping(config), raw={"rss": text, "items": rows})


def save_edition(edition: Edition, path: str | Path) -> None:
    Path(path).write_text(json.dumps(edition.to_dict(), indent=2), encoding="utf-8")


def write_source_documents(edition: Edition, directory: str | Path) -> None:
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    index = edition.raw.get("index") or {}
    notes = {
        "pulse": edition.pulse,
        "editionAt": edition.edition_at.isoformat() if edition.edition_at else None,
        "retrievedAt": edition.raw.get("retrievedAt"),
        "license": index.get("license"),
        "source": index.get("siteUrl"),
    }
    (root / "edition.json").write_text(
        json.dumps(edition.to_dict(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (root / "source.json").write_text(
        json.dumps(edition.raw, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (root / "source-notes.json").write_text(
        json.dumps(notes, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def load_edition(path: str | Path) -> Edition:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    rooms = room_mapping()
    rooms[data["pulse"]] = data["room"]
    edition = make_edition(
        data["pulse"],
        parse_time(data.get("editionAt")),
        data["items"],
        rooms,
        raw=data.get("raw") or data,
    )
    if data.get("id") and edition and data["id"] != edition.id:
        raise ValueError("saved edition identity does not match its ordered content")
    if not edition:
        raise ValueError("saved edition has no items")
    return edition


def fetch_editions(config: dict) -> list[Edition]:
    pulse = config.get("news_pulse") or {}
    base = pulse["base_url"].rstrip("/")
    timeout = float(pulse.get("request_timeout_sec") or 30)
    with httpx.Client(timeout=timeout, follow_redirects=True) as client:
        index_response = client.get(base + str(pulse.get("index_path") or "/api/v1/index.json"))
        index_response.raise_for_status()
        index = index_response.json()
        if not isinstance(index.get("license"), str) or not index["license"].strip():
            raise ValueError("News Pulse index is missing its exact license wording")
        retrieved_at = datetime.now(UTC).isoformat()
        try:
            latest_response = client.get(base + "/api/v1/latest.json")
            latest_response.raise_for_status()
            try:
                catalog_response = client.get(base + "/api/v1/pulses.json")
                catalog = catalog_response.json() if catalog_response.status_code == 200 else {}
            except (httpx.HTTPError, ValueError, TypeError) as error:
                log.warning("News Pulse catalog unavailable; using edition timestamps: %s", error)
                catalog = {}
            editions = parse_latest(latest_response.json(), catalog, config)
        except (httpx.HTTPError, ValueError, TypeError) as error:
            log.warning("News Pulse latest JSON unavailable; using topic RSS: %s", error)
            editions = []
        found = {edition.pulse for edition in editions}
        for slug in room_mapping(config):
            if slug in found:
                continue
            try:
                response = client.get(base + f"/feeds/{slug}.xml")
                if response.status_code == 200:
                    edition = parse_topic_rss(response.text, slug, config)
                    if edition:
                        editions.append(edition)
            except (httpx.HTTPError, ValueError, TypeError, ET.ParseError) as error:
                log.warning("News Pulse RSS fallback failed for %s: %s", slug, error)
        return [
            replace(
                edition,
                raw={**edition.raw, "index": index, "retrievedAt": retrieved_at},
            )
            for edition in editions
        ]
