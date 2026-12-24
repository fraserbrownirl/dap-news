"""Source resolution and deterministic sentence splitting for verbatim broadcasts.

Instead of asking an LLM to rewrite headlines into short paraphrases, this
module resolves each feed item into an ordered list of primary source entries
(the main post, any linked web page, and each URL listed in ``also`` in order)
and splits each source's own words into sentences.
"""

from __future__ import annotations

import hashlib
import html
import ipaddress
import logging
import re
import socket
import time
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urlparse

import httpx

from .types import Story

log = logging.getLogger(__name__)

MAX_SOURCE_BYTES = 2 * 1024 * 1024
# Script-heavy publisher pages run to several MB; reading stops at the cap.
MAX_PAGE_BYTES = 8 * 1024 * 1024
MAX_PAGE_SECONDS = 30.0
DEFAULT_MAX_PAGE_CHARS = 20_000
DEFAULT_FETCH_TIMEOUT = 15.0
USER_AGENT = "DAP.news/0.2 (+https://dap.news)"

_X_STATUS_RE = re.compile(
    r"^https?://(?:(?:www|mobile)\.)?(?:x|twitter)\.com/([^/]+)/status/(\d+)",
    re.IGNORECASE,
)
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_TCO_RE = re.compile(r"https?://t\.co/\w+", re.IGNORECASE)
_WS_RE = re.compile(r"[ \t]+")

# Abbreviations that should not trigger a sentence break on their trailing dot.
_ABBREVIATIONS = {
    "mr",
    "mrs",
    "ms",
    "dr",
    "prof",
    "sr",
    "jr",
    "st",
    "vs",
    "etc",
    "inc",
    "ltd",
    "corp",
    "co",
    "jan",
    "feb",
    "mar",
    "apr",
    "jun",
    "jul",
    "aug",
    "sep",
    "sept",
    "oct",
    "nov",
    "dec",
    "fig",
    "no",
    "vol",
    "u.s",
    "u.k",
    "e.g",
    "i.e",
    "a.m",
    "p.m",
}

_SKIP_TAGS = {
    "script",
    "style",
    "noscript",
    "svg",
    "nav",
    "header",
    "footer",
    "aside",
    "form",
    "button",
    "iframe",
    "template",
    "dialog",
    "menu",
    "select",
    "option",
    "figcaption",
}
_VOID_TAGS = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}
_JUNK_ATTR_RE = re.compile(
    r"(?:^|[\s_/-])("
    r"faq|faqs|testimonial|testimonials|reviews?|newsletter|subscribe|signup|sign-up|"
    r"cookie|consent|banner|promo|sponsor|related-posts?|related-articles?|recommended|"
    r"sidebar|breadcrumb|pagination|comments?|share-buttons?|social-links?|author-bio|"
    r"navbar|modal|popup|pricing|cta|toc|table-of-contents"
    r")(?:$|[\s_/-])",
    re.IGNORECASE,
)
_CHROME_LINE_RE = re.compile(
    r"^(?:[·•|»›]\s*)+|(?:read more|learn more|sign up|subscribe now|register now|join now)\s*[→»!.]*$",
    re.IGNORECASE,
)
_BLOCK_TAGS = {
    "p",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "li",
    "blockquote",
    "article",
    "section",
    "div",
    "br",
}


@dataclass(frozen=True)
class SourceEntry:
    """One verbatim source (an X post, linked page, `also` post, or update)."""

    entry_id: str
    story_id: str
    url: str
    author: str
    handle: str
    kind: str  # "post" | "page" | "also" | "update"
    title: str
    text: str
    sentences: tuple[str, ...]

    def to_dict(self) -> dict:
        return {
            "entry_id": self.entry_id,
            "story_id": self.story_id,
            "url": self.url,
            "author": self.author,
            "handle": self.handle,
            "kind": self.kind,
            "title": self.title,
            "text": self.text,
            "sentences": list(self.sentences),
        }

    @classmethod
    def from_dict(cls, data: dict) -> SourceEntry:
        return cls(
            entry_id=str(data["entry_id"]),
            story_id=str(data["story_id"]),
            url=str(data["url"]),
            author=str(data.get("author") or ""),
            handle=str(data.get("handle") or ""),
            kind=str(data.get("kind") or "post"),
            title=str(data.get("title") or ""),
            text=str(data.get("text") or ""),
            sentences=tuple(str(s) for s in data.get("sentences") or []),
        )


def parse_x_status_url(url: str) -> tuple[str, str] | None:
    """Return ``(handle, status_id)`` for an X/Twitter status URL, or ``None``."""
    match = _X_STATUS_RE.match(url.strip())
    if not match:
        return None
    return match.group(1), match.group(2)


def canonical_source_url(url: str) -> str:
    """Normalize an X or web URL for deduplication without losing identity."""
    raw = url.strip()
    x_parts = parse_x_status_url(raw)
    if x_parts:
        handle, status_id = x_parts
        return f"https://x.com/{handle.lower()}/status/{status_id}"
    parsed = urlparse(raw)
    if not parsed.scheme or not parsed.netloc:
        return raw
    host = parsed.netloc.lower().removeprefix("www.")
    path = parsed.path.rstrip("/") or "/"
    query = f"?{parsed.query}" if parsed.query else ""
    return f"{parsed.scheme.lower()}://{host}{path}{query}"


def default_handle_for_url(url: str) -> str:
    """Derive a clean display handle (`@user` for X, hostname for web pages)."""
    x_parts = parse_x_status_url(url)
    if x_parts:
        return f"@{x_parts[0]}"
    parsed = urlparse(url)
    host = parsed.netloc.lower().removeprefix("www.")
    return host or "source"


def clean_source_text(text: str) -> str:
    """Strip bare transport URLs (like trailing t.co attachment links) while
    preserving the author's exact words and paragraph breaks."""
    cleaned = html.unescape(text or "")
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    paragraphs = []
    for raw_line in cleaned.split("\n"):
        # Remove bare HTTP(S) links (t.co shortlinks and expanded article URLs)
        # so narration never reads raw URLs aloud; the URL stays attached to the chunk.
        line = _URL_RE.sub("", raw_line)
        line = _WS_RE.sub(" ", line).strip()
        if not line:
            continue
        paragraphs.append(line)
    return "\n\n".join(paragraphs).strip()


def _is_abbreviation(before_dot: str) -> bool:
    token = before_dot.rstrip().split()[-1] if before_dot.strip() else ""
    cleaned = token.strip("(\"'[{").rstrip(".").lower()
    if not cleaned:
        return False
    if cleaned in _ABBREVIATIONS:
        return True
    # Single-letter initials like "J." or dotted acronyms like "U.S." / "A.I."
    if len(cleaned) == 1 and cleaned.isalpha():
        return True
    return bool(re.fullmatch(r"(?:[a-z]\.)+[a-z]", cleaned))


def split_sentences(text: str) -> list[str]:
    """Deterministically split verbatim source text at its own sentence boundaries."""
    normalized = clean_source_text(text)
    if not normalized:
        return []
    sentences: list[str] = []
    for paragraph in normalized.split("\n\n"):
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        start = 0
        i = 0
        n = len(paragraph)
        while i < n:
            ch = paragraph[i]
            if ch in ".!?":
                # Consume repeated punctuation like "..." or "?!"
                end = i + 1
                while end < n and paragraph[end] in ".!?":
                    end += 1
                # Consume closing quotes/brackets attached to the punctuation.
                while end < n and paragraph[end] in "\"')]}”’":
                    end += 1
                # Check if this is followed by whitespace or end of paragraph.
                at_end = end >= n
                followed_by_space = not at_end and paragraph[end].isspace()
                if at_end or followed_by_space:
                    # Guard against decimals (3.5) and known abbreviations.
                    is_decimal = (
                        ch == "."
                        and i > 0
                        and paragraph[i - 1].isdigit()
                        and i + 1 < n
                        and paragraph[i + 1].isdigit()
                    )
                    is_abbrev = ch == "." and end == i + 1 and _is_abbreviation(paragraph[start:i])
                    if not is_decimal and not is_abbrev:
                        chunk = paragraph[start:end].strip()
                        if chunk:
                            sentences.append(chunk)
                        start = end
                        while start < n and paragraph[start].isspace():
                            start += 1
                        i = start
                        continue
            i += 1
        tail = paragraph[start:].strip()
        if tail:
            sentences.append(tail)
    return sentences


class _ArticleTextExtractor(HTMLParser):
    """Stdlib HTML-to-readable-paragraphs extractor (no third-party deps)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self._in_title = False
        self._skip_stack: list[str] = []
        self._article_depth = 0
        self._article_blocks: list[str] = []
        self._body_blocks: list[str] = []
        self._current: list[str] = []

    @staticmethod
    def _is_junk_container(tag: str, attrs: list[tuple[str, str | None]]) -> bool:
        if tag in ("html", "body", "article", "main"):
            return False
        for key, value in attrs:
            if not value:
                continue
            k = key.lower()
            if k in ("class", "id", "role", "aria-label", "data-testid"):
                if k == "role" and value.lower() in (
                    "navigation",
                    "banner",
                    "contentinfo",
                    "complementary",
                    "dialog",
                    "search",
                ):
                    return True
                if k == "class":
                    # Utility classes such as "toc-visible:md:grid" describe layout
                    # states, not what the container holds.
                    value = " ".join(t for t in value.split() if not set(t) & set(":[("))
                if _JUNK_ATTR_RE.search(value):
                    return True
        return False

    def _flush(self) -> None:
        text = _WS_RE.sub(" ", "".join(self._current)).strip()
        self._current.clear()
        if len(text) < 25:
            return
        # Drop sidebar link-list items like "· Docker Do You Trust Your Agents?"
        if text.startswith(("·", "•")) and not re.search(r"[.!?]$", text):
            return
        cleaned = _CHROME_LINE_RE.sub("", text).strip()
        if len(cleaned) < 25:
            return
        if self._article_depth > 0:
            self._article_blocks.append(cleaned)
        self._body_blocks.append(cleaned)

    def handle_starttag(self, tag: str, attrs) -> None:
        tag = tag.lower()
        if tag == "title":
            self._in_title = True
            return
        if tag in _VOID_TAGS:
            if tag == "br" and not self._skip_stack:
                self._flush()
            return
        if self._skip_stack:
            self._skip_stack.append(tag)
            return
        if tag in _SKIP_TAGS or self._is_junk_container(tag, attrs):
            self._flush()
            self._skip_stack.append(tag)
            return
        if tag in ("article", "main"):
            self._article_depth += 1
        if tag in _BLOCK_TAGS:
            self._flush()

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "title":
            self._in_title = False
            return
        if tag in _VOID_TAGS:
            return
        if self._skip_stack:
            # Pop matching tag (or unwind to it if malformed HTML skipped an inner close).
            if tag in self._skip_stack:
                while self._skip_stack:
                    popped = self._skip_stack.pop()
                    if popped == tag:
                        break
            return
        if tag in _BLOCK_TAGS:
            self._flush()
        if tag in ("article", "main") and self._article_depth > 0:
            self._article_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
            return
        if self._skip_stack:
            return
        self._current.append(data)

    def extract(self) -> tuple[str, str]:
        self._flush()
        blocks = self._article_blocks if len(" ".join(self._article_blocks)) >= 200 else self._body_blocks
        # Deduplicate exact repeated boilerplate lines while preserving order.
        seen: set[str] = set()
        unique = []
        for block in blocks:
            if block not in seen:
                seen.add(block)
                unique.append(block)
        return _WS_RE.sub(" ", self.title).strip(), "\n\n".join(unique)


def extract_html_article(raw_html: str, *, max_chars: int = DEFAULT_MAX_PAGE_CHARS) -> tuple[str, str]:
    """Return ``(title, cleaned_article_text)`` extracted from an HTML page."""
    parser = _ArticleTextExtractor()
    parser.feed(raw_html)
    parser.close()
    title, body = parser.extract()
    if max_chars > 0 and len(body) > max_chars:
        # Cut cleanly at a paragraph or sentence boundary while preserving paragraph breaks.
        kept_paragraphs: list[str] = []
        total = 0
        for paragraph in body.split("\n\n"):
            if not paragraph.strip():
                continue
            if total + len(paragraph) + 2 <= max_chars:
                kept_paragraphs.append(paragraph)
                total += len(paragraph) + 2
                continue
            # Fit as many complete sentences from the last paragraph as possible.
            rem = max_chars - total
            partial: list[str] = []
            used = 0
            for sentence in split_sentences(paragraph):
                if used and used + len(sentence) + 1 > rem:
                    break
                if not used and len(sentence) > rem and kept_paragraphs:
                    break
                partial.append(sentence)
                used += len(sentence) + 1
            if partial:
                kept_paragraphs.append(" ".join(partial))
            break
        body = "\n\n".join(kept_paragraphs)
    return title, body


def _entry_id(story_id: str, index: int, url: str) -> str:
    digest = hashlib.sha256(f"{story_id}\n{index}\n{canonical_source_url(url)}".encode()).hexdigest()[:10]
    return f"{story_id}-s{index}-{digest}"


def fetch_x_post(
    url: str,
    client: httpx.Client,
) -> tuple[str, str, str, list[str]] | None:
    """Fetch full verbatim text of a public X post.

    Returns ``(author_name, handle, full_text, external_urls)`` or ``None``.
    Tries FxTwitter's public JSON endpoint first (preserves full Note Tweets),
    then falls back to X's public syndication endpoint.
    """
    parts = parse_x_status_url(url)
    if not parts:
        return None
    handle, status_id = parts
    external_urls: list[str] = []

    try:
        resp = client.get(
            f"https://api.fxtwitter.com/{handle}/status/{status_id}",
            headers={"Accept": "application/json", "User-Agent": USER_AGENT},
        )
        if resp.status_code == 200 and len(resp.content) <= MAX_SOURCE_BYTES:
            data = resp.json()
            tweet = data.get("tweet") if isinstance(data, dict) else None
            if isinstance(tweet, dict) and isinstance(tweet.get("text"), str) and tweet["text"].strip():
                author_obj = tweet.get("author") or {}
                name = str(author_obj.get("name") or handle).strip()
                screen = str(author_obj.get("screen_name") or handle).strip()
                raw_text = tweet["text"]
                for match in _URL_RE.findall(raw_text):
                    cleaned_url = match.rstrip(".,);]")
                    if not parse_x_status_url(cleaned_url) and "t.co/" not in cleaned_url:
                        external_urls.append(cleaned_url)
                return name, f"@{screen}", raw_text, external_urls
    except (httpx.HTTPError, ValueError, TypeError) as err:
        log.debug("fxtwitter fetch failed for %s: %s", url, err)

    try:
        resp = client.get(
            "https://cdn.syndication.twimg.com/tweet-result",
            params={"id": status_id, "token": "a"},
            headers={"Accept": "application/json", "User-Agent": USER_AGENT},
        )
        if resp.status_code == 200 and len(resp.content) <= MAX_SOURCE_BYTES:
            data = resp.json()
            if isinstance(data, dict) and isinstance(data.get("text"), str) and data["text"].strip():
                user = data.get("user") or {}
                name = str(user.get("name") or handle).strip()
                screen = str(user.get("screen_name") or handle).strip()
                for entity in (data.get("entities") or {}).get("urls") or []:
                    expanded = str(entity.get("expanded_url") or "").strip()
                    if expanded and not parse_x_status_url(expanded):
                        external_urls.append(expanded)
                return name, f"@{screen}", data["text"], external_urls
    except (httpx.HTTPError, ValueError, TypeError) as err:
        log.debug("syndication fetch failed for %s: %s", url, err)

    return None


def require_public_host(request: httpx.Request) -> None:
    """Refuse links (and redirects) from feed posts into private networks."""
    host = request.url.host
    try:
        found = socket.getaddrinfo(host, request.url.port or 443, type=socket.SOCK_STREAM)
        addresses = [ipaddress.ip_address(item[4][0].split("%")[0]) for item in found]
    except (OSError, ValueError) as err:
        raise httpx.ConnectError(f"cannot resolve {host}: {err}", request=request) from err
    if not addresses or not all(address.is_global for address in addresses):
        raise httpx.ConnectError(f"refusing non-public host {host}", request=request)


def _read_capped(resp: httpx.Response, deadline: float) -> bytes | None:
    """Read a body, giving up once it is too large or too slow."""
    body = bytearray()
    for chunk in resp.iter_bytes():
        body += chunk
        if len(body) > MAX_PAGE_BYTES or time.monotonic() > deadline:
            return None
    return bytes(body)


def fetch_web_page(
    url: str,
    client: httpx.Client,
    *,
    max_chars: int = DEFAULT_MAX_PAGE_CHARS,
) -> tuple[str, str, str] | None:
    """Fetch an external HTML page and return ``(author_host, title, text)``."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    if parsed.path.lower().endswith((".pdf", ".png", ".jpg", ".jpeg", ".webp", ".mp4", ".zip")):
        return None
    try:
        # Per-read timeouts never fire on a server that trickles bytes, so the
        # whole page also has a deadline.
        deadline = time.monotonic() + MAX_PAGE_SECONDS
        with client.stream(
            "GET",
            url,
            headers={"Accept": "text/html,application/xhtml+xml", "User-Agent": USER_AGENT},
        ) as stream:
            ctype = (stream.headers.get("Content-Type") or "").lower()
            if stream.status_code != 200 or ("html" not in ctype and "text/plain" not in ctype):
                return None
            body = _read_capped(stream, deadline)
        if body is None:
            log.warning("Skipping oversized or stalled page %s", url)
            return None
        resp = httpx.Response(200, headers={"Content-Type": ctype}, content=body)
        if "text/plain" in ctype:
            text = clean_source_text(resp.text)[:max_chars]
            title = ""
        else:
            title, text = extract_html_article(resp.text, max_chars=max_chars)
        if len(text) < 80:
            return None
        host = parsed.netloc.lower().removeprefix("www.")
        return host, title, text
    except (httpx.HTTPError, ValueError, UnicodeDecodeError) as err:
        log.debug("web page fetch failed for %s: %s", url, err)
        return None


def _fallback_story_entry(story: Story, index: int = 0) -> SourceEntry:
    """Build a verbatim SourceEntry from the feed item's own text when offline
    or when the remote post cannot be fetched."""
    parts = [story.synopsis.strip()]
    if story.why_it_matters.strip() and story.why_it_matters.strip() not in story.synopsis:
        parts.append(story.why_it_matters.strip())
    body = "\n\n".join(part for part in parts if part) or story.title.strip()
    sentences = tuple(split_sentences(body)) or (story.title.strip(),)
    handle = default_handle_for_url(story.url)
    return SourceEntry(
        entry_id=_entry_id(story.id, index, story.url),
        story_id=story.id,
        url=story.url,
        author=handle,
        handle=handle,
        kind="post",
        title=story.title,
        text=" ".join(sentences),
        sentences=sentences,
    )


def order_story_urls_with_updates(
    story: Story, prior_urls: list[str] | tuple[str, ...] = ()
) -> list[tuple[str, str]]:
    """Return ordered ``[(url, kind), ...]`` preserving earlier posts before later updates.

    If a story was previously observed with earlier URL(s) and now carries a
    newer primary URL, the earlier post(s) stay first and the new post is
    appended after them with ``kind="update"`` instead of replacing them.
    """
    ordered: list[tuple[str, str]] = []
    seen: set[str] = set()
    prior_canon = [canonical_source_url(u) for u in prior_urls if u]
    primary_canon = canonical_source_url(story.url)
    is_update = bool(prior_canon) and primary_canon not in prior_canon

    if is_update:
        for url in prior_urls:
            canon = canonical_source_url(url)
            if url and canon not in seen:
                seen.add(canon)
                ordered.append((url, "post"))
        if story.url and primary_canon not in seen:
            seen.add(primary_canon)
            ordered.append((story.url, "update"))
    else:
        if story.url:
            seen.add(primary_canon)
            ordered.append((story.url, "post"))

    for also_url in story.also:
        canon = canonical_source_url(also_url)
        if also_url and canon not in seen:
            seen.add(canon)
            ordered.append((also_url, "also"))
    return ordered


def resolve_story_sources(
    story: Story,
    *,
    client: httpx.Client | None = None,
    fetch_remote: bool = True,
    follow_links: bool = True,
    prior_urls: list[str] | tuple[str, ...] = (),
    max_page_chars: int = DEFAULT_MAX_PAGE_CHARS,
    timeout: float = DEFAULT_FETCH_TIMEOUT,
) -> list[SourceEntry]:
    """Resolve one feed story into ordered verbatim ``SourceEntry`` items.

    Order:
    1. Earlier post(s) when this story is a later update, followed by the new
       update post (``kind="update"``); otherwise the primary post (``story.url``).
    2. Linked web page(s) inside a post (when ``follow_links=True``).
    3. Every URL in ``story.also`` in source order, each as its own entry.
    """
    if not fetch_remote:
        return [_fallback_story_entry(story, 0)]

    owns_client = client is None
    http = client or httpx.Client(
        timeout=timeout,
        follow_redirects=True,
        event_hooks={"request": [require_public_host]},
    )
    entries: list[SourceEntry] = []
    seen_urls: set[str] = set()

    def add_entry(
        *,
        url: str,
        author: str,
        handle: str,
        kind: str,
        title: str,
        raw_text: str,
    ) -> bool:
        canon = canonical_source_url(url)
        if canon in seen_urls:
            return False
        sentences = tuple(split_sentences(raw_text))
        if not sentences:
            return False
        seen_urls.add(canon)
        entries.append(
            SourceEntry(
                entry_id=_entry_id(story.id, len(entries), url),
                story_id=story.id,
                url=url,
                author=author,
                handle=handle,
                kind=kind,
                title=title or story.title,
                text=" ".join(sentences),
                sentences=sentences,
            )
        )
        return True

    def resolve_one(url: str, kind: str) -> None:
        if not url or canonical_source_url(url) in seen_urls:
            return
        if parse_x_status_url(url):
            fetched = fetch_x_post(url, http)
            if fetched:
                name, handle, raw_text, linked = fetched
                add_entry(
                    url=url,
                    author=name,
                    handle=handle,
                    kind=kind,
                    title=story.title,
                    raw_text=raw_text,
                )
                if follow_links:
                    for link in linked:
                        if canonical_source_url(link) in seen_urls:
                            continue
                        page = fetch_web_page(link, http, max_chars=max_page_chars)
                        if page:
                            host, page_title, page_text = page
                            add_entry(
                                url=link,
                                author=host,
                                handle=host,
                                kind="page",
                                title=page_title or story.title,
                                raw_text=page_text,
                            )
        elif follow_links or kind == "post":
            page = fetch_web_page(url, http, max_chars=max_page_chars)
            if page:
                host, page_title, raw_text = page
                add_entry(
                    url=url,
                    author=host,
                    handle=host,
                    kind="page" if kind != "update" else "update",
                    title=page_title or story.title,
                    raw_text=raw_text,
                )

    try:
        for url, kind in order_story_urls_with_updates(story, prior_urls):
            resolve_one(url, kind)
        if not entries:
            fallback = _fallback_story_entry(story, 0)
            seen_urls.add(canonical_source_url(story.url))
            entries.append(fallback)
    finally:
        if owns_client:
            http.close()

    return entries
