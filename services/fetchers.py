"""Source providers. Each provider returns a list of normalized entries.

A normalized entry is a dict with: ``guid, title, link, summary, image,
published (naive UTC datetime or None), author, tags``.

Only metadata that the publisher distributes in its feed/API (headline, short
summary, thumbnail, date, byline) is collected; full article bodies are never
scraped or stored.
"""
import calendar
import logging
import os
import re
import time
from datetime import datetime, timezone
from urllib.parse import urlparse

import feedparser
import requests
from bs4 import BeautifulSoup
from flask import current_app

log = logging.getLogger(__name__)

TRANSIENT_STATUS = {408, 425, 429, 500, 502, 503, 504}


class FetchError(Exception):
    pass


class NotModified(Exception):
    pass


def safe_url(value):
    try:
        return value if value and urlparse(value).scheme in {"http", "https"} else None
    except (TypeError, ValueError):
        return None


def clean_html(value):
    return BeautifulSoup(value or "", "html.parser").get_text(" ", strip=True)


def truncate_words(text, limit):
    text = re.sub(r"\s+", " ", text or "").strip()
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0].rstrip(",;:-")
    return cut + "…"


def http_get(url, *, headers=None, params=None, timeout=None):
    """GET with retries and exponential backoff for transient failures."""
    cfg = current_app.config
    retries = int(cfg.get("FETCH_RETRIES", 2))
    backoff = float(cfg.get("FETCH_RETRY_BACKOFF", 1.5))
    request_headers = {"User-Agent": cfg.get("FETCH_USER_AGENT", "DyNewsBot/2.0"),
                       "Accept": "application/rss+xml, application/atom+xml, application/xml, application/json, text/xml;q=0.9, */*;q=0.8"}
    request_headers.update(headers or {})
    last_exc = None
    for attempt in range(retries + 1):
        try:
            response = requests.get(url, headers=request_headers, params=params,
                                    timeout=timeout or cfg.get("RSS_TIMEOUT", 15))
            if response.status_code in TRANSIENT_STATUS and attempt < retries:
                log.warning("HTTP %s from %s (attempt %d/%d); retrying", response.status_code, url, attempt + 1, retries + 1)
                time.sleep(backoff * (2 ** attempt))
                continue
            return response
        except (requests.ConnectionError, requests.Timeout) as exc:
            last_exc = exc
            if attempt < retries:
                log.warning("%s fetching %s (attempt %d/%d); retrying", type(exc).__name__, url, attempt + 1, retries + 1)
                time.sleep(backoff * (2 ** attempt))
                continue
            raise
    raise last_exc  # pragma: no cover - loop always returns or raises


# --------------------------------------------------------------------------- images

def upgrade_image_url(url):
    """Request larger renditions from CDNs that encode the width in the URL."""
    if not url:
        return url
    # Only unsigned CDNs. Signed image URLs (e.g. The Guardian's i.guim.co.uk,
    # which carry an "s=" signature) must never be edited: any change returns 401.
    return re.sub(r"(ichef\.bbci\.co\.uk/(?:ace|news)/(?:standard|ws)/)\d+/", r"\g<1>976/", url)


def _width(item):
    try:
        return int(item.get("width") or 0)
    except (TypeError, ValueError):
        return 0


def extract_image(entry):
    media = [m for m in entry.get("media_content", []) if m.get("url") and m.get("medium", "image") == "image"
             and not str(m.get("type", "image")).startswith(("video", "audio"))]
    media += [m for m in entry.get("media_thumbnail", []) if m.get("url")]
    if media:
        return max(media, key=_width)["url"]
    for enclosure in entry.get("enclosures", []):
        if enclosure.get("type", "").startswith("image") and enclosure.get("href"):
            return enclosure["href"]
    for link in entry.get("links", []):
        if link.get("rel") == "enclosure" and str(link.get("type", "")).startswith("image") and link.get("href"):
            return link["href"]
    for html in [entry.get("summary", "")] + [c.get("value", "") for c in entry.get("content", [])[:1]]:
        image = BeautifulSoup(html or "", "html.parser").find("img")
        if image and image.get("src"):
            return image.get("src")
    return None


def lookup_page_image(url):
    """Read the ``og:image`` / ``twitter:image`` meta tag of an article page."""
    try:
        response = requests.get(url, timeout=6, stream=True,
                                headers={"User-Agent": current_app.config.get("FETCH_USER_AGENT", "DyNewsBot/2.0")})
        if response.status_code != 200 or "html" not in response.headers.get("Content-Type", ""):
            return None
        chunk = b""
        for part in response.iter_content(32768):
            chunk += part
            if b"</head>" in chunk.lower() or len(chunk) > 400_000:
                break
        response.close()
        soup = BeautifulSoup(chunk, "html.parser")
        for attrs in ({"property": "og:image"}, {"name": "og:image"}, {"name": "twitter:image"}, {"property": "twitter:image"}):
            tag = soup.find("meta", attrs=attrs)
            if tag and safe_url(tag.get("content")):
                return tag["content"]
    except Exception as exc:  # network problems must never break an import
        log.info("Image lookup failed for %s: %s", url, exc)
    return None


# --------------------------------------------------------------------------- dates

def struct_to_datetime(parsed):
    return datetime.fromtimestamp(calendar.timegm(parsed), tz=timezone.utc).replace(tzinfo=None)


def parse_iso(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


# --------------------------------------------------------------------------- providers

def parse_rss(content):
    feed = feedparser.parse(content)
    if feed.bozo and not feed.entries:
        raise ValueError(f"Invalid RSS: {feed.bozo_exception}")
    entries = []
    for entry in feed.entries:
        parsed = entry.get("published_parsed") or entry.get("updated_parsed")
        published = struct_to_datetime(parsed) if parsed else None
        if not published and (entry.get("published") or entry.get("updated")):
            log.warning("Could not parse publication date %r", entry.get("published") or entry.get("updated"))
        link = safe_url(entry.get("link"))
        entries.append({
            "guid": str(entry.get("id") or link or "")[:700] or None,
            "title": clean_html(entry.get("title")),
            "link": link,
            "summary": clean_html(entry.get("summary") or entry.get("description")),
            "image": safe_url(extract_image(entry)),
            "published": published,
            "author": clean_html(entry.get("author"))[:200] or None,
            "tags": [t.get("term", "") for t in entry.get("tags", []) if t.get("term")],
        })
    return clean_html(feed.feed.get("title", "Unknown feed")), entries


def _api_key(source):
    key = os.getenv(source.api_key_env or "", "").strip() if source.api_key_env else ""
    if not key:
        raise FetchError(f"Environment variable {source.api_key_env or '(not configured)'} with the API key is not set")
    return key


def fetch_rss(source):
    headers = {}
    if source.etag:
        headers["If-None-Match"] = source.etag
    if source.last_modified:
        headers["If-Modified-Since"] = source.last_modified
    response = http_get(source.url, headers=headers)
    log.info("HTTP %s for %s", response.status_code, source.url)
    if response.status_code == 304:
        raise NotModified()
    response.raise_for_status()
    title, entries = parse_rss(response.content)
    etag, modified = response.headers.get("ETag"), response.headers.get("Last-Modified")
    source.etag = etag[:300] if isinstance(etag, str) else None
    source.last_modified = modified[:120] if isinstance(modified, str) else None
    return entries


def fetch_guardian(source):
    params = {"api-key": _api_key(source), "show-fields": "thumbnail,trailText,byline",
              "page-size": min(source.max_items or 30, 50), "order-by": "newest"}
    response = http_get(source.url, params=params)
    response.raise_for_status()
    results = (response.json().get("response") or {}).get("results") or []
    entries = []
    for item in results:
        fields = item.get("fields") or {}
        entries.append({
            "guid": f"guardian:{item.get('id')}", "title": clean_html(item.get("webTitle")),
            "link": safe_url(item.get("webUrl")), "summary": clean_html(fields.get("trailText")),
            "image": safe_url(fields.get("thumbnail")), "published": parse_iso(item.get("webPublicationDate")),
            "author": clean_html(fields.get("byline"))[:200] or None,
            "tags": [item.get("sectionName", "")],
        })
    return entries


def fetch_newsapi(source):
    response = http_get(source.url, headers={"X-Api-Key": _api_key(source)},
                        params={"pageSize": min(source.max_items or 30, 100)})
    response.raise_for_status()
    payload = response.json()
    if payload.get("status") != "ok":
        raise FetchError(payload.get("message") or "NewsAPI returned an error")
    entries = []
    for item in payload.get("articles") or []:
        link = safe_url(item.get("url"))
        entries.append({
            "guid": link, "title": clean_html(item.get("title")), "link": link,
            "summary": clean_html(item.get("description")), "image": safe_url(item.get("urlToImage")),
            "published": parse_iso(item.get("publishedAt")), "author": clean_html(item.get("author"))[:200] or None,
            "tags": [],
        })
    return entries


PROVIDERS = {"rss": fetch_rss, "guardian": fetch_guardian, "newsapi": fetch_newsapi}


def fetch_source(source):
    try:
        provider = PROVIDERS[source.provider]
    except KeyError:
        raise FetchError(f"Unknown provider {source.provider!r}")
    return provider(source)
