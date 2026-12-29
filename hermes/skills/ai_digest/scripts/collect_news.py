#!/usr/bin/env python3
"""Collect bounded, source-backed news data for an unattended Hermes cron run."""

from __future__ import annotations

import argparse
import base64
import binascii
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import gzip
from html import unescape
from html.parser import HTMLParser
import http.client
import io
import ipaddress
from itertools import zip_longest
import json
import math
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
from threading import Lock
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPHandler, HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener
import uuid
import xml.etree.ElementTree as ET


USER_AGENT = "HermesNewsDigest/1.0 (+news aggregation; no scraping credentials)"
DEFAULT_SUMMARY_CHARS = 1200
GITHUB_API_URL = "https://api.github.com"
ATOM = "{http://www.w3.org/2005/Atom}"
CONTENT = "{http://purl.org/rss/1.0/modules/content/}"
STOP_WORDS = {"about", "after", "from", "into", "over", "that", "this", "with", "your"}
UTC_SUFFIX = "+00:00"


class _Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, _attrs):
        if tag in {"script", "style", "nav", "footer"}:
            self.skip += 1
        elif tag in {"p", "br", "li", "h1", "h2", "h3"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style", "nav", "footer"} and self.skip:
            self.skip -= 1
        elif tag in {"p", "li", "h1", "h2", "h3"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def plain(value: str) -> str:
    parser = _Text()
    parser.feed(value or "")
    return re.sub(r"[ \t]+", " ", unescape("".join(parser.parts))).strip()


def article_plain(html: str) -> tuple[str, bool]:
    for tag in ("article", "main"):
        match = re.search(rf"<{tag}\b[^>]*>(.*?)</{tag}>", html, re.S | re.I)
        if match:
            return plain(match.group(1)), True
    body = re.search(r"<body\b[^>]*>(.*?)</body>", html, re.S | re.I)
    if body:
        return plain(body.group(1)), False
    return plain(html), False


def canonical_url(url: str) -> str:
    parsed = urlsplit(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("non-HTTP or missing-host URL")
    query = urlencode([(key, value) for key, value in parse_qsl(parsed.query)
                       if not key.lower().startswith("utm_") and key.lower() not in {"ref", "fbclid"}])
    netloc = parsed.hostname.lower() + ((":" + str(parsed.port)) if parsed.port else "")
    return urlunsplit((parsed.scheme, netloc, parsed.path.rstrip("/") or "/", query, ""))


def _public_url(url: str, *, allow_loopback: bool = False) -> None:
    _public_addresses(url, allow_loopback=allow_loopback)


def _public_addresses(url: str, *, allow_loopback: bool = False) -> list[tuple]:  # noqa: S3776
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username:
        raise ValueError("unsafe source URL")
    host = parsed.hostname.lower()
    if allow_loopback and host == "127.0.0.1":
        try:
            addresses = socket.getaddrinfo(
                host, parsed.port or (443 if parsed.scheme == "https" else 80),
                type=socket.SOCK_STREAM,
            )
        except OSError as exc:
            raise ValueError("local search host could not be resolved") from exc
        if not addresses or any(not ipaddress.ip_address(row[4][0]).is_loopback for row in addresses):
            raise ValueError("local search host did not resolve only to loopback")
        return addresses
    if host in {"localhost", "localhost.localdomain", "127.0.0.1"} or host.endswith((".local", ".internal")):
        raise ValueError("private source URL")
    try:
        addresses = socket.getaddrinfo(
            host, parsed.port or (443 if parsed.scheme == "https" else 80),
            type=socket.SOCK_STREAM,
        )
    except OSError as exc:
        raise ValueError("source host could not be resolved") from exc
    if not addresses or any(not ipaddress.ip_address(row[4][0]).is_global for row in addresses):
        raise ValueError("source host resolves to a private address")
    return addresses


def _connect_resolved(addresses: list[tuple], timeout: float) -> socket.socket:
    last_error = None
    for family, socktype, protocol, _, sockaddr in addresses:
        connection = socket.socket(family, socktype, protocol)
        try:
            connection.settimeout(timeout)
            connection.connect(sockaddr)
            return connection
        except OSError as exc:
            connection.close()
            last_error = exc
    if last_error is not None:
        raise last_error
    raise OSError("no resolved source addresses")


def _pinned_connection_class(connection_type, url: str, *, allow_loopback: bool = False):
    addresses = _public_addresses(url, allow_loopback=allow_loopback)

    class PinnedConnection(connection_type):
        def connect(self):
            connection = _connect_resolved(addresses, self.timeout)
            if issubclass(connection_type, http.client.HTTPSConnection):
                try:
                    self.sock = self._context.wrap_socket(connection, server_hostname=self.host)
                except BaseException:
                    connection.close()
                    raise
            else:
                self.sock = connection

    return PinnedConnection


class _SafeHTTPHandler(HTTPHandler):
    def __init__(self, *, allow_loopback: bool = False):
        super().__init__()
        self.allow_loopback = allow_loopback

    def http_open(self, req):
        connection_type = _pinned_connection_class(
            http.client.HTTPConnection, req.full_url, allow_loopback=self.allow_loopback,
        )
        return self.do_open(connection_type, req)


class _SafeHTTPSHandler(HTTPSHandler):
    def __init__(self, *, allow_loopback: bool = False):
        super().__init__()
        self.allow_loopback = allow_loopback

    def https_open(self, req):
        connection_type = _pinned_connection_class(
            http.client.HTTPSConnection, req.full_url, allow_loopback=self.allow_loopback,
        )
        return self.do_open(connection_type, req, context=self._context)


class _SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        _public_url(newurl)
        return super().redirect_request(request, fp, code, msg, headers, newurl)


def http_fetch(url: str, max_bytes: int, timeout: int = 12, *, allow_loopback: bool = False) -> bytes:
    _public_url(url, allow_loopback=allow_loopback)
    opener = build_opener(ProxyHandler({}), _SafeHTTPHandler(allow_loopback=allow_loopback),
                          _SafeHTTPSHandler(allow_loopback=allow_loopback), _SafeRedirect())
    request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json, application/xml, text/xml, text/html, */*"})
    with opener.open(request, timeout=timeout) as response:
        data = response.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("response too large")
    return data


class _RequestLog:
    """Record one outcome per logical fetch, including retries and article reads."""
    def __init__(self, fetch):
        self.fetch = fetch
        self.supports_loopback_search = getattr(fetch, "supports_loopback_search", False)
        self.urls = set()
        self.by_host = {}
        self.lock = Lock()

    def __call__(self, url, max_bytes, **kwargs):
        try:
            host = urlsplit(url).hostname or ""
        except ValueError:
            host = ""
        if not re.fullmatch(r"[\w.:-]+", host):
            host = "(некорректный адрес)"
        outcome = "failed"
        try:
            data = self.fetch(url, max_bytes, **kwargs)
            outcome = "ok"
            return data
        finally:
            with self.lock:
                self.urls.add(url.partition("#")[0])
                counts = self.by_host.setdefault(host, {"ok": 0, "failed": 0})
                counts[outcome] += 1


def _date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        result = parsedate_to_datetime(value) if "," in value else datetime.fromisoformat(value.replace("Z", UTC_SUFFIX))
        return result.astimezone(timezone.utc) if result.tzinfo else result.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None


def _item(title: str, url: str, published: datetime | None, evidence: str,
          source_id: str, now: datetime, window_hours: int,
          max_summary_chars: int, *, score: int = 0, discussion_count: int = 0) -> dict | None:
    if not published or published < now - timedelta(hours=window_hours) or published > now:
        return None
    try:
        url = canonical_url(url)
    except ValueError:
        return None
    evidence = plain(evidence)[:max_summary_chars]
    return {"title": plain(title)[:300], "url": url, "urls": [url], "source_ids": [source_id],
            "published_at": published.isoformat().replace(UTC_SUFFIX, "Z"), "evidence": evidence,
            "full_text_available": False, "score": score,
            "discussion_count": discussion_count, "discussion_excerpts": []}


def parse_rss(data: bytes, source_id: str, now: datetime, window_hours: int,
              max_items: int, max_summary_chars: int, *, audio_only: bool = False,
              mark_audio: bool = False) -> list[dict]:
    if data.startswith(b"\x1f\x8b"):
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
            data = stream.read(5_242_881)
        if len(data) > 5_242_880:
            raise ValueError("decompressed feed too large")
    root = ET.fromstring(data)
    nodes = root.findall("./channel/item") if root.tag != ATOM + "feed" else root.findall(ATOM + "entry")
    result = []
    for node in nodes[:max_items]:
        has_audio = (audio_only or mark_audio) and _has_audio_enclosure(node)
        if audio_only and not has_audio:
            continue
        item = _parse_rss_node(node, root.tag == ATOM + "feed", source_id, now,
                               window_hours, max_summary_chars, has_audio)
        if item:
            result.append(item)
    return result


def _has_audio_enclosure(node) -> bool:
    return any((enclosure.get("type") or "").startswith("audio/")
               for enclosure in node.findall("enclosure"))


def _parse_rss_node(node, is_atom: bool, source_id: str, now: datetime,
                    window_hours: int, max_summary_chars: int, audio_only: bool) -> dict | None:
    fields = _atom_fields(node) if is_atom else _rss_fields(node)
    title, link, published, body, has_full_content = fields
    item = _item(title, link, _date(published), body, source_id, now, window_hours, max_summary_chars)
    if not item or not item["title"]:
        return None
    item["full_text_available"] = has_full_content and len(item["evidence"]) >= 400
    if audio_only:
        item["evidence_kind"] = "show_notes"
        item["full_text_available"] = False
    return item


def _atom_fields(node) -> tuple[str, str, str | None, str, bool]:
    link = next((entry.get("href") for entry in node.findall(ATOM + "link")
                 if entry.get("rel", "alternate") == "alternate"), "")
    body = _element_text(node.find(ATOM + "content")) or _element_text(node.find(ATOM + "summary"))
    published = node.findtext(ATOM + "published") or node.findtext(ATOM + "updated")
    return (_element_text(node.find(ATOM + "title")), link, published, body,
            node.find(ATOM + "content") is not None)


def _element_text(element: ET.Element | None) -> str:
    if element is None:
        return ""
    if len(element):
        return " ".join(element.itertext())
    return element.text or ""


def _rss_fields(node) -> tuple[str, str, str | None, str, bool]:
    body = node.findtext(CONTENT + "encoded") or node.findtext("description") or ""
    published = node.findtext("pubDate") or node.findtext("date")
    return (node.findtext("title") or "", node.findtext("link") or "", published, body,
            node.find(CONTENT + "encoded") is not None)


def _json(fetch, url: str, max_bytes: int):
    return json.loads(fetch(url, max_bytes))


def _trending_repository_path(article: str) -> str | None:
    match = re.search(r'<h2\b[^>]*>\s*<a\b[^>]*\bhref="(/[^"/]+/[^"/]+)"',
                      article, re.S | re.I)
    return match.group(1) if match else None


def _trending_language(article: str) -> str | None:
    match = re.search(
        r'<span\b[^>]*\bitemprop="programmingLanguage"[^>]*>(.*?)</span\s*>',
        article, re.S | re.I,
    )
    return plain(match.group(1)) if match else None


def _trending_star_count(article: str) -> int | None:
    stars_link = re.search(
        r'<a\b[^>]*\bhref="/[^"/]+/[^"/]+/stargazers(?:\?[^"]*)?"[^>]*>(.*?)</a\s*>',
        article, re.S | re.I,
    )
    if not stars_link:
        return None  # pragma: no cover
    count = re.search(r"\b[\d,]+\b", plain(stars_link.group(1)))
    return int(count.group().replace(",", "")) if count else None


def _trending_stars_today(article: str) -> int | None:
    for span in re.finditer(r'<span\b[^>]*>(.*?)</span\s*>', article, re.S | re.I):
        match = re.fullmatch(r"\s*([\d,]+)\s+stars?\s+today\s*",
                             plain(span.group(1)), re.I)
        if match:
            return int(match.group(1).replace(",", ""))
    return None


def _trending_card(article: str) -> dict | None:
    path = _trending_repository_path(article)
    if not path:
        return None
    description = re.search(r"<p\b[^>]*>(.*?)</p\s*>", article, re.S | re.I)
    return {
        "path": path,
        "description": plain(description.group(1)) if description else "",
        "language": _trending_language(article),
        "stars": _trending_star_count(article),
        "stars_today": _trending_stars_today(article),
    }


def _trending_articles(html: str) -> list[dict]:
    """Extract repository details from GitHub Trending cards."""
    articles = re.findall(r"(<article\b[^>]*>)(.*?)</article\s*>", html, re.S | re.I)
    result = []
    for opening_tag, article in articles:
        class_attr = re.search(r'\bclass="([^"]*)"', opening_tag, re.I)
        if not class_attr or "Box-row" not in class_attr.group(1).split():
            continue
        card = _trending_card(article)
        if card:
            result.append(card)
    return result


def _markdown_heading(line: str) -> str | None:
    indentation = len(line) - len(line.lstrip(" "))
    if indentation > 3:
        return None  # pragma: no cover
    content = line[indentation:]
    level = len(content) - len(content.lstrip("#"))
    if not 1 <= level <= 4 or len(content) == level or not content[level].isspace():
        return None
    title = content[level:].strip()
    while title.endswith("#"):
        title = title[:-1].rstrip()  # pragma: no cover
    return plain(title) or None


def _collect_rss(source: dict, source_id: str, now: datetime, fetch, limit: int, max_bytes: int, max_chars: int, window: int, issues: list[dict]) -> list[dict]:
    items = parse_rss(fetch(source["url"], max_bytes), source_id, now, window, limit, max_chars,
                      audio_only=source.get("audio_only", False), mark_audio=bool(source.get("audio_only_modes")))
    if source.get("audio_only_modes"):
        for item in items:
            item["category"] = "podcast" if item.get("evidence_kind") == "show_notes" else "roundup"
    if source_id != "codex-releases":
        return items
    # Consecutive preview tags often contain only "Release <version>".
    # Keep substantive release notes as individual stories.
    groups = {}
    releases = []
    for item in sorted(items, key=lambda row: row["published_at"], reverse=True):
        tag = re.fullmatch(r"(?:rust-v)?(\d+\.\d+\.\d+-alpha)\.\d+", item["title"])
        version = item["title"].removeprefix("rust-v")
        if tag and item["evidence"].strip() in {"", version, f"Release {version}", f"Release rust-v{version}"}:
            existing = groups.setdefault(tag[1], item)
            if existing is not item:
                existing["urls"].append(item["url"])
                continue
        releases.append(item)
    return releases


def _collect_arxiv(source: dict, source_id: str, now: datetime, fetch, limit: int, max_bytes: int, max_chars: int, window: int, issues: list[dict]) -> list[dict]:
    categories = source.get("categories", [])
    if not categories:
        raise ValueError("no categories configured")
    query = " OR ".join("cat:" + str(category) for category in categories)
    url = ("https://export.arxiv.org/api/query?" + urlencode({"search_query": query,
           "sortBy": "submittedDate", "sortOrder": "descending", "max_results": limit}))
    return parse_rss(fetch(url, max_bytes), source_id, now, window, limit, max_chars)


def _collect_hf_papers(source: dict, source_id: str, now: datetime, fetch, limit: int, max_bytes: int, max_chars: int, window: int, issues: list[dict]) -> list[dict]:
    items = []
    for row in _json(fetch, "https://huggingface.co/api/daily_papers", max_bytes)[:limit]:
        paper = row.get("paper", {})
        paper_id = paper.get("id", "")
        listed = _date(paper.get("submittedOnDailyAt") or row.get("publishedAt"))
        if not paper_id:
            continue
        item = _item(row.get("title") or paper.get("title", ""),
                     "https://huggingface.co/papers/" + paper_id, listed,
                     row.get("summary") or paper.get("summary", ""),
                     source_id, now, window, max_chars,
                     score=int(paper.get("upvotes", 0)),
                     discussion_count=int(row.get("numComments", 0)))
        if item:
            published = _date(paper.get("publishedAt"))
            item["published_at"] = published.isoformat().replace(UTC_SUFFIX, "Z") if published else None
            item["listed_at"] = listed.isoformat().replace(UTC_SUFFIX, "Z") if listed else None
            item["time_basis"] = "curation"
            item["evidence_kind"] = "abstract"
            items.append(item)
    return items


def _collect_hf_trending(source: dict, source_id: str, now: datetime, fetch, limit: int, max_bytes: int, max_chars: int, window: int, issues: list[dict]) -> list[dict]:
    items = []
    rows = _json(fetch, "https://huggingface.co/api/trending", max_bytes).get("recentlyTrending", [])
    for row in rows[:limit]:
        repo = row.get("repoData") or {}
        if (row.get("repoType") or repo.get("repoType")) != "model" or not repo.get("id"):
            continue
        repo_id = repo["id"]
        evidence = (f"Observed in Hugging Face recently trending models. "
                    f"Repository: {repo_id}; pipeline: {repo.get('pipeline_tag') or 'unspecified'}; "
                    f"likes: {repo.get('likes', 0)}; downloads: {repo.get('downloads', 0)}. "
                    "Trending status is not a release date or quality measurement.")
        item = _item(repo_id, "https://huggingface.co/" + repo_id, now,
                     evidence, source_id, now, window, max_chars,
                     score=int(repo.get("likes") or 0))
        if item:
            item["published_at"] = None
            item["observed_at"] = now.isoformat().replace(UTC_SUFFIX, "Z")
            item["time_basis"] = "trending_observation"
            item["evidence_kind"] = "model_metadata"
            item["category"] = "model"
            items.append(item)
    return items


def _collect_swebench(source: dict, source_id: str, now: datetime, fetch, limit: int, max_bytes: int, max_chars: int, window: int, issues: list[dict]) -> list[dict]:
    items = []
    data_url = "https://raw.githubusercontent.com/SWE-bench/swe-bench.github.io/master/data/leaderboards.json"
    leaderboards = _json(fetch, data_url, max_bytes).get("leaderboards", [])
    verified = next((board for board in leaderboards if board.get("name") == "Verified"), None)
    if verified is None:
        raise ValueError("SWE-bench Verified leaderboard is missing")
    recent = sorted(verified.get("results", []), key=lambda row: row.get("date", ""), reverse=True)
    for row in recent[:max(limit * 3, limit)]:
        name = row.get("name", "")
        score = row.get("resolved")
        published = _date(row.get("date"))
        if not name or not isinstance(score, (int, float)):
            continue
        evidence = (f"SWE-bench Verified submission dated {row['date']}: "
                    f"{name} resolved {score:g}% of tasks. "
                    "This is a submitted agent result, not an isolated model score.")
        item = _item("SWE-bench Verified: " + name,
                     "https://www.swebench.com/", published, evidence,
                     source_id, now, window, max_chars, score=int(score))
        if item:
            item["urls"].append(data_url)
            item["category"] = "benchmark"
            item["time_basis"] = "submission"
            item["evidence_kind"] = "benchmark_result"
            items.append(item)
    return items


def _collect_hackernews(source: dict, source_id: str, now: datetime, fetch, limit: int, max_bytes: int, max_chars: int, window: int, issues: list[dict]) -> list[dict]:
    items = []
    ids = _json(fetch, "https://hacker-news.firebaseio.com/v0/topstories.json", max_bytes)[:limit]
    for story_id in ids:
        story = _json(fetch, f"https://hacker-news.firebaseio.com/v0/item/{story_id}.json", max_bytes)
        if not isinstance(story, dict) or story.get("dead") or story.get("deleted"):
            continue
        url = story.get("url") or f"https://news.ycombinator.com/item?id={story_id}"
        item = _item(story.get("title", ""), url, datetime.fromtimestamp(story["time"], timezone.utc),
                     story.get("text", ""), source_id, now, window, max_chars,
                     score=int(story.get("score", 0)), discussion_count=int(story.get("descendants", 0)))
        if item:
            item["discussion_url"] = f"https://news.ycombinator.com/item?id={story_id}"
            item["urls"].append(item["discussion_url"])
            item["comment_ids"] = story.get("kids", [])[:int(source.get("max_comments", 5))]
            items.append(item)
    return items


def _try_reddit_fallback(source: dict, source_id: str, subreddit: str, exc: BaseException,
                         now: datetime, fetch, limit: int, max_bytes: int,
                         max_chars: int, window: int, issues: list[dict]) -> list[dict] | None:
    """Attempt search fallback for a subreddit; returns items or None if fallback fails."""
    fallback = source.get("search_fallback")
    query_template = fallback.get("query") if isinstance(fallback, dict) else None
    if not isinstance(query_template, str) or "{subreddit}" not in query_template:
        issues.append({"id": source_id, "kind": "degraded",
                       "reason": f"r/{subreddit}: {str(exc)[:120]}"})
        return None
    fallback_source = {"query": query_template.replace("{subreddit}", subreddit)}
    try:
        fallback_items = _collect_searxng(
            fallback_source, source_id, now, fetch, limit, max_bytes, max_chars, window, issues,
        )
    except (OSError, ValueError) as fallback_error:  # noqa: S5713
        issues.append({"id": source_id, "kind": "degraded",
                       "reason": (f"r/{subreddit}: direct API failed ({str(exc)[:60]}); "
                                  f"search fallback failed ({str(fallback_error)[:60]})")})
        return None
    if not fallback_items:
        issues.append({"id": source_id, "kind": "degraded",
                       "reason": f"r/{subreddit}: direct API failed; search fallback returned no dated results"})
        return None
    for item in fallback_items:
        item["evidence_kind"] = "reddit_search_snippet"
    issues.append({"id": source_id, "kind": "degraded",
                   "reason": (f"r/{subreddit}: direct API failed ({str(exc)[:80]}); "
                              "used search fallback")})
    return fallback_items


def _collect_reddit(source: dict, source_id: str, now: datetime, fetch, limit: int, max_bytes: int, max_chars: int, window: int, issues: list[dict]) -> list[dict]:  # noqa: S3776
    items = []
    for subreddit in source.get("subreddits", []):
        url = f"https://www.reddit.com/r/{subreddit}/top.json?t=day&limit={limit}"
        try:
            listing = _json(fetch, url, max_bytes)
        except (OSError, ValueError) as exc:  # noqa: S5713
            fallback_items = _try_reddit_fallback(
                source, source_id, subreddit, exc,
                now, fetch, limit, max_bytes, max_chars, window, issues,
            )
            if fallback_items:
                items.extend(fallback_items)
            continue
        items.extend(_reddit_items(listing, source, source_id, subreddit, now, limit,
                                   max_chars, window, issues))
    return items


def _reddit_items(listing: dict, source: dict, source_id: str, subreddit: str,
                  now: datetime, limit: int, max_chars: int, window: int,
                  issues: list[dict]) -> list[dict]:
    items = []
    rows = listing.get("data", {}).get("children", [])[:limit]
    for row in rows:
        item = _reddit_item(row.get("data", {}), source, source_id, subreddit,
                            now, max_chars, window, issues)
        if item:
            items.append(item)
    return items


def _reddit_item(post: dict, source: dict, source_id: str, subreddit: str,
                 now: datetime, max_chars: int, window: int,
                 issues: list[dict]) -> dict | None:  # noqa: S3776
    created_utc = post.get("created_utc")
    if not isinstance(created_utc, (int, float)) or created_utc <= 0:
        issues.append({"id": source_id, "kind": "degraded",
                       "reason": f"r/{subreddit}: item missing or invalid created_utc"})
        return None
    item = _item(post.get("title", ""), post.get("url", ""),
                 datetime.fromtimestamp(created_utc, timezone.utc),
                 post.get("selftext", ""), source_id, now, window, max_chars,
                 score=int(post.get("score", 0)), discussion_count=int(post.get("num_comments", 0)))
    if not item:
        return None
    item["discussion_url"] = "https://www.reddit.com" + post.get("permalink", "")
    if post.get("permalink"):
        item["urls"].append(item["discussion_url"])
    item["reddit_post_id"] = post.get("id", "")
    item["max_comments"] = int(source.get("max_comments", 5))
    return item


def _github_trending_item(repo: dict, source_id: str, now: datetime, window: int,
                          max_chars: int) -> dict | None:
    evidence = [repo["description"]] if repo["description"] else []
    evidence.extend(f"{label}: {repo[key]:,}" for key, label in (
        ("stars", "GitHub stars"), ("stars_today", "GitHub stars today")
    ) if repo[key] is not None)
    if repo["language"]:
        evidence.append("Language: " + repo["language"])
    item = _item(repo["path"].strip("/").replace("/", " / "),
                 "https://github.com" + repo["path"], now,
                 ". ".join(evidence), source_id, now, window, max_chars,
                 score=repo["stars_today"] or 0)
    if item:
        item["published_at"] = None
        item["observed_at"] = now.isoformat().replace(UTC_SUFFIX, "Z")
        item["time_basis"] = "trending_observation"
        item["programming_language"] = repo["language"]
        item["stars"] = repo["stars"]
        item["stars_today"] = repo["stars_today"]
        item["full_text_available"] = False
    return item


def _collect_github_notable_fallback(source: dict, source_id: str, now: datetime,
                                     fetch, limit: int, max_bytes: int,
                                     max_chars: int, window: int,
                                     issues: list[dict]) -> list[dict]:
    fallback = source["fallback"]
    query = (f'{fallback.get("query", "topic:ai")} '
             f'pushed:>={now.date() - timedelta(hours=window)} '
             f'stars:>={fallback.get("min_stars", 500)}')
    url = GITHUB_API_URL + "/search/repositories?" + urlencode(
        {"q": query, "sort": "stars", "per_page": limit}
    )
    items = []
    for repo in _json(fetch, url, max_bytes).get("items", [])[:limit]:
        pushed_at = _date(repo.get("pushed_at"))
        description = repo.get("description", "")
        if pushed_at:
            description += (". " if description else "") + "Last pushed: " + pushed_at.isoformat().replace(UTC_SUFFIX, "Z")
        item = _item(repo.get("full_name", ""), repo.get("html_url", ""),
                     pushed_at, description, source_id, now, window, max_chars,
                     score=int(repo.get("stargazers_count", 0)))
        if not item:
            continue  # pragma: no cover
        item["published_at"] = None
        item["observed_at"] = now.isoformat().replace(UTC_SUFFIX, "Z")
        item["last_pushed_at"] = pushed_at.isoformat().replace(UTC_SUFFIX, "Z") if pushed_at else None
        item["time_basis"] = "repository_update"
        item["evidence_kind"] = "repository_metadata"
        item["full_text_available"] = False
        items.append(item)
    issues.append({"id": source_id, "kind": "degraded",
                   "reason": "GitHub Trending unavailable; used search fallback"})
    return items


def _collect_github_trending(source: dict, source_id: str, now: datetime, fetch,
                             limit: int, max_bytes: int, max_chars: int, window: int,
                             issues: list[dict]) -> list[dict]:
    query = {"since": source.get("since", "daily")}
    if source.get("topic"):
        query["topic"] = source["topic"]
    url = "https://github.com/trending?" + urlencode(query)
    html = fetch(url, max_bytes).decode("utf-8", "replace")
    items = [item for item in (
        _github_trending_item(repo, source_id, now, window, max_chars)
        for repo in _trending_articles(html)[:limit]
    ) if item]
    fallback = source.get("fallback", {})
    if items or fallback.get("type") != "github_notable":
        return items
    return _collect_github_notable_fallback(source, source_id, now, fetch, limit,
                                            max_bytes, max_chars, window, issues)


def _curated_projects(markdown: str) -> dict[str, dict]:  # noqa: S3776  # noqa: S3776
    """Parse categorized GitHub project links from a curated-list README."""
    projects = {}
    category = "Projects"
    link_pattern = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
    for line in markdown.splitlines():
        heading = _markdown_heading(line)
        if heading:
            category = heading
            continue
        for match in link_pattern.finditer(line):
            title = plain(match.group(1))
            url = match.group(2).rstrip(".,;:")
            parsed = urlsplit(url)
            path = [part for part in parsed.path.split("/") if part]
            if (parsed.hostname != "github.com" or len(path) != 2
                    or path[0].lower() in {"topics", "collections", "orgs", "sponsors"}):
                continue
            try:
                project_url = canonical_url("https://github.com/" + "/".join(path))
            except ValueError:  # pragma: no cover
                continue  # pragma: no cover
            cleaned = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", line)
            target_url = url
            cleaned = link_pattern.sub(
                lambda link, target=target_url: "" if link.group(2) == target else link.group(1),
                cleaned,
            )
            cleaned = re.sub(r"^\s*[-*+]\s+", "", cleaned)
            description = plain(re.sub(r"[`*_~|]", " ", cleaned))
            description = re.sub(r"\s+", " ", description).strip(" -:")
            if not title or title.lower() in {"readme", "source", "here"}:
                continue  # pragma: no cover
            projects[project_url] = {
                "title": title[:300], "url": project_url,
                "category": category[:160], "description": description[:1200],
            }
    return projects


def _curated_developments(markdown: str) -> dict[str, dict]:
    """Parse dated source-backed rows under a Recent Developments section."""
    updates = {}
    in_section = False
    link_pattern = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
    for line in markdown.splitlines():
        heading = _markdown_heading(line)
        if heading:
            in_section = "recent developments" in heading.lower()
            continue
        if not in_section or not line.strip().startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) < 3 or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", cells[0]):
            continue
        event_date = cells[0]
        if _date(event_date) is None:
            continue  # pragma: no cover
        summary = cells[1]
        source_match = link_pattern.search(cells[2])
        if not summary or not source_match:
            continue  # pragma: no cover
        source_url = canonical_url(source_match.group(2).rstrip(".,;:"))
        clean_summary = plain(link_pattern.sub(lambda match: match.group(1), summary))
        clean_summary = re.sub(r"[`*_~]", "", clean_summary).strip()
        title = re.split(r"(?<=[.!?])\s+|:\s+", clean_summary, maxsplit=1)[0].strip(" .:")
        identity = source_url
        updates[identity] = {
            "title": title[:300] or clean_summary[:300], "url": source_url,
            "event_date": event_date, "summary": clean_summary[:1200],
        }
    return updates


def _curated_commit_pair(commits: object) -> tuple[str, str] | None:
    if not isinstance(commits, list):
        raise ValueError("invalid curated-list commit response")  # pragma: no cover
    if not commits:
        return None
    latest = commits[0].get("sha") if isinstance(commits[0], dict) else None
    oldest = commits[-1] if isinstance(commits[-1], dict) else {}
    parents = oldest.get("parents") or []
    previous = parents[0].get("sha") if parents and isinstance(parents[0], dict) else None
    valid_shas = all(isinstance(sha, str) and re.fullmatch(r"[0-9a-fA-F]{40}", sha)
                     for sha in (latest, previous))
    if not valid_shas:
        raise ValueError("curated-list commit history has no comparable parent")  # pragma: no cover
    return latest, previous


def _curated_readme_versions(repository: str, shas: tuple[str, str], fetch,
                             max_bytes: int) -> tuple[str, str, str]:
    latest, previous = shas
    raw_base = f"https://raw.githubusercontent.com/{repository}/"
    current = fetch(raw_base + latest + "/README.md", max_bytes).decode("utf-8", "replace")
    baseline = fetch(raw_base + previous + "/README.md", max_bytes).decode("utf-8", "replace")
    source_url = f"https://github.com/{repository}/blob/{latest}/README.md"
    return current, baseline, source_url


def _mark_curated_item(item: dict, now: datetime, readme_url: str, *,
                       category: str, subcategory: str, evidence_kind: str,
                       change_type: str, event_date: str | None = None) -> dict:
    item["published_at"] = None
    item["observed_at"] = now.isoformat().replace(UTC_SUFFIX, "Z")
    item["time_basis"] = "curation_window"
    item["evidence_kind"] = evidence_kind
    item["change_type"] = change_type
    item["category"] = category
    item["subcategory"] = subcategory
    item["urls"] = [item["url"], canonical_url(readme_url)]
    item["full_text_available"] = False
    if event_date:
        item["event_date"] = event_date
    return item


def _curated_update_items(current: dict, baseline: dict, source_id: str,
                          now: datetime, readme_url: str, max_chars: int,
                          window: int) -> list[dict]:
    items = []
    for identity, update in current.items():
        previous = baseline.get(identity)
        if previous == update:
            continue  # pragma: no cover
        evidence = f"Recent Developments entry dated {update['event_date']}: {update['summary']}"
        item = _item(update["title"], update["url"], now, evidence,
                     source_id, now, window, max_chars)
        if item:
            change = "added" if previous is None else "updated"
            items.append(_mark_curated_item(
                item, now, readme_url, category="release",
                subcategory="Recent Developments", evidence_kind="curated_update",
                change_type=change, event_date=update["event_date"],
            ))
    return items


def _curated_project_items(current: dict, baseline: dict, source: dict,
                           source_id: str, now: datetime, readme_url: str,
                           max_chars: int, window: int) -> list[dict]:
    items = []
    for url, project in current.items():
        previous = baseline.get(url)
        if previous == project:
            continue  # pragma: no cover
        change_type = "added" if previous is None else "updated"
        evidence = f"{change_type.title()} in curated list under {project['category']}."
        if project["description"]:
            evidence += " " + project["description"]
        item = _item(project["title"], url, now, evidence,
                     source_id, now, window, max_chars)
        if item:
            items.append(_mark_curated_item(
                item, now, readme_url, category=source.get("category", "project"),
                subcategory=project["category"], evidence_kind="curated_project",
                change_type=change_type,
            ))
    return items


def _collect_curated_readme(source: dict, source_id: str, now: datetime, fetch,
                            limit: int, max_bytes: int, max_chars: int, window: int,
                            issues: list[dict]) -> list[dict]:
    repository = source.get("repository", "")
    repository_parts = repository.split("/") if isinstance(repository, str) else []
    valid_repository = (
        len(repository_parts) == 2
        and all(part not in {".", ".."}
                and re.fullmatch(r"[A-Za-z0-9_.-]+", part)
                for part in repository_parts)
    )
    if not valid_repository:
        raise ValueError("invalid curated-list repository")
    cutoff = (now - timedelta(hours=window)).isoformat().replace(UTC_SUFFIX, "Z")
    commits_url = f"{GITHUB_API_URL}/repos/{repository}/commits?" + urlencode(
        {"path": "README.md", "since": cutoff, "per_page": 100}
    )
    commits = _json(fetch, commits_url, max_bytes)
    shas = _curated_commit_pair(commits)
    if shas is None:
        return []
    current_markdown, baseline_markdown, readme_url = _curated_readme_versions(
        repository, shas, fetch, max_bytes
    )
    current_projects = _curated_projects(current_markdown)
    baseline_projects = _curated_projects(baseline_markdown)
    current_updates = _curated_developments(current_markdown)
    baseline_updates = _curated_developments(baseline_markdown)
    items = _curated_update_items(current_updates, baseline_updates, source_id,
                                  now, readme_url, max_chars, window)
    items.extend(_curated_project_items(current_projects, baseline_projects, source,
                                        source_id, now, readme_url, max_chars, window))
    if len(commits) >= 100:
        issues.append({"id": source_id, "kind": "degraded",  # pragma: no cover
                       "reason": "GitHub commit history reached the response cap; changes may be incomplete"})
    if len(items) > limit:
        issues.append({"id": source_id, "kind": "degraded",  # pragma: no cover
                       "reason": f"curated-list changes truncated to source max_items ({limit})"})
    return items[:limit]


X_STATUS = re.compile(
    r"https?://(?:www\.)?(?:x|twitter)\.com/([a-z0-9_]+)/status/(\d{16,19})/?(?:[?#].*)?", re.I)
X_HANDLE = re.compile(r"\w{1,15}", re.ASCII)


def _story_url(url):
    match = X_STATUS.fullmatch(url)
    return f"https://x.com/{match[1].lower()}/status/{match[2]}" if match else url


def _x_posts(results, account, source_id, now, fetch, limit, max_chars, window, stats):
    stats.update(results=len(results), matching=0, stale=0, unverified=0, verified=0)
    posts = {}
    for result in results:
        if not isinstance(result, dict) or not isinstance(result.get("url"), str):
            continue
        match = X_STATUS.fullmatch(result["url"])
        if not match or match[1].lower() != account.lower():
            continue
        post_id = match[2]
        if post_id in posts:
            continue
        posts[post_id] = datetime.fromtimestamp(
            ((int(post_id) >> 22) + 1288834974657) / 1000, timezone.utc)
    stats["matching"] = len(posts)
    fresh = [key for key in posts if now - timedelta(hours=window) <= posts[key] <= now]
    stats["stale"] = len(posts) - len(fresh)
    items = []
    for key in sorted(fresh, key=int, reverse=True)[:2 * limit]:
        if len(items) == limit:
            break
        item = _fetch_x_post(account, key, posts[key], now, fetch, max_chars,
                             source_id, window, stats)
        if item is not None:
            items.append(item)
    stats["verified"] = len(items)
    stats["unchecked"] = len(fresh) - len(items) - stats["unverified"]
    return items


def _fetch_x_post(account, key, published, now, fetch, max_chars, source_id, window, stats):
    url = f"https://x.com/{account}/status/{key}"
    endpoint = "https://publish.twitter.com/oembed?" + urlencode({"url": url, "omit_script": "true"})
    try:
        embed = _json(fetch, endpoint, 100_000)
        author = embed.get("author_url", "") if isinstance(embed, dict) else ""
        if not isinstance(author, str) or not re.fullmatch(
                rf"https://(?:www\.)?(?:x|twitter)\.com/{re.escape(account)}/?", author, re.I):
            raise ValueError("account not confirmed")
        paragraph = re.search(r"<p\b[^>]*>(.*?)</p>", embed.get("html") or "", re.I | re.S)
        body = plain(paragraph[1]) if paragraph else ""
        if not body:
            raise ValueError("missing post text")
    except (OSError, ValueError, TypeError, http.client.HTTPException):
        stats["unverified"] += 1
        return None
    item = _item(body.splitlines()[0][:160], url, published, body, source_id, now, window, max_chars)
    item.update(primary_source="@" + account, evidence_kind="x_post")
    return item


def _x_author(post: dict) -> str:
    user = post.get("user")
    handle = user.get("screen_name") if isinstance(user, dict) else None
    return handle if isinstance(handle, str) and X_HANDLE.fullmatch(handle) else ""


def _x_reply_target(post: dict, parent_id: str, max_chars: int) -> dict:
    parent = post.get("parent")
    if not isinstance(parent, dict) or parent.get("id_str") != parent_id:
        parent = {}
    author = _x_author(parent)
    target = post.get("in_reply_to_screen_name")
    if isinstance(target, str) and X_HANDLE.fullmatch(target):
        if target.lower() != author.lower():
            parent = {}
        author = target
    text = parent.get("text")
    return {"author": "@" + author if author else "",
            "url": f"https://x.com/{author or 'i'}/status/{parent_id}",
            "text": " ".join(text.split())[:max_chars] if author and isinstance(text, str) else ""}


def _fetch_x_context(item: dict, fetch, max_chars: int) -> None:
    # oEmbed verifies the selected author's text but omits the reply relationship.
    match = X_STATUS.fullmatch(item["url"])
    if not match:
        return
    endpoint = f"https://cdn.syndication.twimg.com/tweet-result?id={match[2]}&lang=en&token=true"
    try:
        post = _json(fetch, endpoint, 100_000)
        if (not isinstance(post, dict) or post.get("id_str") != match[2]
                or _x_author(post).lower() != match[1].lower()):
            raise ValueError("unverified X embed")
        parent_id = post.get("in_reply_to_status_id_str")
        if parent_id is None:
            return
        if not isinstance(parent_id, str) or not re.fullmatch(r"[1-9]\d{0,19}", parent_id, re.ASCII) or parent_id == match[2]:
            raise ValueError("invalid X reply target")
    except (OSError, ValueError, http.client.HTTPException):
        item["x_context_issue"] = "Could not verify X reply context"
        return
    target = _x_reply_target(post, parent_id, max_chars)
    item["x_reply_to"] = target
    if target["url"] not in item["urls"]:
        item["urls"].append(target["url"])


def _collect_searxng(source: dict, source_id: str, now: datetime, fetch, limit: int, max_bytes: int, max_chars: int, window: int, issues: list[dict], stats=None) -> list[dict]:
    items = []
    endpoint = os.environ.get("AI_DIGEST_SEARCH_URL") or os.environ.get("SEARXNG_URL", "")
    if not endpoint:
        issues.append({"id": source_id, "kind": "unavailable", "reason": "search endpoint is not configured"})
        return items
    # Only an explicit loopback SearXNG endpoint is allowed to reach the private
    # local service. Search-result URLs and redirects still require public IPs.
    allow_loopback = urlsplit(endpoint).hostname == "127.0.0.1"

    def search(query):
        url = endpoint.rstrip("/") + "/search?" + urlencode({"q": query, "format": "json"})
        _public_url(url, allow_loopback=allow_loopback)
        if allow_loopback and getattr(fetch, "supports_loopback_search", False):
            return json.loads(fetch(url, max_bytes, allow_loopback=True))
        return _json(fetch, url, max_bytes)

    response = search(source["query"])
    if source.get("x_account"):
        return _collect_searxng_x_posts(source, source_id, now, fetch, limit, max_chars, window,
                                        response, search, stats, issues)
    for result in response.get("results", [])[:limit]:
        item = _item(result.get("title", ""), result.get("url", ""),
                     _date(result.get("publishedDate") or result.get("published_at")),
                     result.get("content", ""), source_id, now, window, max_chars)
        if item:
            item["full_text_available"] = False
            items.append(item)
    return items


def _collect_searxng_x_posts(source, source_id, now, fetch, limit, max_chars, window,
                             response, search, stats, issues):
    stats = stats if stats is not None else {}
    stats["unresponsive_engines"] = len(response.get("unresponsive_engines") or [])
    account = source["x_account"]
    results = response.get("results", [])
    items = _x_posts(results, account, source_id, now, fetch, limit, max_chars, window, stats)
    if stats["matching"] == stats["stale"]:
        # Search engines take calendar dates. Include the boundary day and check exact post times in _x_posts.
        after = (now - timedelta(hours=window, days=1)).date()
        dated = search(f"site:x.com/{account}/status after:{after}")
        dated_results = dated.get("results", [])
        stats["dated_results"] = len(dated_results)
        stats["unresponsive_engines"] = max(stats["unresponsive_engines"],
                                           len(dated.get("unresponsive_engines") or []))
        items = _x_posts(results + dated_results, account, source_id, now, fetch,
                         limit, max_chars, window, stats)
    if not items or stats["unverified"] or stats["unresponsive_engines"]:
        degraded = stats["unverified"] or stats["unresponsive_engines"]
        issues.append({"id": source_id, "kind": "degraded" if degraded else "empty",
                       "reason": ", ".join(f"{key}={value}" for key, value in stats.items())})
    return items


LAST30DAYS_PROVIDERS = ("reddit", "hackernews")
LAST30DAYS_STATES = {"ok", "no-results", "partial", "rate-limited", "auth-failed", "payment-required",
                     "unreachable", "timeout", "schema-drift", "skipped-unconfigured", "error"}


def _last30days_export(source, now, window, max_bytes):
    script = Path(os.environ.get("AI_DIGEST_LAST30DAYS_SCRIPT", ""))
    if not script.is_absolute() or not script.is_file():
        raise FileNotFoundError("last30days script missing")
    cmd = [os.environ.get("AI_DIGEST_LAST30DAYS_PYTHON", sys.executable), "-I", "-B", str(script),
           "--research-only", "--no-research-persistence", "--no-browser-cookies", "--emit=json", "--quick",
           "--search=" + ",".join(LAST30DAYS_PROVIDERS), f"--days={math.ceil(window / 24)}",
           f"--as-of={now.date().isoformat()}"]
    if source.get("subreddits"):
        cmd.append("--subreddits=" + ",".join(source["subreddits"]))
    with tempfile.TemporaryDirectory() as home, tempfile.TemporaryFile() as output:
        # A fresh HOME would otherwise download a Rust worker on every scheduled run.
        env = {"HOME": home, "PATH": home, "LAST30DAYS_SKIP_KEYCHAIN": "1", "LAST30DAYS_ENGINE": "python",
               "LAST30DAYS_SCHEDULED_RUN": "1", "FROM_BROWSER": "off", "LANG": "C.UTF-8"}
        subprocess.run(cmd + ["--", source["query"]], cwd=home, env=env, stdin=subprocess.DEVNULL,
                       stdout=output, stderr=subprocess.DEVNULL, timeout=60, check=True)
        if output.tell() > max_bytes:
            raise ValueError("last30days response too large")
        output.seek(0)
        return json.load(output)


def _last30days_item(row, now, window, max_chars):
    if not isinstance(row, dict) or row.get("source") not in LAST30DAYS_PROVIDERS:
        return None
    if not all(isinstance(row.get(k), str) and row[k].strip() for k in
               ("url", "title", "summary", "published_at")):
        return None
    date = row["published_at"]
    item = _item(row["title"], row["url"], _date(date), row["summary"], row["source"], now, window, max_chars)
    if item:
        item["evidence_kind"] = "community_discussion"
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
            item["published_at"] = None
            item["published_date"] = date
    return item


def _last30days_status(reports, provider):
    states = {report["source_status"].get(provider) for report in reports}
    if len(states) == 1:
        status = states.pop()
        return status if status in LAST30DAYS_STATES else "unknown"
    return "ok" if states <= {"ok", "no-results"} else "partial"


def _last30days_items(reports, now, window, max_chars, limit):
    items = []
    # Preserve upstream ranking and give each topic in a comparison a turn.
    for group in zip_longest(*(r["results"] for r in reports)):
        for row in group:
            item = _last30days_item(row, now, window, max_chars)
            if not item:
                continue
            items.append(item)
            if len(items) == limit:
                return items
    return items


def _collect_last30days(source, source_id, now, fetch, limit, max_bytes, max_chars, window, issues, stats):
    try:
        data = _last30days_export(source, now, window, max_bytes)
        reports = [r["report"] for r in data["reports"]] if data.get("comparison") else [data]
        if not reports or any(r["schema_version"] != "1.4" or not isinstance(r["results"], list) for r in reports):
            raise ValueError("unexpected last30days export")
        stats.update({provider: _last30days_status(reports, provider) for provider in LAST30DAYS_PROVIDERS})
        if any(state not in {"ok", "no-results"} for state in stats.values()):
            reason = ", ".join(f"{provider}={state}" for provider, state in stats.items())
            issues.append({"id": source_id, "kind": "degraded", "reason": reason})
        return _last30days_items(reports, now, window, max_chars, limit)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, AttributeError, TypeError) as exc:
        status = "error"
        if isinstance(exc, FileNotFoundError):
            status = "unavailable"
        elif isinstance(exc, subprocess.TimeoutExpired):
            status = "timeout"
        stats["engine"] = status
        issues.append({"id": source_id, "kind": "failed", "reason": f"last30days {status} ({type(exc).__name__})"})
        return []


SOURCE_COLLECTORS = {
    "last30days": _collect_last30days,
    "rss": _collect_rss,
    "arxiv": _collect_arxiv,
    "hf_papers": _collect_hf_papers,
    "hf_trending": _collect_hf_trending,
    "swebench": _collect_swebench,
    "hackernews": _collect_hackernews,
    "reddit": _collect_reddit,
    "github_trending": _collect_github_trending,
    "curated_readme": _collect_curated_readme,
    "searxng": _collect_searxng,
}


def _source(source: dict, defaults: dict, now: datetime, fetch, stats=None) -> tuple[list[dict], list[dict]]:
    source_id = source["id"]
    kind = source["type"]
    limit = int(source.get("max_items", defaults.get("max_items", 25)))
    max_bytes = int(defaults.get("max_response_bytes", 5_242_880))
    max_chars = int(defaults.get("max_summary_chars", DEFAULT_SUMMARY_CHARS))
    window = int(defaults.get("window_hours", 24))
    issues = []
    collector = SOURCE_COLLECTORS.get(kind)
    if collector is None:
        raise ValueError("unknown source type: " + str(kind))
    if source.get("audio_only_modes"):
        mode = defaults.get("mode", "daily")
        source = {**source, "audio_only": mode in source["audio_only_modes"]}
    args = (source, source_id, now, fetch, limit, max_bytes, max_chars, window, issues)
    if source.get("x_account") or kind == "last30days":
        items = collector(*args, stats=stats if stats is not None else {})
    else:
        items = collector(*args)
    if not items and not (kind in {"searxng", "last30days"} and issues):
        issues.append({"id": source_id, "kind": "empty", "reason": "no items in window"})
    for item in items:
        item.setdefault("category", source.get("category", "news"))
        if source.get("primary_source") and defaults.get("mode", "daily") == "daily":
            item["primary_source"] = source["primary_source"]
    return items, issues


def _title_words(title: str) -> set[str]:
    return {word for word in re.findall(r"[\w-]{4,}", title.lower()) if word not in STOP_WORDS}


def _topic_words(topic: str) -> set[str]:
    return set(re.findall(r"[\w-]{2,}", topic.lower()))


def _deduplicate(items: list[dict], *, defer_x_titles: bool = False) -> list[dict]:
    by_url = {}
    by_title = []
    for item in items:
        check_title = not defer_x_titles or item.get("evidence_kind") != "x_post"
        match = by_url.get(item["url"])
        if match is None and check_title:
            match = _duplicate_match(item, by_title)
        if match is None:
            by_url[item["url"]] = item
            if check_title:
                by_title.append(item)
            continue
        _merge_duplicate(match, item)
    return list(by_url.values())


def _duplicate_match(item: dict, merged: list[dict]) -> dict | None:
    words = _title_words(item["title"])
    for existing in merged:
        if item.get("x_reply_to", {}).get("url") != existing.get("x_reply_to", {}).get("url"):
            continue
        existing_words = _title_words(existing["title"])
        union = words | existing_words
        if union and len(words & existing_words) / len(union) >= 0.6:
            return existing
    return None


def _merge_duplicate(match: dict, item: dict) -> None:
    match["source_ids"] = sorted(set(match["source_ids"] + item["source_ids"]))
    match["urls"] = sorted(set(match["urls"] + item["urls"]))
    match["score"] += item["score"]
    match["discussion_count"] += item["discussion_count"]
    if not match.get("primary_source") and len(item["evidence"]) > len(match["evidence"]):
        match["evidence"] = item["evidence"]
        match["full_text_available"] = item["full_text_available"]
        _merge_duplicate_metadata(match, item)
    for key in ("comment_ids", "reddit_post_id", "max_comments", "discussion_url"):
        if key in item and key not in match:
            match[key] = item[key]


def _merge_duplicate_metadata(match: dict, item: dict) -> None:
    for key in ("published_at", "published_date", "listed_at", "observed_at", "last_pushed_at"):
        if item.get(key) is not None:
            match[key] = item[key]
    if item.get("published_at") or item.get("listed_at") or not (
            match.get("published_at") or match.get("listed_at")):
        if "time_basis" in item:
            match["time_basis"] = item["time_basis"]
        else:
            match.pop("time_basis", None)
    for key in ("evidence_kind", "category"):
        if key in item:
            match[key] = item[key]


def _importance(item: dict, now: datetime, window_hours: int) -> float:
    curated_at = item.get("observed_at") if item.get("time_basis") == "curation_window" else None
    published = _date(item.get("listed_at") or item.get("published_at") or item.get("published_date") or curated_at)
    age_hours = max(0, (now - published).total_seconds() / 3600) if published else window_hours
    freshness = 10 * max(0, 1 - age_hours / window_hours)
    popularity = 2 * min(6, math.log1p(max(0, item["score"])))
    discussion = 2 * min(6, math.log1p(max(0, item["discussion_count"])))
    curated_update = 5 if item.get("evidence_kind") == "curated_update" else 0
    return freshness + popularity + discussion + curated_update + 10 * (len(item["source_ids"]) - 1)


def _select_items(items: list[dict], limit: int, mode: str, now: datetime,  # noqa: S3776
                  window_hours: int, *, history: list[dict] | None = None, selection=None) -> list[dict]:
    from feedback import preference_bonus
    from selection import rank_daily, source_limit

    bonuses = {id(item): preference_bonus(item, history or []) for item in items}
    ranked = sorted(items, key=lambda item: (
        -(_importance(item, now, window_hours) + bonuses[id(item)]),
        item["title"]))
    selected, counts = [], {}
    max_per_source = source_limit(limit)
    reserve_exploration = bool(history) and limit > 1
    main_limit = limit - int(reserve_exploration)
    if mode == "weekly":
        _select_weekly_categories(ranked, selected, counts, limit, max_per_source)
        main_limit = max(main_limit, len(selected))
    for item in ranked:
        if len(selected) >= main_limit:
            break
        if item in selected:
            continue
        primary = item["source_ids"][0]
        if not _source_capacity_available(item, ranked, selected, counts, max_per_source):
            continue
        selected.append(item)
        counts[primary] = counts.get(primary, 0) + 1
    if reserve_exploration and len(selected) < limit:
        by_base = sorted(items, key=lambda item: (-_importance(item, now, window_hours),
                                                  item["title"]))
        for candidates in ([item for item in by_base if abs(bonuses[id(item)]) < 0.5], by_base):
            if len(selected) >= limit:  # pragma: no cover - second iteration only if no candidate found, but len(selected) unchanged
                break
            candidate = next((item for item in candidates if item not in selected
                              and _source_capacity_available(item, ranked, selected, counts,
                                                             max_per_source)), None)
            if candidate is not None:
                selected.append(candidate)
                primary = candidate["source_ids"][0]
                counts[primary] = counts.get(primary, 0) + 1
                break
    if mode == "daily" and selection is not None:
        baseline = [item["url"] for item in selected]
        picked = set(baseline)
        ordered = selected + [item for item in ranked if item["url"] not in picked]
        selected, method = rank_daily(ordered, limit, history or [], diagnostics=selection)
        selection.update(method=method, baseline_urls=baseline,
                         primary=sum(bool(i.get("primary_source")) for i in selected))
    return selected


def _select_weekly_categories(ranked: list[dict], selected: list[dict],
                              counts: dict[str, int], limit: int,
                              max_per_source: int) -> None:
    for category in ("research", "podcast", "benchmark"):
        candidate = next((item for item in ranked
                          if item.get("category") == category and item not in selected
                          and _source_capacity_available(item, ranked, selected, counts,
                                                          max_per_source)), None)
        if candidate is not None and candidate not in selected and len(selected) < limit:
            selected.append(candidate)
            primary = candidate["source_ids"][0]
            counts[primary] = counts.get(primary, 0) + 1


def _source_capacity_available(item: dict, ranked: list[dict], selected: list[dict],
                               counts: dict[str, int], max_per_source: int) -> bool:
    primary = item["source_ids"][0]
    return counts.get(primary, 0) < max_per_source or not any(
        counts.get(other["source_ids"][0], 0) < max_per_source
        for other in ranked if other not in selected)


def _collect_sources(sources: list[dict], defaults: dict, now: datetime, fetch, stats=None) -> tuple[list[dict], list[dict]]:
    raw, issues = [], []
    with ThreadPoolExecutor(max_workers=min(6, max(1, len(sources)))) as pool:
        futures = {pool.submit(_source, source, defaults, now, fetch,
                               stats.get(source["id"]) if stats is not None else None): source
                   for source in sources}
        for future in as_completed(futures):
            source = futures[future]
            try:
                items, source_issues = future.result()
                raw.extend(items)
                issues.extend(source_issues)
            except (ValueError, KeyError, TypeError, AttributeError, IndexError,
                    OverflowError, ET.ParseError, OSError, http.client.HTTPException) as exc:  # noqa: S5713
                issues.append({"id": source.get("id", "unknown"), "kind": "failed", "reason": str(exc)[:160]})
    return raw, issues


def _hydrate_x_posts(items: list[dict], defaults: dict, fetch) -> None:
    """Bound reply lookups before ranking. Older posts must stand on their own."""
    from selection import MAX_GROUP_CANDIDATES

    posts = [item for item in items if item.get("evidence_kind") == "x_post"]
    if not posts:
        return
    posts.sort(key=lambda item: item.get("published_at", ""), reverse=True)
    for item in posts[MAX_GROUP_CANDIDATES:]:
        item["x_context_issue"] = "X reply context lookup limit reached"
    max_chars = int(defaults.get("max_summary_chars", DEFAULT_SUMMARY_CHARS))
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(_fetch_x_context, item, fetch, max_chars)
                   for item in posts[:MAX_GROUP_CANDIDATES]]
        for future in futures:
            future.result()


def _fetch_discussions(item: dict, fetch) -> None:
    for comment_id in item.pop("comment_ids", []):
        try:
            if not isinstance(comment_id, int) or comment_id <= 0:
                raise ValueError("invalid comment_id")
            comment_url = f"https://hacker-news.firebaseio.com/v0/item/{comment_id}.json"
            _public_url(comment_url)
            comment = _json(fetch, comment_url, 100_000)
            body = plain(comment.get("text", ""))[:400]
            if body:
                item["discussion_excerpts"].append({"source_id": "hackernews", "text": body})
        except (OSError, http.client.HTTPException, ValueError, TypeError) as exc:  # noqa: S5713
            item["discussion_issue"] = f"Hacker News comment {comment_id} unavailable: {exc}"
    reddit_id = item.pop("reddit_post_id", "")
    max_comments = min(5, item.pop("max_comments", 5))
    if reddit_id:
        _fetch_reddit_comments(item, reddit_id, max_comments, fetch)


def _fetch_reddit_comments(item: dict, reddit_id: str, max_comments: int, fetch) -> None:
    try:
        reddit_url = f"https://www.reddit.com/comments/{reddit_id}.json?limit={max_comments}&sort=top"
        _public_url(reddit_url)
        discussion = _json(fetch, reddit_url, 500_000)
        for row in discussion[1].get("data", {}).get("children", [])[:max_comments]:
            body = plain(row.get("data", {}).get("body", ""))[:400]
            if row.get("kind") == "t1" and body:
                item["discussion_excerpts"].append({"source_id": "reddit", "text": body})
    except (OSError, http.client.HTTPException, ValueError, KeyError, IndexError, TypeError) as exc:  # noqa: S5713
        item["discussion_issue"] = f"Reddit comments unavailable: {str(exc)[:120]}"


def _read_article(item: dict, defaults: dict, fetch) -> None:  # noqa: S3776
    if item.get("evidence_kind") == "community_discussion":
        return
    parsed = urlsplit(item["url"])
    if parsed.hostname == "github.com":
        parts = parsed.path.strip("/").split("/")
        if len(parts) == 2 and all(re.fullmatch(r"[A-Za-z0-9_.-]+", part) for part in parts):
            try:
                url = f"{GITHUB_API_URL}/repos/{parts[0]}/{parts[1]}/readme"
                response = _json(fetch, url, min(int(defaults.get("max_response_bytes", 5_242_880)), 2_000_000))
                if response.get("encoding") != "base64" or not isinstance(response.get("content"), str):
                    raise ValueError("repository README has no readable content")
                encoded = re.sub(r"\s+", "", response["content"])
                readme = base64.b64decode(encoded, validate=True).decode("utf-8", "replace")
                readme = re.sub(r"```.*?```", " ", readme, flags=re.S)
                readme = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", readme)
                readme = plain(readme)
                if len(readme) < 40:
                    raise ValueError("repository README is too short")
                item["evidence"] = (item.get("evidence", "") + "\nRepository README excerpt: " + readme)[
                    :int(defaults.get("max_article_chars", 4500))]
                item["evidence_kind"] = "repository_readme"
            except (OSError, http.client.HTTPException, ValueError, TypeError, AttributeError, binascii.Error) as exc:  # noqa: S5713
                item["read_issue"] = f"repository README unavailable: {str(exc)[:100]}"
        return
    if (item["full_text_available"] or item.get("evidence_kind") in
            {"abstract", "benchmark_result", "model_metadata", "show_notes", "reddit_search_snippet", "x_post"}):
        return
    try:
        body = fetch(item["url"], min(int(defaults.get("max_response_bytes", 5_242_880)), 2_000_000))
        if body.startswith(b"%PDF"):
            raise ValueError("PDF article is not supported")
        html = body.decode("utf-8", "replace")
        article, region_found = article_plain(html)
        article = article[:int(defaults.get("max_article_chars", 4500))]
        if len(article) >= 400 and region_found:
            item["evidence"] = article
            item["full_text_available"] = True
        elif len(article) >= 400 and re.search(r"<body\b", html, re.I):
            item["evidence"] = article
            item["evidence_kind"] = "page_text"
        else:
            item["read_issue"] = "article body unavailable or too short"
    except (OSError, http.client.HTTPException, ValueError) as exc:  # noqa: S5713
        item["read_issue"] = str(exc)[:120]


def collect(config: dict, *, now: datetime | None = None, fetch=None,  # noqa: S3776
            window_hours: int | None = None, limit: int | None = None, topic: str = "",
            mode: str = "daily", history: list[dict] | None = None,
            seen_items: list[dict] | None = None) -> dict:  # noqa: S3776
    if fetch is None:
        fetch = http_fetch
    if config.get("version") != 1 or not isinstance(config.get("sources"), list):
        raise ValueError("invalid sources.json schema")
    if mode not in {"daily", "weekly"}:
        raise ValueError("unknown digest mode")
    now = now or datetime.now(timezone.utc)
    defaults = dict(config.get("defaults", {}))
    defaults["mode"] = mode
    profile = config.get("profiles", {}).get(mode, {})
    defaults["window_hours"] = (window_hours if window_hours is not None else
                                 int(profile.get("window_hours", defaults.get("window_hours", 24))))
    limit = limit if limit is not None else int(profile.get("limit", defaults.get("limit", 5)))
    timeout = int(defaults.get("request_timeout_s", 12))
    if not 1 <= defaults["window_hours"] <= 720 or not 1 <= limit <= 20 or not 1 <= timeout <= 30:
        raise ValueError("window or limit outside supported range")
    if fetch is http_fetch:
        def fetch(url: str, max_bytes: int, *, allow_loopback: bool = False) -> bytes:
            return http_fetch(url, max_bytes, timeout=timeout, allow_loopback=allow_loopback)
        fetch.supports_loopback_search = True
    sources = [source for source in config["sources"] if mode in source.get("modes", ["daily"])]
    source_stats = {s["id"]: {} for s in sources if s.get("x_account")}
    research_stats = {}
    subreddits = next((s.get("subreddits", []) for s in config["sources"] if s.get("type") == "reddit"), [])
    for index, source in enumerate(sources):
        if source.get("type") == "last30days":
            sources[index] = {**source, "query": topic or source["query"], "subreddits": subreddits}
            research_stats[source["id"]] = {}
    requests = _RequestLog(fetch)
    raw, issues = _collect_sources(sources, defaults, now, requests, {**source_stats, **research_stats})
    candidate_links = len({url for item in raw for url in item["urls"]})
    in_window = len(raw)
    if topic:
        words = _topic_words(topic)
        raw = [item for item in raw if words & _topic_words(item["title"] + " " + item["evidence"])]
    # Check X posts independently before similar titles can hide another
    # author's reply or an article from a different source.
    if mode == "daily":
        raw.sort(key=lambda item: (not bool(item.get("primary_source")), item["url"]))
    defer_x_titles = mode == "daily" and any(item.get("evidence_kind") == "x_post" for item in raw)
    merged = _deduplicate(raw, defer_x_titles=defer_x_titles)
    previously_sent = seen_items or []
    sent_urls = {_story_url(item["url"]) for item in previously_sent}
    fresh = [item for item in merged
             if not any(_story_url(url) in sent_urls for url in item["urls"])
             and _duplicate_match(item, previously_sent) is None]
    _hydrate_x_posts(fresh, defaults, requests)
    repeated = len(merged) - len(fresh)
    selection = {"x_filtered": 0} if mode == "daily" else {}
    if defer_x_titles:
        from selection import relevant_candidates

        fresh = _deduplicate(relevant_candidates(fresh, selection))
    selected = _select_items(fresh, limit, mode, now, defaults["window_hours"],
                             history=history, selection=selection)
    for account_id, counters in source_stats.items():
        counters["selected"] = sum(account_id in item["source_ids"] for item in selected)
    # Context links are citations, not additional stories selected for this issue.
    selected_links = len({url for item in selected for url in item["urls"]
                          if url != item.get("x_reply_to", {}).get("url")})
    for item in selected:
        _fetch_discussions(item, requests)
        _read_article(item, defaults, requests)
    request_report = {"candidate_links": candidate_links,
                      "selected_links": selected_links,
                      "requested_urls": len(requests.urls), "by_host": dict(sorted(requests.by_host.items()))}
    request_report.update(research_stats)
    return {"schema_version": 1, "mode": mode, "generated_at": now.isoformat().replace(UTC_SUFFIX, "Z"),
            "window_hours": defaults["window_hours"], "limit": limit, "topic": topic or None,
            "items": selected, "source_stats": source_stats, "selection": selection,
            "request_report": request_report,
            "source_issues": sorted(issues, key=lambda issue: issue["id"]),
            "stats": {"fetched": in_window, "after_dedup": len(fresh) + repeated + selection.get("x_filtered", 0),
                      "repeated_excluded": repeated, "returned": len(selected)}}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sources", type=Path, default=Path(__file__).with_name("sources.json"))
    parser.add_argument("--state-dir", type=Path, default=Path(os.environ.get("AI_DIGEST_STATE_DIR", "~/.hermes/ops/news")).expanduser())
    parser.add_argument("--window-hours", type=int)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--topic", default="")
    parser.add_argument("--mode", choices=("daily", "weekly"), default="daily")
    parser.add_argument("--run-id", help="Execution ID assigned by the managed cron scheduler")
    args = parser.parse_args(argv)
    if args.run_id is not None and not re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{8}", args.run_id):
        parser.error("invalid run ID")
    started = time.monotonic()
    run_id = args.run_id or datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8]
    try:
        config = json.loads(args.sources.read_text())
        from feedback import FeedbackStore, owner_for_digest_jobs
        import sqlite3

        hermes_home = Path(os.environ.get("HERMES_HOME", "~/.hermes")).expanduser()
        owner = owner_for_digest_jobs(hermes_home / "cron" / "jobs.json")
        feedback_path = args.state_dir / "feedback.db"
        run_now = datetime.now(timezone.utc)
        cooldown_hours = int(config.get("defaults", {}).get("repeat_cooldown_hours", 168))
        if not 1 <= cooldown_hours <= 720:
            raise ValueError("repeat cooldown outside supported range")
        history, seen_items = [], []
        feedback_issue = None
        if owner and feedback_path.is_file():
            try:
                store = FeedbackStore(feedback_path)
                history = store.history(owner)
                seen_items = store.recently_sent_items(
                    owner, (run_now - timedelta(hours=cooldown_hours)).isoformat())
            except (sqlite3.DatabaseError, OSError, ValueError):
                feedback_issue = {"id": "feedback", "kind": "degraded",
                                  "reason": "stored ratings or delivery history unavailable; used base ranking"}
        result = collect(config, now=run_now, window_hours=args.window_hours, limit=args.limit,
                         topic=args.topic, mode=args.mode, history=history,
                         seen_items=seen_items)
        if feedback_issue:
            result["source_issues"].append(feedback_issue)
        if result.get("selection"):
            if feedback_issue:
                result["selection"]["method"] = "history_unavailable"
            elif not owner:
                result["selection"]["method"] = "no_owner"
        result["run_id"] = run_id
        args.state_dir.mkdir(mode=0o750, parents=True, exist_ok=True)
        output = args.state_dir / f"raw-{run_id}.json"
        with output.open("x", encoding="utf-8") as stream:
            json.dump(result, stream, ensure_ascii=False, indent=2)
        exit_code = 0 if result["items"] else 3
        selection = result.get("selection", {})
        with (args.state_dir / "runs.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"ts": result["generated_at"], "run_id": run_id, "event": "collect",
                                     "selection": {key: selection[key] for key in ("method", "fallback_reason", "x_filtered")
                                                   if key in selection},
                                     "returned": len(result["items"]), "source_issues": result["source_issues"],
                                     "exit_code": exit_code, "duration_s": round(time.monotonic() - started, 2)}) + "\n")
        print(output)
        return exit_code
    except (OSError, ValueError, TypeError) as exc:  # noqa: S5713
        print(f"collection failed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
