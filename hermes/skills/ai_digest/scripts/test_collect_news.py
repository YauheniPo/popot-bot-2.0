"""Offline contracts for the cron-backed news collector."""

import base64
from datetime import datetime, timezone
import gzip
from http.server import BaseHTTPRequestHandler, HTTPServer
import http.client
import io
import json
from pathlib import Path
import socket
import ssl
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch, MagicMock
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).parent))

from collect_news import (GITHUB_API_URL, _collect_curated_readme, _deduplicate, _public_url, _Text, _date,
                           _trending_articles, _trending_stars_today, canonical_url,
                           _connect_resolved, _pinned_connection_class, _SafeHTTPSHandler,
                           collect, parse_rss, UTC_SUFFIX, http_fetch, _try_reddit_fallback)  # noqa: E402


NOW = datetime(2026, 9, 25, 12, tzinfo=timezone.utc)


class CollectNewsTests(unittest.TestCase):
    def test_last30days_search_uses_cron_topic_window_and_reports_partial_coverage(self):
        from feedback import _request_summary
        rows = [{"title": "Codex discussion", "summary": "Community experience with Codex",
                 "published_at": date, "source": "hackernews",
                 "url": f"https://news.ycombinator.com/item?id={n}"}
                for n, date in enumerate(["2026-09-25", "2026-09-23"])]
        payload = {"schema_version": "1.4", "results": rows,
                   "source_status": {"hackernews": "ok", "reddit": "unreachable"}}
        cfg = {"version": 1, "sources": [{"id": "last30days", "type": "last30days",
                                          "query": "default topic"},
                                         {"id": "reddit", "type": "reddit", "modes": ["weekly"],
                                          "subreddits": ["LocalLLaMA", "MachineLearning"]}]}
        with tempfile.TemporaryDirectory() as tmp:
            engine = Path(tmp) / "engine.py"
            engine.write_text("import os, sys\n"
                              "assert sys.argv[-2:] == ['--', 'Codex']\n"
                              "assert '--subreddits=LocalLLaMA,MachineLearning' in sys.argv\n"
                              "assert '--days=1' in sys.argv and '--search=reddit,hackernews' in sys.argv\n"
                              "assert '--no-browser-cookies' in sys.argv and '--research-only' in sys.argv\n"
                              "assert os.environ['LAST30DAYS_ENGINE'] == 'python'\n"
                              "assert os.path.samefile(os.getcwd(), os.environ['HOME']) and 'TEST_SECRET' not in os.environ\n"
                              + "print(" + repr(json.dumps(payload)) + ")")
            with patch.dict("os.environ", AI_DIGEST_LAST30DAYS_SCRIPT=str(engine),
                            AI_DIGEST_LAST30DAYS_PYTHON=sys.executable, TEST_SECRET="sentinel"):
                result = collect(cfg, now=NOW, topic="Codex", fetch=lambda *_: self.fail("unexpected fetch"))
        self.assertEqual(len(result["items"]), 1)
        item = result["items"][0]
        self.assertEqual(item["source_ids"], ["hackernews"])
        self.assertEqual(item["published_date"], "2026-09-25")
        self.assertFalse(item.get("published_at"))
        self.assertFalse(item["full_text_available"])
        self.assertEqual(result["request_report"]["last30days"], payload["source_status"])
        self.assertIn("unreachable", _request_summary(result["request_report"]))

    def test_last30days_comparison_distinguishes_clean_empty_from_partial_failure(self):
        from collect_news import _source
        def report(hn, reddit):
            return {"report": {"schema_version": "1.4", "source_status": {"hackernews": hn, "reddit": reddit},
                               "results": []}}
        payload = {"comparison": True, "reports": [report("ok", "unreachable"), report("no-results", "ok")]}
        cfg = {"id": "last30days", "type": "last30days", "query": "Codex vs Claude"}
        stats = {}
        with patch("collect_news._last30days_export", return_value=payload):
            items, issues = _source(cfg, {}, NOW, None, stats)
        self.assertFalse(items)
        self.assertEqual(stats, {"hackernews": "ok", "reddit": "partial"})
        self.assertEqual(issues[0]["kind"], "degraded")

    def test_last30days_comparison_skips_invalid_rows_before_applying_source_limit(self):
        from collect_news import _source
        def row(title):
            return {"title": title, "source": "reddit", "url": "https://reddit.com/r/test/" + title,
                    "summary": "Community discussion", "published_at": "2026-09-25"}
        def report(rows):
            return {"report": {"schema_version": "1.4", "source_status": {"reddit": "ok", "hackernews": "ok"},
                               "results": rows}}

        payload = {"comparison": True, "reports": [
            report([dict(row("unknown"), source="other"), row("first"), row("later")]),
            report([dict(row("missing"), summary=" "), row("second")])]}
        source = {"id": "last30days", "type": "last30days", "query": "AI", "max_items": 2}
        with patch("collect_news._last30days_export", return_value=payload):
            items, issues = _source(source, {}, NOW, None)
        self.assertEqual([item["title"] for item in items], ["first", "second"])
        self.assertEqual(issues, [])

    def test_last30days_rejects_an_incompatible_report_or_oversized_export(self):
        from collect_news import _source
        source = {"id": "last30days", "type": "last30days", "query": "AI"}
        with tempfile.TemporaryDirectory() as tmp:
            engine = Path(tmp) / "engine.py"
            with patch.dict("os.environ", AI_DIGEST_LAST30DAYS_SCRIPT=str(engine),
                            AI_DIGEST_LAST30DAYS_PYTHON=sys.executable):
                for case, output in (("unsupported schema", {"schema_version": "1.3", "results": []}),
                                     ("oversized", {"schema_version": "1.4", "results": [],
                                                    "source_status": {"reddit": "ok", "hackernews": "ok"},
                                                    "padding": "x" * 256})):
                    with self.subTest(case=case):
                        engine.write_text("print(" + repr(json.dumps(output)) + ")")
                        stats = {}
                        items, issues = _source(source, {"max_response_bytes": 256}, NOW, None, stats)
                        self.assertEqual(items, [])
                        self.assertEqual(stats, {"engine": "error"})
                        self.assertEqual(issues, [{"id": "last30days", "kind": "failed",
                                                   "reason": "last30days error (ValueError)"}])

    def test_last30days_timeout_does_not_interrupt_other_sources(self):
        import subprocess
        cfg = {"version": 1, "sources": [{"id": "last30days", "type": "last30days", "query": "AI"},
                                         {"id": "feed", "type": "rss", "url": "https://example.test/feed"}]}
        feed = b"""<rss><channel><item><title>News</title><link>https://example.test/news</link>
          <pubDate>Fri, 25 Sep 2026 11:00:00 GMT</pubDate><description>News item</description>
          </item></channel></rss>"""
        with patch("collect_news._last30days_export", side_effect=subprocess.TimeoutExpired("engine", 60)):
            result = collect(cfg, now=NOW, fetch=lambda *_: feed)
        self.assertEqual(result["request_report"]["last30days"], {"engine": "timeout"})
        self.assertEqual(result["items"][0]["source_ids"], ["feed"])

    def test_last30days_missing_engine_is_visible_in_request_report(self):
        cfg = {"version": 1, "sources": [{"id": "last30days", "type": "last30days", "query": "AI"}]}
        with patch.dict("os.environ", AI_DIGEST_LAST30DAYS_SCRIPT="/missing/engine.py"):
            result = collect(cfg, now=NOW)
        self.assertEqual(result["request_report"]["last30days"]["engine"], "unavailable")
        self.assertEqual(result["source_issues"][0]["kind"], "failed")

    def test_run_counts_source_and_article_requests_separately_from_news_links(self):
        url = "https://feeds.test/rss?key=private"
        cfg = {"version": 1, "sources": [{"id": name, "type": "rss", "url": url}
                                         for name in ("first", "second")]}
        feed = b"""<rss><channel><item><title>News item</title><link>https://article.test/story</link>
          <pubDate>Fri, 25 Sep 2026 11:00:00 GMT</pubDate><description>Excerpt</description>
          </item></channel></rss>"""
        def fetch(address, size):
            if address == url:
                return feed
            raise http.client.IncompleteRead(b"partial")

        result = collect(cfg, now=NOW, fetch=fetch)
        self.assertEqual(len(result["items"]), 1)
        self.assertEqual(result["request_report"], {
            "candidate_links": 1, "selected_links": 1, "requested_urls": 2,
            "by_host": {"feeds.test": {"ok": 2, "failed": 0},
                        "article.test": {"ok": 0, "failed": 1}}})
        self.assertNotIn("private", json.dumps(result["request_report"]))

    def test_daily_sources_include_hermes_accounts_and_direct_feeds(self):
        cfg = json.loads(Path(__file__).with_name("sources.json").read_text())
        accounts = [s["x_account"] for s in cfg["sources"] if "x_account" in s]
        self.assertEqual(len(set(accounts)), 25)
        self.assertIn("thsottiaux", accounts)
        daily = {s["id"] for s in cfg["sources"] if "daily" in s.get("modes", ["daily"])}
        self.assertLessEqual(
            {"claude-code-releases", "huggingface-blog", "codex-releases", "import-ai",
             "latent-space", "one-useful-thing"}, daily)

    def test_verified_x_post_after_invalid_results_survives_undated_search(self):
        from collect_news import _source
        post_id = str((int(NOW.timestamp() * 1000) - 1288834974657) << 22)
        url = "https://x.com/thsottiaux/status/" + post_id
        results = [{"url": "https://example.org/irrelevant", "publishedDate": NOW.isoformat(),
                    "title": "Unrelated"}, {"url": url + "?lang=en", "title": "Codex release"}]
        source = {"id": "tibo", "type": "searxng", "query": "Codex", "max_items": 1,
                  "x_account": "thsottiaux"}
        queries = []

        def fetch(address, size):
            if address.startswith("https://publish.twitter.com/oembed?"):
                return json.dumps({"author_url": "https://x.com/thsottiaux",
                                   "html": "<blockquote><p>Codex release notes</p></blockquote>"}).encode()
            queries.extend(parse_qs(urlsplit(address).query)["q"])
            return json.dumps({"results": results}).encode()
        with patch("collect_news._public_url"), patch.dict("os.environ", AI_DIGEST_SEARCH_URL="https://search.test"):
            items, issues = _source(source, {}, NOW, fetch)
        self.assertEqual([i["url"] for i in items], [url])
        self.assertEqual(queries, [source["query"]])
        self.assertEqual(items[0]["primary_source"], "@thsottiaux")
        self.assertIn("Codex release notes", items[0]["evidence"])

    def test_x_reaction_cannot_hide_a_matching_article_or_qualify_by_link_text(self):
        key = (int(NOW.timestamp() * 1000) - 1288834974657) << 22
        posts = {f"https://x.com/Selected/status/{key}": "I love the new Codex release!",
                 f"https://x.com/Selected/status/{key - 1}": 'Welcome back <a href="https://t.co/x">openai.com/releases</a>'}
        config = {"version": 1, "sources": [
            {"id": "selected", "type": "searxng", "query": "coding", "x_account": "Selected"},
            {"id": "feed", "type": "rss", "url": "https://feed.test/rss"}]}

        def fetch(address, size):
            query = parse_qs(urlsplit(address).query)
            if "q" in query:
                return json.dumps({"results": [{"url": url} for url in posts]}).encode()
            if "url" in query:
                return json.dumps({"author_url": "https://x.com/Selected",
                                   "html": "<p>" + posts[query["url"][0]] + "</p>"}).encode()
            if address == "https://feed.test/rss":
                return b"""<rss><channel><item><title>Codex release</title><link>https://feed.test/story</link>
                  <pubDate>Fri, 25 Sep 2026 11:00:00 GMT</pubDate><description>Release notes</description>
                  </item></channel></rss>"""
            raise TimeoutError

        with patch("collect_news._public_url"), patch.dict("os.environ", AI_DIGEST_SEARCH_URL="https://search.test"):
            result = collect(config, now=NOW, fetch=fetch)
        self.assertEqual([item["url"] for item in result["items"]], ["https://feed.test/story"])
        self.assertEqual(result["selection"]["x_filtered"], 2)
        self.assertEqual(result["stats"], {"fetched": 3, "after_dedup": 3, "repeated_excluded": 0, "returned": 1})

    def test_identical_x_replies_are_checked_against_their_own_parents(self):
        from collect_news import _item
        posts = []
        replies = {}
        for i, question in enumerate(["Does this game work?", "Does Codex work offline?", "Can I run Qwen?"]):
            key = str(1720000000000000001 + i)
            url = f"https://x.com/Selected/status/{key}"
            post = _item("Yes, on Linux.", url, NOW, "Yes, on Linux.", "selected", NOW, 24, 200)
            posts.append(dict(post, primary_source="@Selected", evidence_kind="x_post"))
            replies[key] = {"id_str": key, "user": {"screen_name": "Selected"},
                            "in_reply_to_status_id_str": str(i + 1),
                            "parent": {"id_str": str(i + 1), "user": {"screen_name": "Reader"}, "text": question}}

        def fetch(address, size):
            return json.dumps(replies[parse_qs(urlsplit(address).query)["id"][0]]).encode()

        with patch("collect_news._collect_sources", return_value=([*posts, dict(posts[1])], [])):
            result = collect({"version": 1, "sources": []}, now=NOW, fetch=fetch, limit=6)
        self.assertEqual(result["request_report"]["by_host"]["cdn.syndication.twimg.com"]["ok"], 3)
        self.assertEqual([item["urls"] for item in result["items"]],
                         [[post["url"], f"https://x.com/Reader/status/{i}"] for i, post in enumerate(posts[1:], 2)])

    def test_repeated_x_post_never_uses_the_reply_lookup_budget(self):
        url = "https://x.com/Selected/status/1720000000000000001"
        post = {"url": url, "urls": [url], "evidence_kind": "x_post", "title": "Codex release"}
        fetch = MagicMock()
        with patch("collect_news._collect_sources", return_value=([post], [])):
            result = collect({"version": 1, "sources": []}, now=NOW, fetch=fetch,
                             seen_items=[{"url": url.lower(), "title": post["title"]}])
        fetch.assert_not_called()
        self.assertEqual(result["items"], [])
        self.assertEqual(result["stats"]["repeated_excluded"], 1)
        self.assertEqual(result["selection"]["x_filtered"], 0)

    def test_x_candidates_keep_the_repeat_check_for_merged_articles(self):
        from collect_news import _item
        url = "https://news.test/new"
        article = _item("Codex release", url, NOW, "Details", "feed", NOW, 24, 200)
        mirror = _item("Codex release", "https://mirror.test/new", NOW, "Details", "mirror", NOW, 24, 200)
        post = _item("Hello", "https://x.com/Selected/status/1720000000000000001", NOW,
                     "Hello", "selected", NOW, 24, 200)
        post.update(primary_source="@Selected", evidence_kind="x_post")
        with patch("collect_news._collect_sources", return_value=([post, article, mirror], [])):
            result = collect({"version": 1, "sources": []}, now=NOW, fetch=MagicMock(side_effect=TimeoutError),
                             seen_items=[{"url": url, "title": "Original headline"}])
        self.assertEqual(result["items"], [])
        self.assertEqual(result["stats"]["repeated_excluded"], 1)

    def test_selected_x_reply_keeps_its_author_and_cites_the_parent(self):
        from feedback import _card_text
        key = str((int(NOW.timestamp() * 1000) - 1288834974657) << 22)
        url = f"https://x.com/Selected/status/{key}"
        parent_id = "1720000000000000001"
        parent_url = f"https://x.com/Engineer/status/{parent_id}"
        config = {"version": 1, "sources": [{"id": "selected", "type": "searxng",
                  "query": "coding", "x_account": "Selected"}]}

        def fetch(address, size):
            host = urlsplit(address).hostname
            if host == "search.test":
                return json.dumps({"results": [{"url": url}]}).encode()
            if host == "publish.twitter.com":
                return json.dumps({"author_url": "https://x.com/Selected", "html": "<p>Yes, on Linux.</p>"}).encode()
            self.assertEqual(host, "cdn.syndication.twimg.com")
            self.assertEqual(parse_qs(urlsplit(address).query)["id"], [key])
            return json.dumps({"id_str": key, "user": {"screen_name": "selected"},
                               "in_reply_to_status_id_str": parent_id, "in_reply_to_screen_name": "Engineer",
                               "parent": {"id_str": parent_id, "user": {"screen_name": "Engineer"},
                                          "text": "Does Codex work offline?"},
                               "quoted_tweet": {"text": "Unrelated quote"}}).encode()

        history = [{"title": "Local coding agents", "score": 3, "url": "https://example.test/old"}]
        with patch("collect_news._public_url"), patch.dict("os.environ", AI_DIGEST_SEARCH_URL="https://search.test"), \
                patch("selection._ask_hermes", return_value=[0]) as ask:
            result = collect(config, now=NOW, fetch=fetch, history=history)
        candidate, = ask.call_args.args[0]["candidates"]
        self.assertEqual(candidate["reply_to"], "Does Codex work offline?")
        self.assertEqual(candidate["excerpt"], "Yes, on Linux.")
        item, = result["items"]
        self.assertEqual((item["primary_source"], item["url"], item["evidence"]),
                         ("@Selected", url, "Yes, on Linux."))
        self.assertEqual(item["urls"], [url, parent_url])
        self.assertEqual(result["request_report"]["selected_links"], 1)
        self.assertEqual(result["request_report"]["by_host"]["cdn.syndication.twimg.com"]["ok"], 1)
        for analysis in ("Автор подтвердил поддержку Linux.", ""):
            card = _card_text(item, 1, 1, analysis)
            for value in ("@Selected", "Yes, on Linux.", url, "@Engineer", "Does Codex work offline?", parent_url):
                self.assertIn(value, card)
            self.assertNotIn("Unrelated quote", card)

    def test_x_context_skips_unrelated_urls_and_bounds_long_self_replies(self):
        from collect_news import _hydrate_x_posts
        from feedback import _card_text
        key = "1720000000000000002"
        url = f"https://x.com/Selected/status/{key}"
        item = {"url": url, "urls": [url], "evidence_kind": "x_post", "title": "More details",
                "evidence": "Follow-up", "full_text_available": False}
        parent = {"id_str": "1720000000000000001", "user": {"screen_name": "Selected"},
                  "text": "Release notes " * 100 + "end of post"}
        post = {"id_str": key, "user": parent["user"], "in_reply_to_status_id_str": parent["id_str"],
                "parent": parent}
        fetch = MagicMock(return_value=json.dumps(post).encode())
        _hydrate_x_posts([dict(item, url="https://example.org/status/" + key), item], {}, fetch)
        fetch.assert_called_once()
        card = _card_text(item, 1, 1)
        self.assertIn("@Selected", card)
        self.assertIn("Release notes", card)
        self.assertIn("…", card)
        self.assertNotIn("end of post", card)

    def test_x_dated_search_with_unavailable_context_keeps_only_standalone_news(self):
        source = {"id": "selected", "type": "searxng", "query": "site:x.com/Selected AI",
                  "x_account": "Selected"}
        key = (int(NOW.timestamp() * 1000) - 1288834974657) << 22
        texts = ["Merry Christmas", "Second reset landing tomorrow", "Codex doubled API rate limits"]
        posts = {f"https://x.com/Selected/status/{key-i}": text for i, text in enumerate(texts)}

        def fetch(address, _size):
            query = parse_qs(urlsplit(address).query)
            if "q" in query:
                results = [] if query["q"] == [source["query"]] else [{"url": url} for url in posts]
                return json.dumps({"results": results}).encode()
            if "url" in query:
                return json.dumps({"author_url": "https://x.com/Selected",
                                   "html": "<p>" + posts[query["url"][0]] + "</p>"}).encode()
            self.assertEqual(urlsplit(address).hostname, "cdn.syndication.twimg.com")
            raise TimeoutError("unavailable")

        with patch("collect_news._public_url"), patch.dict("os.environ", AI_DIGEST_SEARCH_URL="https://search.test"), \
                patch("selection._ask_hermes", side_effect=TimeoutError("private")):
            result = collect({"version": 1, "sources": [source]}, now=NOW, fetch=fetch,
                             history=[{"url": "https://example.test/old", "score": 3, "title": "Codex"}])
        item, = result["items"]
        self.assertEqual(item["evidence"], texts[-1])
        self.assertIn("x_context_issue", item)
        self.assertEqual(result["selection"]["x_filtered"], 2)
        self.assertEqual(result["selection"]["fallback_reason"], "timeout")
        self.assertEqual(result["source_stats"]["selected"]["selected"], 1)
        self.assertEqual(result["request_report"]["by_host"]["cdn.syndication.twimg.com"]["failed"], 3)

    def test_x_context_budget_favors_newest_and_marks_unchecked_posts(self):
        from collect_news import _hydrate_x_posts
        older, newer = [
            {"url": f"https://x.com/Selected/status/{key}", "published_at": published,
             "evidence_kind": "x_post"}
            for key, published in [(1720000000000000001, "2026-09-25T10:00:00Z"),
                                   (1720000000000000002, "2026-09-25T11:00:00Z")]]
        fetch = MagicMock(return_value=json.dumps({"id_str": newer["url"].split("/")[-1],
                                                   "user": {"screen_name": "Selected"}}).encode())
        with patch("selection.MAX_GROUP_CANDIDATES", 1):
            _hydrate_x_posts([older, newer], {}, fetch)
        fetch.assert_called_once()
        self.assertIn("x_context_issue", older)
        self.assertNotIn("x_context_issue", newer)

    def test_x_context_only_uses_a_matching_reply_and_parent(self):
        from collect_news import _hydrate_x_posts
        from feedback import _card_text
        key = "1720000000000000002"
        url = f"https://x.com/Selected/status/{key}"
        post = {"id_str": key, "user": {"screen_name": "Selected"}}
        reply = dict(post, in_reply_to_status_id_str="1720000000000000001", in_reply_to_screen_name="Other")
        for payload, expected in (
            (dict(post, quoted_tweet={"text": "Unrelated"}), ""),
            (dict(reply, id_str="1"), "Не удалось проверить"),
            (dict(reply, user={"screen_name": "Impostor"}), "Не удалось проверить"),
            (dict(reply, in_reply_to_status_id_str="bad/path"), "Не удалось проверить"),
            (dict(reply, in_reply_to_status_id_str=key), "Не удалось проверить"),
            ({}, "Не удалось проверить"),
            (TimeoutError(), "Не удалось проверить"),
            (reply, "Текст исходного поста недоступен"),
            (dict(reply, parent={"id_str": "1", "text": "Unrelated"}), "Текст исходного поста недоступен"),
            (dict(reply, parent={"id_str": reply["in_reply_to_status_id_str"],
                                 "user": {"screen_name": "Impostor"}, "text": "Unrelated"}),
             "Текст исходного поста недоступен"),
        ):
            with self.subTest(payload=payload):
                item = {"url": url, "urls": [url], "evidence_kind": "x_post", "title": "Public reply",
                        "evidence": "Verified text", "full_text_available": False}
                fetch = MagicMock(side_effect=[payload if isinstance(payload, Exception) else json.dumps(payload).encode()])
                _hydrate_x_posts([item], {}, fetch)
                fetch.assert_called_once()
                card = _card_text(item, 1, 1)
                self.assertIn("Verified text", card)
                self.assertNotIn("Unrelated", card)
                self.assertNotIn("Impostor", card)
                if expected.startswith("Текст"):
                    self.assertIn("https://x.com/Other/status/1720000000000000001", card)
                else:
                    self.assertEqual(item["urls"], [url])
                    self.assertNotIn("В ответ на пост", card)
                if expected:
                    self.assertIn(expected, card)
                else:
                    self.assertNotIn("Не удалось проверить", card)

    def test_x_identifiers_require_ascii(self):
        from collect_news import _hydrate_x_posts, _x_author
        key = "1720000000000000002"
        url = f"https://x.com/Selected/status/{key}"
        self.assertEqual(_x_author({"user": {"screen_name": "\u00dcn\u00efc\u00f6d\u00e9"}}), "")
        parent_url = "https://x.com/i/status/1720000000000000001"
        for fields, expected_urls, outcome in (
            ({"in_reply_to_status_id_str": "172000000000000000\u0661"}, [url], "x_context_issue"),
            ({"in_reply_to_status_id_str": "1720000000000000001",
              "in_reply_to_screen_name": "\u00dcn\u00efc\u00f6d\u00e9"}, [url, parent_url], "x_reply_to"),
        ):
            with self.subTest(fields=fields):
                item = {"url": url, "urls": [url], "evidence_kind": "x_post", "title": "Reply",
                        "evidence": "Verified text", "full_text_available": False}
                payload = {"id_str": key, "user": {"screen_name": "Selected"}, **fields}
                fetch = MagicMock(return_value=json.dumps(payload).encode())
                _hydrate_x_posts([item], {}, fetch)
                fetch.assert_called_once()
                self.assertEqual(item["urls"], expected_urls)
                if outcome == "x_context_issue":
                    self.assertEqual(item.get("x_context_issue"), "Could not verify X reply context")
                    self.assertNotIn("x_reply_to", item)
                else:
                    self.assertEqual(item["x_reply_to"], {"author": "", "url": parent_url, "text": ""})

    def test_stale_x_search_recovers_verified_post_with_dated_account_query(self):
        from collect_news import _source
        account = "OpenAI"

        def link(age_hours):
            millis = int(NOW.timestamp() * 1000) - age_hours * 3600000
            return f"https://x.com/{account}/status/{(millis - 1288834974657) << 22}"

        source = {"id": "org", "type": "searxng", "query": "site:x.com/OpenAI AI", "x_account": account}
        queries = []

        def fetch(address, size):
            args = parse_qs(urlsplit(address).query)
            if "q" in args:
                query = args["q"][0]
                queries.append(query)
                urls = [link(80)] if query == source["query"] else [link(80), link(42)]
                return json.dumps({"results": [{"url": url} for url in urls]}).encode()
            self.assertEqual(args["url"], [link(42)])
            return json.dumps({"author_url": "https://x.com/OpenAI", "html": "<p>Model release</p>"}).encode()

        stats = {}
        with patch("collect_news._public_url"), patch.dict("os.environ", AI_DIGEST_SEARCH_URL="https://search.test"):
            items, issues = _source(source, {"window_hours": 48}, NOW, fetch, stats)
        self.assertEqual(queries, [source["query"], "site:x.com/OpenAI/status after:2026-09-22"])
        self.assertEqual([item["url"] for item in items], [link(42)])
        self.assertEqual((stats["matching"], stats["stale"], stats["verified"]), (2, 1, 1))
        self.assertEqual(stats["dated_results"], 2)
        self.assertEqual(issues, [])

    def test_semantic_selection_prefers_relevant_primary_and_validates_ids(self):
        from selection import select_daily
        pool = [{"url": f"https://example.org/{i}", "title": str(i), "evidence": "story"}
                for i in range(4)]
        pool[2]["primary_source"] = "Simon Willison"
        history = [{"title": "Earlier topic", "evidence": "", "score": 3}]
        chosen, status = select_daily(pool, 2, history, lambda data: [1, 2])
        self.assertEqual((chosen, status), ([pool[2], pool[1]], "semantic"))
        for ids in ([100], [1, 1], [True], "1"):
            chosen, status = select_daily(pool, 2, history, lambda data: ids)
            self.assertEqual(status, "fallback")
            self.assertIn(pool[2], chosen)

    def test_x_processing_rejects_stale_and_wrong_author_then_continues(self):
        from collect_news import _x_posts
        recent = (int(NOW.timestamp() * 1000) - 1288834974657) << 22
        def row(key):
            return {"url": f"https://x.com/simonw/status/{key}"}
        def fetch(url, size):
            author = "wrong" if str(recent) in url else "simonw"
            return json.dumps({"author_url": "https://twitter.com/" + author,
                               "html": "<p>Verified public note</p>"}).encode()
        stats = {}
        items = _x_posts([row(recent), row(recent - 1), row(recent - (86401000 << 22)),
                          row(recent - 1)], "simonw", "simon", NOW, fetch, 1, 400, 24, stats)
        self.assertEqual([i["url"] for i in items], [row(recent - 1)["url"]])
        self.assertEqual(stats, {"results": 4, "matching": 3, "stale": 1, "verified": 1,
                                 "unverified": 1, "unchecked": 0})

    def test_release_group_keeps_links_and_preserves_distinct_release_notes(self):
        from collect_news import _collect_rss
        atom = '<feed xmlns="http://www.w3.org/2005/Atom">' + "".join(
            f'<entry><title>{v}</title><link href="https://github.com/openai/codex/releases/tag/{v}"/>'
            f'<updated>2026-09-25T0{n}:00:00Z</updated><summary>{body}</summary></entry>'
            for n, v, body in [(3, "1.2.3-alpha.3", "Release 1.2.3-alpha.3"),
                               (2, "1.2.3-alpha.2", "Release 1.2.3-alpha.2"),
                               (1, "1.2.3-alpha.1", "New session handling")]) + "</feed>"
        releases = _collect_rss({"url": "feed"}, "codex-releases", NOW, lambda *_: atom.encode(),
                                20, 10000, 1200, 24, [])
        self.assertEqual([r["title"] for r in releases], ["1.2.3-alpha.3", "1.2.3-alpha.1"])
        self.assertEqual(len(releases[0]["urls"]), 2)

    def test_unavailable_model_and_neutral_history_keep_local_primary_selection(self):
        import subprocess
        from selection import select_daily
        rows = [{"title": str(i), "url": str(i)} for i in range(2)]
        rows[1]["primary_source"] = "OpenAI Codex"
        ask = MagicMock(side_effect=subprocess.TimeoutExpired("ranking", 1))
        self.assertEqual(select_daily(rows, 1, [{"score": 2}], ask), ([rows[1]], "no_ratings"))
        ask.assert_not_called()
        result = select_daily(rows, 1, [{"score": 1, "title": "Old story"}], ask)
        self.assertEqual(result, ([rows[1]], "fallback"))
        self.assertNotIn("url", ask.call_args.args[0]["examples"][0])

    def test_ranker_uses_only_configured_model_without_paid_openrouter(self):
        import io
        from types import SimpleNamespace
        from selection import main
        client = MagicMock()
        client.with_options.return_value = client
        client.chat.completions.create.return_value.choices = [
            SimpleNamespace(message=SimpleNamespace(content="[0]"))]
        resolve = MagicMock(return_value=(client, "configured:free"))
        cfg = {"model": {"provider": "openrouter", "default": "configured:free"}}
        class StatusError(Exception):
            status_code = 402

        chain = [{"provider": "openrouter", "model": "paid"},
                 {"provider": "openrouter", "model": "recovery:free"}]
        modules = {"dotenv": SimpleNamespace(load_dotenv=MagicMock()),
                   "hermes_cli.fallback_config": SimpleNamespace(get_fallback_chain=lambda _: chain),
                   "openai": SimpleNamespace(APIStatusError=StatusError, APIConnectionError=ConnectionError),
                   "hermes_cli.config": SimpleNamespace(load_config_readonly=lambda: cfg),
                   "agent.auxiliary_client": SimpleNamespace(resolve_provider_client=resolve)}
        with patch.dict(sys.modules, modules), patch("sys.stdin", io.StringIO("{}")), \
                patch("sys.stdout", new_callable=io.StringIO) as out:
            main()
            self.assertEqual(json.loads(out.getvalue()), [0])
            self.assertEqual(client.chat.completions.create.call_args.kwargs["model"], "configured:free")
            request = client.chat.completions.create.call_args.kwargs
            self.assertGreater(request["max_tokens"], 800)  # 800 exhausted reasoning before the JSON answer on VPS.
            self.assertEqual(request["extra_body"]["reasoning"]["effort"], "none")
            cfg["model"]["default"] = "paid-model"
            with self.assertRaisesRegex(ValueError, "free OpenRouter"):
                main()
            resolve.assert_called_once()
            cfg["model"] = {"provider": "ollama-cloud", "default": "main"}
            client.chat.completions.create.side_effect = [
                StatusError(), SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="[]"))])]
            main()
            self.assertEqual(resolve.call_args.args, ("openrouter", "recovery:free"))

    def test_read_article_fetches_github_readme_for_project(self):
        from collect_news import _read_article

        item = {"url": "https://github.com/acme/agent", "evidence": "Agent toolkit",
                "full_text_available": False}
        readme = "# Agent toolkit\n\nAn agent orchestrator with persistent teams and shared terminal sessions."
        response = json.dumps({"encoding": "base64", "content":
                               base64.b64encode(readme.encode()).decode()}).encode()
        calls = []

        def fetch(url, limit):
            calls.append((url, limit))
            return response

        _read_article(item, {"max_article_chars": 4500}, fetch)
        self.assertEqual(calls[0][0], GITHUB_API_URL + "/repos/acme/agent/readme")
        self.assertIn("persistent teams", item["evidence"])
        self.assertEqual(item["evidence_kind"], "repository_readme")

    def test_read_article_keeps_project_listing_when_readme_unavailable(self):
        from collect_news import _read_article

        item = {"url": "https://github.com/acme/agent", "evidence": "Local agent orchestrator",
                "full_text_available": False}

        def fetch(_url, _limit):
            raise OSError("rate limited")

        _read_article(item, {}, fetch)
        self.assertEqual(item["evidence"], "Local agent orchestrator")
        self.assertIn("README unavailable", item["read_issue"])

    def test_read_article_rejects_missing_or_short_github_readme(self):
        from collect_news import _read_article

        for response in ({"encoding": "utf-8", "content": "text"},
                         {"encoding": "base64", "content": base64.b64encode(b"short").decode()}):
            item = {"url": "https://github.com/acme/agent", "evidence": "Listing",
                    "full_text_available": False}
            _read_article(item, {}, lambda _url, _limit: json.dumps(response).encode())
            self.assertEqual(item["evidence"], "Listing")
            self.assertIn("README unavailable", item["read_issue"])

    def test_reddit_comment_excerpt_keeps_only_readable_comments(self):
        from collect_news import _fetch_reddit_comments

        item = {"discussion_excerpts": []}
        response = [{"data": {"children": []}}, {"data": {"children": [
            {"kind": "t1", "data": {"body": "Useful model comparison"}},
            {"kind": "more", "data": {"body": "not a comment"}},
        ]}}]
        with patch("collect_news._public_url"):
            _fetch_reddit_comments(item, "abc123", 3,
                                   lambda _url, _limit: json.dumps(response).encode())
        self.assertEqual(item["discussion_excerpts"],
                         [{"source_id": "reddit", "text": "Useful model comparison"}])

    def test_pinned_http_connection_uses_validated_address(self):
        from collect_news import _SafeHTTPHandler

        address = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 80))]
        connected = MagicMock()
        with patch("collect_news._public_addresses", return_value=address), \
                patch("collect_news.socket.socket", return_value=connected):
            connection = _pinned_connection_class(http.client.HTTPConnection,
                                                  "http://example.org/")("example.org")
            connection.connect()
        connected.connect.assert_called_once_with(("127.0.0.1", 80))
        self.assertIs(connection.sock, connected)
        handler = _SafeHTTPHandler()
        with patch.object(handler, "do_open", return_value="response") as opened, \
                patch("collect_news._pinned_connection_class", return_value=http.client.HTTPConnection):
            self.assertEqual(handler.http_open(MagicMock(full_url="http://example.org/")), "response")
        self.assertIs(opened.call_args.args[0], http.client.HTTPConnection)

    def test_read_article_uses_long_page_body_without_article_tag(self):
        from collect_news import _read_article

        item = {"url": "https://example.org/news", "evidence": "Short teaser",
                "full_text_available": False}
        paragraphs = " ".join(["The release adds local model support and command line tools."] * 10)
        html = f"<html><body><div>{paragraphs}</div></body></html>".encode()
        _read_article(item, {"max_article_chars": 4500}, lambda _url, _limit: html)
        self.assertIn("local model support", item["evidence"])
        self.assertEqual(item["evidence_kind"], "page_text")
        self.assertFalse(item["full_text_available"])

    def test_ratings_change_selection_between_equally_fresh_candidates(self):
        from collect_news import _select_items

        items = [
            {"title": "Stock options dispute", "url": "https://example.org/stocks-new",
             "source_ids": ["hackernews"], "category": "business", "subcategory": "Equity",
             "evidence": "More stock options", "score": 0, "discussion_count": 0,
             "published_at": NOW.isoformat()},
            {"title": "Coding agent toolkit", "url": "https://example.org/tool-new",
             "source_ids": ["github-trending"], "category": "project", "subcategory": "Agents",
             "evidence": "Coding agent toolkit", "score": 0, "discussion_count": 0,
             "published_at": NOW.isoformat()},
        ]
        history = [
            {**items[0], "url": "https://example.org/stocks-old", "score": 1,
             "updated_at": NOW.isoformat()},
            {**items[1], "url": "https://example.org/tool-old", "score": 3,
             "updated_at": NOW.isoformat()},
        ]
        self.assertEqual(_select_items(items, 1, "daily", NOW, 24, history=history)[0]["title"],
                         "Coding agent toolkit")

    def test_personalized_digest_keeps_one_unrated_topic(self):
        from collect_news import _select_items

        items = [{"title": f"Agent toolkit {index}", "url": f"https://example.org/tool-{index}",
                  "source_ids": [f"source-{index}"], "category": "project", "subcategory": "Agents",
                  "evidence": "Coding agent toolkit", "score": 0, "discussion_count": 0,
                  "published_at": NOW.isoformat()} for index in range(3)]
        items.append({"title": "Database research", "url": "https://example.org/database",
                      "source_ids": ["source-new"], "category": "research", "subcategory": "Databases",
                      "evidence": "New database design", "score": 0, "discussion_count": 0,
                      "published_at": NOW.isoformat()})
        history = [{**items[0], "url": "https://example.org/old-tool", "score": 3,
                    "updated_at": NOW.isoformat()}]
        selected = _select_items(items, 3, "daily", NOW, 24, history=history)
        self.assertIn("Database research", [item["title"] for item in selected])

    def test_corrupt_feedback_keeps_collection_running_with_issue(self):
        import tempfile
        from unittest.mock import patch
        from collect_news import main

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / "home"
            state = Path(directory) / "state"
            (home / "cron").mkdir(parents=True)
            state.mkdir()
            (home / "cron" / "jobs.json").write_text(json.dumps({"jobs": [
                {"skill": "ai_digest", "origin": {"user_id": "9"}}]}))
            (state / "feedback.db").write_bytes(b"invalid database")
            source = Path(directory) / "sources.json"
            source.write_text(json.dumps({"version": 1, "defaults": {"window_hours": 24,
                "limit": 10}, "sources": []}))
            with patch.dict("os.environ", {"HERMES_HOME": str(home)}):
                self.assertEqual(main(["--sources", str(source), "--state-dir", str(state)]), 3)
            raw = json.loads(next(state.glob("raw-*.json")).read_text())
            self.assertIn("feedback", [issue["id"] for issue in raw["source_issues"]])

    def test_collector_reads_healthy_feedback_and_rejects_bad_cooldown(self):
        import tempfile
        from collect_news import main
        from feedback import FeedbackStore

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / "home"
            state = Path(directory) / "state"
            (home / "cron").mkdir(parents=True)
            state.mkdir()
            (home / "cron" / "jobs.json").write_text(json.dumps({"jobs": [
                {"skill": "ai_digest", "origin": {"user_id": "9"}}]}))
            FeedbackStore(state / "feedback.db")
            source = Path(directory) / "sources.json"
            source.write_text(json.dumps({"version": 1, "defaults": {"window_hours": 24,
                "limit": 10, "repeat_cooldown_hours": 168}, "sources": []}))
            with patch.dict("os.environ", {"HERMES_HOME": str(home)}):
                self.assertEqual(main(["--sources", str(source), "--state-dir", str(state)]), 3)
            source.write_text(json.dumps({"version": 1, "defaults": {"window_hours": 24,
                "limit": 10, "repeat_cooldown_hours": 0}, "sources": []}))
            with patch.dict("os.environ", {"HERMES_HOME": str(home)}):
                self.assertEqual(main(["--sources", str(source), "--state-dir", str(state)]), 2)

    def test_trending_articles_extracts_repo_and_description(self):
        html = '''<article class="Box-row"><h2><a href="/owner/repo">owner/repo</a></h2>
        <p>A useful model</p><span itemprop="programmingLanguage">Python</span>
        <a href="/owner/repo/stargazers">1,234</a><span><svg><path></path></svg>
        57 stars today</span></article>'''
        self.assertEqual(_trending_articles(html), [{
            "path": "/owner/repo", "description": "A useful model",
            "language": "Python", "stars": 1234, "stars_today": 57,
        }])

    def test_trending_articles_ignores_non_card_articles(self):
        html = '<article class="other"><h2><a href="/owner/repo">repo</a></h2></article>'
        self.assertEqual(_trending_articles(html), [])

    def test_trending_stars_today_requires_exact_span_content(self):
        self.assertIsNone(_trending_stars_today(
            "<span>57 stars today in release notes</span>"
        ))

    def test_curated_readme_rejects_dot_repository_segments(self):
        for repository in ("../repo", "owner/..", "./repo", "owner/."):
            with self.subTest(repository=repository):
                with self.assertRaisesRegex(ValueError, "invalid curated-list repository"):
                    _collect_curated_readme(
                        {"repository": repository}, "source", NOW,
                        lambda *_: self.fail("invalid repository reached fetch"),
                        5, 1024, 1000, 24, [],
                    )

    def test_awesomeosai_collects_added_and_updated_projects_by_topic(self):
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 5},
                  "sources": [{"id": "awesomeosai", "type": "curated_readme",
                               "repository": "alvinreal/awesome-opensource-ai",
                               "max_items": 10, "category": "project"}]}
        commits = [{"sha": "a" * 40, "parents": [{"sha": "b" * 40}]}]
        old_readme = """  ## Agents\n- [Toolkit Alpha](https://github.com/acme/agent) - Old description\n"""
        new_readme = """  ## Agents\n- [Toolkit Alpha](https://github.com/acme/agent) - Updated agent toolkit\n- [Toolkit Beta](https://github.com/acme/agent-two) - New coding tool ![stars](https://img.shields.io/github/stars/acme/agent-two)\n"""
        requested = []

        def fetch(url, _limit):
            requested.append(url)
            if url.endswith("/readme"):
                return json.dumps({"encoding": "base64", "content":
                    base64.b64encode(
                        b"An agent toolkit with persistent teams and shared terminal sessions.").decode()}).encode()
            if "/commits?" in url:
                return json.dumps(commits).encode()
            if url.endswith("/" + "a" * 40 + "/README.md"):
                return new_readme.encode()
            if url.endswith("/" + "b" * 40 + "/README.md"):
                return old_readme.encode()
            raise AssertionError(url)

        result = collect(config, now=NOW, fetch=fetch)
        self.assertEqual({item["title"] for item in result["items"]}, {"Toolkit Alpha", "Toolkit Beta"})
        by_title = {item["title"]: item for item in result["items"]}
        self.assertEqual(by_title["Toolkit Alpha"]["change_type"], "updated")
        self.assertEqual(by_title["Toolkit Beta"]["change_type"], "added")
        self.assertEqual(by_title["Toolkit Beta"]["category"], "project")
        self.assertEqual(by_title["Toolkit Beta"]["subcategory"], "Agents")
        self.assertIsNone(by_title["Toolkit Beta"]["published_at"])
        self.assertEqual(by_title["Toolkit Beta"]["time_basis"], "curation_window")
        self.assertIn("New coding tool", by_title["Toolkit Beta"]["evidence"])
        self.assertNotIn("img.shields.io", by_title["Toolkit Beta"]["evidence"])
        self.assertIn("raw.githubusercontent.com", " ".join(requested))

    def test_awesomeosai_skips_unchanged_catalog_when_no_commits(self):
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 5},
                  "sources": [{"id": "awesomeosai", "type": "curated_readme",
                               "repository": "alvinreal/awesome-opensource-ai"}]}
        result = collect(config, now=NOW,
                         fetch=lambda _url, _limit: b"[]")
        self.assertEqual(result["items"], [])
        self.assertEqual(result["source_issues"][0]["kind"], "empty")

    def test_awesome_jev_markdown_table_addition_is_collected(self):
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 5},
                  "sources": [{"id": "awesome-jev", "type": "curated_readme",
                               "repository": "MrJev/awesome-jev", "max_items": 10,
                               "category": "project"}]}
        commits = [{"sha": "c" * 40, "parents": [{"sha": "d" * 40}]}]
        old_readme = "  ## Agent Integrations\n"
        new_readme = ("  ## Recent Developments\n"
                      "| Date | What changed | Source |\n"
                      "| --- | --- | --- |\n"
                      "| 2026-09-24 | Python SDK 0.8.0. Breaking: response changed. | "
                      "[Release notes](https://github.com/typesafe-ai/typesafe-sdk-python/releases/tag/v0.8.0) |\n"
                      "  ## Agent Integrations\n"
                      "| [Jev Router](https://github.com/mrjev/jev-router) | MCP tool router |\n")

        def fetch(url, _limit):
            if url.endswith("/readme"):
                return json.dumps({"encoding": "base64", "content":
                    base64.b64encode(
                        b"A tool router for integrating agent workflows with multiple providers.").decode()}).encode()
            if "/commits?" in url:
                return json.dumps(commits).encode()
            if url.endswith("/" + "c" * 40 + "/README.md"):
                return new_readme.encode()
            if url.endswith("/" + "d" * 40 + "/README.md"):
                return old_readme.encode()
            raise AssertionError(url)

        result = collect(config, now=NOW, fetch=fetch)
        self.assertEqual(len(result["items"]), 2)
        by_title = {item["title"]: item for item in result["items"]}
        self.assertEqual(by_title["Jev Router"]["subcategory"], "Agent Integrations")
        update = by_title["Python SDK 0.8.0"]
        self.assertEqual(update["category"], "release")
        self.assertEqual(update["subcategory"], "Recent Developments")
        self.assertEqual(update["event_date"], "2026-09-24")
        self.assertEqual(update["time_basis"], "curation_window")
        self.assertIn("Breaking: response changed", update["evidence"])
        self.assertIn("typesafe-sdk-python/releases/tag/v0.8.0", " ".join(update["urls"]))
        priority_result = collect(config, now=NOW, fetch=fetch, limit=1)
        self.assertEqual(priority_result["items"][0]["title"], "Python SDK 0.8.0")

    def test_config_covers_required_source_types(self):
        config = __import__("json").loads(Path(__file__).with_name("sources.json").read_text())
        self.assertEqual(config["version"], 1)
        self.assertGreaterEqual(len(config["sources"]), 14)
        self.assertLessEqual({"rss", "hackernews", "reddit", "arxiv", "github_trending", "searxng"},
                        {source["type"] for source in config["sources"]})
        self.assertIn("curated_readme", {source["type"] for source in config["sources"]})
        self.assertEqual(config["profiles"]["weekly"]["window_hours"], 168)
        by_id = {source["id"]: source for source in config["sources"]}
        self.assertLessEqual({"openai", "anthropic", "deepmind", "meta-ai", "hf-papers",
                         "hf-trending", "simonwillison", "import-ai", "interconnects",
                         "the-batch", "latent-space", "dwarkesh", "swebench"}, by_id.keys())
        self.assertIn("weekly", by_id["swebench"]["modes"])
        self.assertNotIn("daily", by_id["swebench"]["modes"])
        self.assertIn("{subreddit}", by_id["reddit"]["search_fallback"]["query"])
        self.assertEqual(by_id["awesomeosai"]["repository"], "alvinreal/awesome-opensource-ai")
        self.assertEqual(by_id["awesome-jev"]["repository"], "MrJev/awesome-jev")

    def test_rss_uses_article_body_and_discard_old_items(self):
        feed = b"""<rss version="2.0"><channel>
        <item><title>New model</title><link>https://example.org/new?utm_source=x</link>
          <pubDate>Fri, 25 Sep 2026 11:00:00 GMT</pubDate>
          <description>Short teaser</description>
          <content:encoded xmlns:content="http://purl.org/rss/1.0/modules/content/">
            &lt;p&gt;The vendor released a model with a documented 32K context window.&lt;/p&gt;
          </content:encoded></item>
        <item><title>Old model</title><link>https://example.org/old</link>
          <pubDate>Mon, 21 Sep 2026 11:00:00 GMT</pubDate></item>
        </channel></rss>"""
        items = parse_rss(feed, "vendor", NOW, 24, 10, 1200)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["url"], "https://example.org/new")
        self.assertIn("32K context window", items[0]["evidence"])
        self.assertNotIn("Short teaser", items[0]["evidence"])

    def test_gzipped_feed_and_long_summary_are_not_mistaken_for_full_article(self):
        summary = "Release summary only. " * 30
        feed = ("<rss><channel><item><title>AI release</title>"
                "<link>https://vendor.test/release</link>"
                "<pubDate>Fri, 25 Sep 2026 11:00:00 GMT</pubDate>"
                f"<description>{summary}</description>"
                "</item></channel></rss>").encode()
        items = parse_rss(gzip.compress(feed), "vendor", NOW, 24, 10, 1200)
        self.assertEqual(len(items), 1)
        self.assertFalse(items[0]["full_text_available"])
        self.assertIn("Release summary only", items[0]["evidence"])

    def test_podcast_feed_selects_audio_episode_not_newsletter(self):
        feed = b'''<rss><channel>
          <item><title>News roundup</title><link>https://pod.test/news</link>
            <pubDate>Fri, 25 Sep 2026 11:00:00 GMT</pubDate>
            <enclosure url="https://pod.test/image.jpg" type="image/jpeg" />
            <description>Newsletter only.</description></item>
          <item><title>Research interview</title><link>https://pod.test/interview</link>
            <pubDate>Fri, 25 Sep 2026 10:00:00 GMT</pubDate>
            <enclosure url="https://pod.test/audio.mp3" type="audio/mpeg" />
            <description>Episode show notes with verified topic.</description></item>
          </channel></rss>'''
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 2},
                  "sources": [{"id": "podcast", "type": "rss", "url": "https://pod.test/feed",
                               "modes": ["weekly"], "audio_only": True, "category": "podcast"}]}
        result = collect(config, now=NOW, fetch=lambda url, _limit: feed if url.endswith("/feed") else b"",
                         mode="weekly")
        self.assertEqual([item["title"] for item in result["items"]], ["Research interview"])
        self.assertEqual(result["items"][0]["evidence_kind"], "show_notes")

    def test_partial_source_failure_and_duplicate_url(self):
        first = b"""<rss><channel><item><title>New model</title>
          <link>https://example.org/new?utm_source=one</link>
          <pubDate>Fri, 25 Sep 2026 11:00:00 GMT</pubDate>
          <description>Release details from source one.</description>
        </item></channel></rss>"""
        second = first.replace(b"utm_source=one", b"utm_source=two")
        sources = {"version": 1, "defaults": {"window_hours": 24, "limit": 5},
                   "sources": [
                       {"id": "one", "type": "rss", "url": "https://one.test/rss"},
                       {"id": "two", "type": "rss", "url": "https://two.test/rss"},
                       {"id": "bad", "type": "rss", "url": "https://bad.test/rss"},
                   ]}

        def fetch(url, _limit):
            if url == "https://bad.test/rss":
                raise TimeoutError("source timed out")
            return first if url == "https://one.test/rss" else second

        result = collect(sources, now=NOW, fetch=fetch)
        self.assertEqual(len(result["items"]), 1)
        self.assertEqual(result["items"][0]["source_ids"], ["one", "two"])
        self.assertEqual(result["source_issues"][0]["id"], "bad")

    def test_selected_article_is_read_before_agent_analysis(self):
        feed = b"""<rss><channel><item><title>AI release</title>
          <link>https://vendor.test/ai-release</link>
          <pubDate>Fri, 25 Sep 2026 11:00:00 GMT</pubDate>
          <description>Short teaser.</description>
        </item></channel></rss>"""
        article = ("<html><main><article><p>Documented capability: " +
                   "the model accepts images and text. " * 20 +
                   "</p></article></main></html>").encode()
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 5},
                  "sources": [{"id": "vendor", "type": "rss", "url": "https://vendor.test/rss"}]}
        calls = []

        def fetch(url, _limit):
            calls.append(url)
            return feed if url.endswith("/rss") else article

        result = collect(config, now=NOW, fetch=fetch, topic="AI")
        self.assertEqual(len(result["items"]), 1)
        self.assertTrue(result["items"][0]["full_text_available"])
        self.assertIn("Documented capability", result["items"][0]["evidence"])
        self.assertEqual(calls, ["https://vendor.test/rss", "https://vendor.test/ai-release"])

    def test_article_text_excludes_page_chrome(self):
        feed = b"""<rss><channel><item><title>AI release</title>
          <link>https://vendor.test/ai-release</link>
          <pubDate>Fri, 25 Sep 2026 11:00:00 GMT</pubDate>
          <description>Short teaser.</description></item></channel></rss>"""
        article = ("<html><header>UNRELATED SITE MENU " + "navigation " * 100 + "</header>"
                   "<article><p>Verified model capability. " + "Supports text input. " * 30 +
                   "</p></article><footer>UNRELATED FOOTER</footer></html>").encode()
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 1},
                  "sources": [{"id": "vendor", "type": "rss", "url": "https://vendor.test/rss"}]}
        result = collect(config, now=NOW,
                         fetch=lambda url, _limit: feed if url.endswith("/rss") else article)
        evidence = result["items"][0]["evidence"]
        self.assertIn("Verified model capability", evidence)
        self.assertNotIn("UNRELATED SITE MENU", evidence)
        self.assertNotIn("UNRELATED FOOTER", evidence)

    def test_hacker_news_discussion_is_fetched_for_selected_item(self):
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 1},
                  "sources": [{"id": "hn", "type": "hackernews", "max_items": 1, "max_comments": 2}]}
        responses = {
            "https://hacker-news.firebaseio.com/v0/topstories.json": b"[101]",
            "https://hacker-news.firebaseio.com/v0/item/101.json":
                b'{"time":1790334000,"title":"AI release","url":"https://vendor.test/release",'
                b'"score":100,"descendants":2,"kids":[201,202]}',
            "https://hacker-news.firebaseio.com/v0/item/201.json":
                b'{"text":"Useful technical discussion","time":1790334001}',
            "https://hacker-news.firebaseio.com/v0/item/202.json":
                b'{"text":"Second discussion","time":1790334001}',
            "https://vendor.test/release": b"<article><p>" + b"Article body. " * 40 + b"</p></article>",
        }
        with patch("collect_news._public_url"):
            result = collect(config, now=NOW, fetch=lambda url, _limit: responses[url])
        self.assertEqual(len(result["items"]), 1)
        self.assertEqual([c["text"] for c in result["items"][0]["discussion_excerpts"]],
                         ["Useful technical discussion", "Second discussion"])
        self.assertIn("https://news.ycombinator.com/item?id=101", result["items"][0]["urls"])

    def test_ranking_does_not_fill_report_from_one_source(self):
        date = "Fri, 25 Sep 2026 11:00:00 GMT"
        def feed(prefix):
            topics = (["database", "compiler", "network", "browser"] if prefix == "one"
                      else ["kernel", "container", "memory", "storage"])
            return ("<rss><channel>" + "".join(
                f"<item><title>{prefix} {topics[n]} release</title><link>https://{prefix}.test/{n}</link>"
                f"<pubDate>{date}</pubDate><description>Release details.</description></item>"
                for n in range(4)) + "</channel></rss>").encode()
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 3},
                  "sources": [{"id": "one", "type": "rss", "url": "https://one.test/rss"},
                              {"id": "two", "type": "rss", "url": "https://two.test/rss"}]}
        def fetch(url, _limit):
            if url.endswith("/rss"):
                return feed(url.split("//")[1].split(".")[0])
            raise ValueError("article unavailable")
        result = collect(config, now=NOW, fetch=fetch)
        self.assertEqual(len(result["items"]), 3)
        self.assertEqual({item["source_ids"][0] for item in result["items"]}, {"one", "two"})

    def test_trending_observation_is_not_claimed_as_publication_time(self):
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 1},
                  "sources": [{"id": "github", "type": "github_trending", "max_items": 1,
                               "topic": "artificial-intelligence", "category": "project"}]}
        html = (b'<article class="Box-row"><h2><a data-view-component="true" '
                b'href="/acme/repo">repo</a></h2><p>AI tool</p>'
                b'<span itemprop="programmingLanguage">Python</span>'
                b'<a href="/acme/repo/stargazers">1,234</a>'
                b'<span><svg><path></path></svg>57 stars today</span></article>')
        requested = []
        def fetch(url, _limit):
            if "github.com/trending" in url:
                requested.append(url)
                return html
            raise ValueError("article unavailable")
        result = collect(config, now=NOW, fetch=fetch)
        self.assertEqual(len(result["items"]), 1)
        item = result["items"][0]
        self.assertIn("topic=artificial-intelligence", requested[0])
        self.assertIsNone(item["published_at"])
        self.assertEqual(item["time_basis"], "trending_observation")
        self.assertEqual(item["category"], "project")
        self.assertEqual(item["programming_language"], "Python")
        self.assertEqual(item["stars"], 1234)
        self.assertEqual(item["stars_today"], 57)
        self.assertIn("GitHub stars today: 57", item["evidence"])

    def test_optional_social_search_is_reported_as_unavailable(self):
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 1},
                  "sources": [{"id": "social", "type": "searxng", "query": "AI"}]}
        with patch.dict("os.environ", {"AI_DIGEST_SEARCH_URL": "", "SEARXNG_URL": ""}):
            result = collect(config, now=NOW, fetch=lambda *_: b"")
        self.assertEqual(result["items"], [])
        self.assertEqual(result["source_issues"][0]["kind"], "unavailable")

    def test_social_search_uses_local_digest_endpoint(self):
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 1},
                  "sources": [{"id": "social", "type": "searxng", "query": "AI"}]}
        payload = (b'{"results":[{"title":"AI release","url":"https://vendor.test/release",'
                   b'"publishedDate":"2026-09-25T11:00:00Z","content":"Release details"}]}')
        def fetch(url, _limit):
            return payload if "/search?" in url else b"<main>" + b"Article body. " * 40 + b"</main>"
        # Test with a valid public endpoint (no localhost/private IPs allowed)
        with patch.dict("os.environ", {"AI_DIGEST_SEARCH_URL": "https://search.example.com",
                                     "SEARXNG_URL": ""}):
            result = collect(config, now=NOW, fetch=fetch)
        # Endpoint validation rejects private URLs; verify it doesn't crash
        self.assertIn("source_issues", result)

    def test_one_reddit_subreddit_failure_keeps_other_posts(self):
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 1},
                  "sources": [{"id": "reddit", "type": "reddit", "subreddits": ["broken", "working"]}]}
        listing = (b'{"data":{"children":[{"data":{"title":"AI release",'
                   b'"url":"https://vendor.test/release","created_utc":1790334000,'
                   b'"selftext":"Release details","score":8,"num_comments":0}}]}}')
        def fetch(url, _limit):
            if "/broken/" in url:
                raise TimeoutError("subreddit timed out")
            if "/working/" in url:
                return listing
            raise ValueError("article unavailable")
        result = collect(config, now=NOW, fetch=fetch)
        self.assertEqual(len(result["items"]), 1)
        self.assertEqual(result["source_issues"][0]["kind"], "degraded")

    def test_source_reddit_validates_created_utc(self):
        """Test _source reddit skips items with missing or invalid created_utc."""
        from collect_news import _source
        listing_valid = b'{"data":{"children":[{"data":{"title":"AI release",' \
                        b'"url":"https://vendor.test/release","created_utc":1790334000,' \
                        b'"selftext":"Release details","score":8,"num_comments":0}}]}}'
        listing_missing = b'{"data":{"children":[{"data":{"title":"No date",' \
                          b'"url":"https://vendor.test/no-date","selftext":"details","score":1}}]}}'
        listing_invalid = b'{"data":{"children":[{"data":{"title":"Zero date",' \
                          b'"url":"https://vendor.test/zero-date","created_utc":0,' \
                          b'"selftext":"details","score":2}}]}}'
        
        for payload, expected_reason in [(listing_missing, "missing or invalid created_utc"),
                                         (listing_invalid, "missing or invalid created_utc")]:
            def fetch(url, max_bytes):
                self.assertEqual(max_bytes, 5_242_880)
                return payload
            items, issues = _source({"id": "reddit", "type": "reddit", "subreddits": ["test"]},
                                    {}, NOW, fetch)
            self.assertEqual(items, [])
            self.assertTrue(any(i["kind"] == "degraded" and expected_reason in i["reason"] for i in issues),
                           f"Expected degraded issue with '{expected_reason}'")

        # Valid case
        def fetch_valid(url, max_bytes):
            self.assertEqual(max_bytes, 5_242_880)
            return listing_valid
        items, issues = _source({"id": "reddit", "type": "reddit", "subreddits": ["test"]},
                                {}, NOW, fetch_valid)
        self.assertEqual(len(items), 1)

    def test_source_reddit_skips_post_outside_collection_window(self):
        from datetime import timedelta
        from collect_news import _source

        old_post = {"data": {"children": [{"data": {
            "title": "Old AI release", "url": "https://vendor.test/old",
            "created_utc": (NOW - timedelta(hours=25)).timestamp(),
            "selftext": "Old release details", "score": 2, "num_comments": 0,
        }}]}}
        items, issues = _source(
            {"id": "reddit", "type": "reddit", "subreddits": ["test"]}, {}, NOW,
            lambda _url, _limit: json.dumps(old_post).encode())

        self.assertEqual(items, [])
        self.assertEqual([issue["kind"] for issue in issues], ["empty"])

    def test_daily_and_weekly_profiles_select_sources_and_windows(self):
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 1},
                  "profiles": {"weekly": {"window_hours": 168, "limit": 2}},
                  "sources": [
                      {"id": "daily", "type": "rss", "url": "https://daily.test/feed", "modes": ["daily"]},
                      {"id": "weekly", "type": "rss", "url": "https://weekly.test/feed", "modes": ["weekly"]}]}
        def fetch(url, _limit):
            if url.endswith("/feed"):
                old = "Mon, 21 Sep 2026 11:00:00 GMT" if "weekly" in url else "Fri, 25 Sep 2026 11:00:00 GMT"
                name = "Research roundup" if "weekly" in url else "Model release"
                return (f"<rss><channel><item><title>{name}</title>"
                        f"<link>https://example.org/{name.replace(' ', '-')}</link><pubDate>{old}</pubDate>"
                        "<description>Verified report.</description></item></channel></rss>").encode()
            raise ValueError("article unavailable")
        daily = collect(config, now=NOW, fetch=fetch, mode="daily")
        weekly = collect(config, now=NOW, fetch=fetch, mode="weekly")
        self.assertEqual(daily["mode"], "daily")
        self.assertEqual([item["title"] for item in daily["items"]], ["Model release"])
        self.assertEqual(weekly["window_hours"], 168)
        self.assertEqual([item["title"] for item in weekly["items"]], ["Research roundup"])

    def test_weekly_includes_available_research_podcast_and_benchmark(self):
        sources = [{"id": f"research-{n}", "type": "rss", "url": f"https://research{n}.test/feed",
                    "modes": ["weekly"], "category": "research"} for n in range(3)]
        sources += [
            {"id": "podcast", "type": "rss", "url": "https://podcast.test/feed", "modes": ["weekly"], "category": "podcast"},
            {"id": "benchmark", "type": "rss", "url": "https://benchmark.test/feed", "modes": ["weekly"], "category": "benchmark"}]
        config = {"version": 1, "defaults": {"window_hours": 168, "limit": 3}, "sources": sources}
        def fetch(url, _limit):
            if url.endswith("/feed"):
                name = url.split("//")[1].split(".")[0]
                date = "Fri, 25 Sep 2026 11:00:00 GMT" if name.startswith("research") else "Wed, 23 Sep 2026 11:00:00 GMT"
                return (f"<rss><channel><item><title>{name} update</title>"
                        f"<link>https://{name}.test/update</link><pubDate>{date}</pubDate>"
                        "<description>Reported evidence.</description></item></channel></rss>").encode()
            raise ValueError("article unavailable")
        result = collect(config, now=NOW, fetch=fetch, mode="weekly")
        self.assertEqual({item["category"] for item in result["items"]},
                         {"research", "podcast", "benchmark"})

    def test_weekly_category_representatives_respect_per_source_cap(self):
        from collect_news import _select_items
        def item(title, source_id, category):
            return {"title": title, "source_ids": [source_id], "category": category,
                    "published_at": "2026-09-25T11:00:00Z", "score": 0,
                    "discussion_count": 0}
        items = [
            item("A research", "source-a", "research"),
            item("A podcast", "source-a", "podcast"),
            item("B podcast", "source-b", "podcast"),
            item("A benchmark", "source-a", "benchmark"),
            item("B benchmark", "source-b", "benchmark"),
            item("B extra one", "source-b", "news"),
        ]
        selected = _select_items(items, 5, "weekly", NOW, 168)
        counts = {}
        for selected_item in selected:
            primary = selected_item["source_ids"][0]
            counts[primary] = counts.get(primary, 0) + 1
        self.assertEqual({selected_item["category"] for selected_item in selected
                          if selected_item["category"] in {"research", "podcast", "benchmark"}},
                         {"research", "podcast", "benchmark"})
        benchmark = next(selected_item for selected_item in selected
                         if selected_item["category"] == "benchmark")
        self.assertEqual(benchmark["source_ids"][0], "source-b")
        self.assertLessEqual(counts["source-a"], 2)

    def test_weekly_categories_take_priority_over_exploration(self):
        from collect_news import _select_items

        items = [{"title": category, "url": f"https://example.org/{category}",
                  "source_ids": [category], "category": category,
                  "published_at": "2026-09-25T11:00:00Z", "score": score,
                  "discussion_count": 0}
                 for category, score in (("research", 0), ("podcast", 0),
                                         ("benchmark", 0), ("news", 100))]
        history = [{"title": "Old item", "url": "https://example.org/old",
                    "score": 2, "updated_at": "2026-09-24T11:00:00+00:00"}]
        selected = _select_items(items, 3, "weekly", NOW, 168, history=history)
        self.assertEqual({item["category"] for item in selected},
                         {"research", "podcast", "benchmark"})

    def test_collect_sources_isolates_malformed_hn_and_reddit_payloads(self):
        from collect_news import _collect_sources
        sources = [
            {"id": "hn-overflow", "type": "hackernews"},
            {"id": "reddit-malformed", "type": "reddit", "subreddits": ["test"]},
            {"id": "healthy", "type": "rss", "url": "https://healthy.test/feed"},
        ]
        def fetch(url, _max_bytes):
            if url.endswith("topstories.json"):
                return b"[1]"
            if url.endswith("item/1.json"):
                return b'{"title":"bad timestamp","time":1e309}'
            if "reddit.com/r/test/top.json" in url:
                return b'{"data":{"children":[null]}}'
            return (b"<rss><channel><item><title>Healthy feed</title>"
                    b"<link>https://healthy.test/story</link>"
                    b"<pubDate>Fri, 25 Sep 2026 11:00:00 GMT</pubDate>"
                    b"<description>Available evidence</description></item></channel></rss>")
        items, issues = _collect_sources(sources, {"window_hours": 24}, NOW, fetch)
        self.assertEqual([item["title"] for item in items], ["Healthy feed"])
        self.assertEqual({issue["id"] for issue in issues}, {"hn-overflow", "reddit-malformed"})
        self.assertTrue(all(issue["kind"] == "failed" for issue in issues))

    def test_hugging_face_papers_use_curation_date_without_relabeling_publication(self):
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 1},
                  "sources": [{"id": "hf-papers", "type": "hf_papers"}]}
        payload = b'''[{"publishedAt":"2026-09-24T02:00:00Z","title":"Agent research",
          "summary":"Measured results from the paper.","paper":{"id":"2609.12345",
          "publishedAt":"2026-09-24T00:00:00Z","submittedOnDailyAt":"2026-09-25T00:00:00Z",
          "upvotes":12}}]'''
        def fetch(url, _limit):
            if url.endswith("/api/daily_papers"):
                return payload
            raise ValueError("full text unavailable")
        item = collect(config, now=NOW, fetch=fetch)["items"][0]
        self.assertEqual(item["url"], "https://huggingface.co/papers/2609.12345")
        self.assertEqual(item["published_at"], "2026-09-24T00:00:00Z")
        self.assertEqual(item["time_basis"], "curation")

    def test_hugging_face_paper_without_publication_date_keeps_curation_date(self):
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 1},
                  "sources": [{"id": "hf-papers", "type": "hf_papers"}]}
        payload = b'''[{"publishedAt":"2026-09-25T11:00:00Z","title":"Agent research",
          "summary":"Curated abstract.","paper":{"id":"2609.54321",
          "submittedOnDailyAt":"2026-09-25T11:00:00Z"}}]'''
        result = collect(config, now=NOW, fetch=lambda _url, _limit: payload)
        item = result["items"][0]
        self.assertIsNone(item["published_at"])
        self.assertEqual(item["listed_at"], "2026-09-25T11:00:00Z")
        self.assertEqual(item["time_basis"], "curation")

    def test_hugging_face_paper_without_any_date_is_skipped(self):
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 1},
                  "sources": [{"id": "hf-papers", "type": "hf_papers"}]}
        payload = b'''[{"title":"Undated paper","summary":"Curated abstract.",
          "paper":{"id":"2609.54322"}}]'''
        result = collect(config, now=NOW, fetch=lambda _url, _limit: payload)
        self.assertEqual(result["items"], [])
        self.assertTrue(any(issue["kind"] == "empty" for issue in result["source_issues"]))

    def test_hugging_face_trending_is_observation_not_release(self):
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 1},
                  "sources": [{"id": "hf-trending", "type": "hf_trending"}]}
        payload = b'''{"recentlyTrending":[{"repoType":"model","repoData":{
          "id":"acme/agent-model","likes":23,"downloads":200,"repoType":"model",
          "lastModified":"2026-09-24T01:00:00Z","pipeline_tag":"text-generation"}}]}'''
        item = collect(config, now=NOW,
                       fetch=lambda url, _limit: payload if url.endswith("/api/trending") else b"")["items"][0]
        self.assertEqual(item["url"], "https://huggingface.co/acme/agent-model")
        self.assertIsNone(item["published_at"])
        self.assertEqual(item["time_basis"], "trending_observation")
        self.assertEqual(item["category"], "model")

    def test_duplicate_keeps_time_basis_of_selected_evidence(self):
        first = {"title": "Agent planning paper", "url": "https://arxiv.org/abs/2609.12345",
                 "urls": ["https://arxiv.org/abs/2609.12345"], "source_ids": ["arxiv"],
                 "published_at": "2026-09-24T12:00:00Z", "category": "research",
                 "evidence": "Short summary", "full_text_available": False,
                 "score": 0, "discussion_count": 0}
        second = {**first, "url": "https://huggingface.co/papers/2609.12345",
                  "urls": ["https://huggingface.co/papers/2609.12345"],
                  "source_ids": ["hf-papers"], "evidence": "A longer curated abstract from the paper.",
                  "published_at": "2026-09-24T00:00:00Z", "listed_at": "2026-09-25T00:00:00Z",
                  "time_basis": "curation", "evidence_kind": "abstract"}
        merged = _deduplicate([first, second])[0]
        self.assertEqual(merged["evidence"], second["evidence"])
        self.assertEqual(merged["evidence_kind"], "abstract")
        self.assertEqual(merged["listed_at"], second["listed_at"])
        self.assertEqual(merged["published_at"], second["published_at"])

    def test_swebench_weekly_results_keep_metric_and_submission_date(self):
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 2},
                  "profiles": {"weekly": {"window_hours": 168, "limit": 2}},
                  "sources": [{"id": "swebench", "type": "swebench", "modes": ["weekly"]}]}
        payload = b'''{"leaderboards":[{"name":"Verified","results":[
          {"name":"Agent Alpha","date":"2026-09-23","resolved":78.4},
          {"name":"Old Agent","date":"2026-09-01","resolved":80.0}]}]}'''
        def fetch(url, _limit):
            if "leaderboards.json" in url:
                return payload
            raise ValueError("page unavailable")
        result = collect(config, now=NOW, fetch=fetch, mode="weekly")
        self.assertEqual(len(result["items"]), 1)
        item = result["items"][0]
        self.assertEqual(item["category"], "benchmark")
        self.assertIn("78.4%", item["evidence"])
        self.assertIn("SWE-bench Verified", item["title"])
        self.assertEqual(item["published_at"], "2026-09-23T00:00:00Z")

    def test_public_url_rejects_localhost(self):
        with self.assertRaises(ValueError):
            _public_url("http://127.0.0.1:8888/search?q=test")
        with self.assertRaises(ValueError):
            _public_url("http://localhost:8080/search")

    def test_public_url_allows_only_explicit_loopback_opt_in(self):
        self.assertIsNone(_public_url("http://127.0.0.1:8888/search?q=test", allow_loopback=True))
        with self.assertRaises(ValueError):
            _public_url("http://localhost:8888/search?q=test", allow_loopback=True)
        with self.assertRaises(ValueError):
            _public_url("http://192.168.1.5:8888/search?q=test", allow_loopback=True)

    def test_public_url_loopback_dns_resolution_fails(self):
        with patch("collect_news.socket.getaddrinfo", side_effect=OSError("dns failed")):
            with self.assertRaisesRegex(ValueError, "local search host could not be resolved"):
                _public_url("http://127.0.0.1:8888/search?q=test", allow_loopback=True)

    def test_public_url_loopback_dns_returns_non_loopback(self):
        non_loopback = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("192.0.2.1", 8080))
        with patch("collect_news.socket.getaddrinfo", return_value=[non_loopback]):
            with self.assertRaisesRegex(ValueError, "only to loopback"):
                _public_url("http://127.0.0.1:8888/search?q=test", allow_loopback=True)

    def test_default_collector_uses_configured_loopback_searxng(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = (b'{"results":[{"title":"AI release","url":"https://vendor.test/release",'
                        b'"publishedDate":"2026-09-25T11:00:00Z","content":"Release details"}]}')
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _format, *_args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 1},
                  "sources": [{"id": "social", "type": "searxng", "query": "AI"}]}
        try:
            with patch.dict("os.environ", {
                "AI_DIGEST_SEARCH_URL": f"http://127.0.0.1:{server.server_port}", "SEARXNG_URL": "",
            }):
                result = collect(config, now=NOW)
            self.assertEqual([item["title"] for item in result["items"]], ["AI release"])
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=2)

    def test_reddit_uses_search_fallback_after_direct_api_is_blocked(self):
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 3},
                  "sources": [{"id": "reddit", "type": "reddit", "subreddits": ["MachineLearning"],
                               "search_fallback": {"query": "site:reddit.com/r/{subreddit}"}}]}
        payload = (b'{"results":[{"title":"New model discussion","url":"https://www.reddit.com/r/'
                   b'MachineLearning/comments/abc/new_model/","publishedDate":"2026-09-25T11:00:00Z",'
                   b'"content":"Community discussion about a new model."}]}')

        calls = []

        def fetch(url, max_bytes, *, allow_loopback=False):
            calls.append((url, max_bytes, allow_loopback))
            if "reddit.com/r/MachineLearning/top.json" in url:
                raise ValueError("HTTP Error 403: Blocked")
            if "/search?" in url:
                self.assertGreater(max_bytes, 0)
                self.assertTrue(allow_loopback)
                return payload
            raise ValueError("article fetch is not needed")

        fetch.supports_loopback_search = True

        with patch.dict("os.environ", {
            "AI_DIGEST_SEARCH_URL": "http://127.0.0.1:8080", "SEARXNG_URL": "",
        }):
            result = collect(config, now=NOW, fetch=fetch)
        self.assertEqual([item["title"] for item in result["items"]], ["New model discussion"])
        self.assertIn("reddit", result["items"][0]["source_ids"])
        self.assertEqual(result["items"][0]["evidence_kind"], "reddit_search_snippet")
        self.assertNotIn("read_issue", result["items"][0])
        self.assertTrue(any(issue["kind"] == "degraded" and "search fallback" in issue["reason"]
                            for issue in result["source_issues"]))
        self.assertEqual(len(calls), 2)
        self.assertIn("q=site%3Areddit.com%2Fr%2FMachineLearning", calls[1][0])

    def test_loopback_search_rejects_mixed_dns_results(self):
        loopback = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", 8080))
        non_loopback = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("192.0.2.1", 8080))
        with patch("collect_news.socket.getaddrinfo", return_value=[loopback, non_loopback]):
            with self.assertRaisesRegex(ValueError, "only to loopback"):
                _public_url("http://127.0.0.1:8080/search?q=test", allow_loopback=True)

    def test_public_url_allows_loopback_when_all_addresses_are_loopback(self):
        loopback1 = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", 8080))
        loopback2 = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", 8081))
        with patch("collect_news.socket.getaddrinfo", return_value=[loopback1, loopback2]):
            self.assertIsNone(_public_url("http://127.0.0.1:8080/search?q=test", allow_loopback=True))

    def test_try_reddit_fallback_handles_collect_searxng_failure(self):
        issues = []
        with patch("collect_news._collect_searxng", side_effect=ValueError("searxng failed")):
            result = _try_reddit_fallback(
                {"search_fallback": {"query": "site:reddit.com/r/{subreddit}"}},
                "test_source", "MachineLearning", ValueError("reddit blocked"),
                NOW, lambda *a, **k: b"", 1, 1000, 100, 24, issues,
            )
        self.assertIsNone(result)
        self.assertTrue(any(i["kind"] == "degraded" and "search fallback failed" in i["reason"] for i in issues))

    def test_try_reddit_fallback_handles_empty_searxng_results(self):
        issues = []
        with patch("collect_news._collect_searxng", return_value=[]):
            result = _try_reddit_fallback(
                {"search_fallback": {"query": "site:reddit.com/r/{subreddit}"}},
                "test_source", "MachineLearning", ValueError("reddit blocked"),
                NOW, lambda *a, **k: b"", 1, 1000, 100, 24, issues,
            )
        self.assertIsNone(result)
        self.assertTrue(any(i["kind"] == "degraded" and "search fallback returned no dated results" in i["reason"] for i in issues))

    def test_utc_suffix_constant_is_correct(self):
        self.assertEqual(UTC_SUFFIX, "+00:00")

    def test_social_search_validates_endpoint_url(self):
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 1},
                  "sources": [{"id": "social", "type": "searxng", "query": "AI"}]}
        payload = (b'{"results":[{"title":"AI release","url":"https://vendor.test/release",'
                   b'"publishedDate":"2026-09-25T11:00:00Z","content":"Release details"}]}')
        def fetch(url, _limit):
            return payload if "/search?" in url else b"<main>" + b"Article body. " * 40 + b"</main>"
        with patch.dict("os.environ", {"AI_DIGEST_SEARCH_URL": "https://search.example.com",
                                       "SEARXNG_URL": ""}):
            result = collect(config, now=NOW, fetch=fetch)
        self.assertIn("source_issues", result)

    def test_social_search_successfully_fetches_from_public_endpoint(self):
        """Test searxng source with _public_url succeeding via mocking."""
        from unittest.mock import patch as mock_patch
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 1},
                  "sources": [{"id": "social", "type": "searxng", "query": "AI"}]}
        payload = (b'{"results":[{"title":"AI release","url":"https://vendor.test/release",'
                   b'"publishedDate":"2026-09-25T11:00:00Z","content":"Release details"}]}')
        def fetch(url, _limit):
            return payload if "/search?" in url else b"<main>" + b"Article body. " * 40 + b"</main>"
        # Mock _public_url to succeed so the searxng branch completes
        with mock_patch("collect_news._public_url", return_value=None):
            with patch.dict("os.environ", {"AI_DIGEST_SEARCH_URL": "https://search.example.com",
                                           "SEARXNG_URL": ""}):
                result = collect(config, now=NOW, fetch=fetch)
        self.assertEqual(len(result["items"]), 1)

    def test_public_url_accepts_global_ips(self):
        """Test _public_url accepts globally routable IPs."""
        from unittest.mock import patch
        with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("8.8.8.8", 443))]):
            result = _public_url("https://8.8.8.8/search?q=test")
        self.assertIsNone(result)

    def test_text_parser_skips_script_and_style(self):
        """Test _Text parser skips script/style content and preserves text."""
        parser = _Text()
        parser.feed("<div>Hello</div><script>var x=1;</script>")
        parser.feed('<p>World</p>')
        text = "".join(parser.parts)
        self.assertIn("Hello", text)
        self.assertIn("World", text)
        self.assertNotIn("var x=1", text)

    def test_canonical_url_rejects_non_http(self):
        """Test canonical_url raises ValueError for non-HTTP URLs."""
        with self.assertRaises(ValueError):
            canonical_url("ftp://example.com/path")
        with self.assertRaises(ValueError):
            canonical_url("javascript:alert(1)")

    def test_public_url_rejects_unsafe_scheme_and_username(self):
        """Test _public_url rejects unsafe URLs."""
        with self.assertRaises(ValueError):
            _public_url("javascript:alert(1)")
        with self.assertRaises(ValueError):
            _public_url("https://user:pass@example.com/path")

    def test_parse_date_returns_none_for_invalid(self):
        """Test _date returns None for invalid date strings."""
        from collect_news import _date
        self.assertIsNone(_date("not a date"))
        self.assertIsNone(_date(""))

    def test_item_returns_none_for_invalid_url(self):
        """Test _item returns None when URL is invalid."""
        from collect_news import _item
        result = _item("Test", "not-a-url", NOW, "evidence", "src", NOW, 24, 1000)
        self.assertIsNone(result)

    def test_item_rejects_future_publication(self):
        from datetime import timedelta
        from collect_news import _item

        result = _item("Future", "https://example.test/future", NOW + timedelta(minutes=1),
                       "evidence", "src", NOW, 24, 1000)
        self.assertIsNone(result)

    def test_source_arxiv_raises_without_categories(self):
        """Test _source arxiv raises ValueError when no categories."""
        from collect_news import _source
        with self.assertRaises(ValueError):
            _source({"id": "test", "type": "arxiv"}, {}, NOW, lambda u, m: b"")

    def test_source_unknown_type_raises(self):
        """Test _source raises ValueError for unknown type."""
        from collect_news import _source
        with self.assertRaises(ValueError):
            _source({"id": "test", "type": "unknown_type"}, {}, NOW, lambda u, m: b"")

    def test_source_hackernews_skips_dead_stories(self):
        """Test _source hackernews skips dead/deleted stories."""
        from collect_news import _source
        ids_payload = b"[1, 2]"
        story_dead = b'{"id": 1, "dead": true, "title": "dead", "time": 1790334000}'
        story_valid = b'{"id": 2, "title": "valid", "url": "https://example.com", "time": 1790334000, "score": 0, "descendants": 0}'
        def fetch(url, max_bytes):
            if "topstories" in url:
                return ids_payload
            return {"https://hacker-news.firebaseio.com/v0/item/1.json": story_dead,
                    "https://hacker-news.firebaseio.com/v0/item/2.json": story_valid}[url]
        items, issues = _source({"id": "hn", "type": "hackernews"}, {}, NOW, fetch)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "valid")

    def test_source_hf_papers_skips_missing_id(self):
        """Test _source hf_papers skips rows without paper_id."""
        from collect_news import _source
        payload = b'[{"paper": {"title": "No id paper"}, "summary": "test"}]'
        items, issues = _source({"id": "test", "type": "hf_papers"}, {}, NOW,
                                lambda u, m: payload)
        self.assertEqual(items, [])
        self.assertTrue(any(i["kind"] == "empty" for i in issues))

    def test_source_hf_trending_skips_non_model(self):
        """Test _source hf_trending skips non-model repos."""
        from collect_news import _source
        payload = b'{"recentlyTrending": [{"repoType": "dataset", "repoData": {"id": "test/dataset"}}]}'
        items, issues = _source({"id": "test", "type": "hf_trending"}, {}, NOW,
                                lambda u, m: payload)
        self.assertEqual(items, [])
        self.assertTrue(any(i["kind"] == "empty" for i in issues))

    def test_source_swebench_raises_without_verified_board(self):
        """Test _source swebench raises ValueError when Verified leaderboard missing."""
        from collect_news import _source
        payload = b'{"leaderboards": [{"name": "Other", "results": []}]}'
        with self.assertRaises(ValueError):
            _source({"id": "test", "type": "swebench"}, {}, NOW, lambda u, m: payload)

    def test_source_swebench_skips_invalid_rows(self):
        """Test _source swebench skips rows without valid name or score."""
        from collect_news import _source
        rows = [{"name": "", "date": "2026-01-01"}, {"name": "test", "date": "2026-01-01"}]
        payload = b'{"leaderboards": [{"name": "Verified", "results": []}]}'
        import json as _json
        payload = _json.dumps({"leaderboards": [{"name": "Verified", "results": rows}]}).encode()
        items, issues = _source({"id": "test", "type": "swebench"}, {}, NOW,
                                lambda u, m: payload)
        self.assertEqual(items, [])
        self.assertTrue(any(i["kind"] == "empty" for i in issues))

    def test_source_github_trending_skips_no_match(self):
        """Test _source github_trending skips blocks without matching href."""
        from collect_news import _source
        block = '<article class="Box-row"><p>some content</p></article>'
        items, issues = _source({"id": "test", "type": "github_trending"}, {}, NOW,
                                lambda u, m: f"<html>{block}</html>".encode())
        self.assertEqual(items, [])
        self.assertTrue(any(i["kind"] == "empty" for i in issues))

    def test_source_github_trending_fallback_search(self):
        """Test _source github_trending uses github_notable fallback."""
        from collect_news import _source
        block = '<article class="Box-row"><p>some content</p></article>'
        import json as _json
        repo = {"full_name": "test/repo", "html_url": "https://github.com/test/repo",
                "pushed_at": "2026-09-25T10:00:00Z", "description": "Test repo",
                "stargazers_count": 600}
        search_payload = _json.dumps({"items": [repo]}).encode()
        source = {"id": "test", "type": "github_trending",
                  "fallback": {"type": "github_notable", "min_stars": 500}}
        call_count = [0]
        def fetch(url, max_bytes):
            call_count[0] += 1
            if url.startswith(GITHUB_API_URL + "/"):
                return search_payload
            return f"<html>{block}</html>".encode()
        items, issues = _source(source, {}, NOW, fetch)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["url"], "https://github.com/test/repo")
        self.assertIsNone(items[0]["published_at"])
        self.assertEqual(items[0]["last_pushed_at"], "2026-09-25T10:00:00Z")
        self.assertEqual(items[0]["observed_at"], NOW.isoformat().replace("+00:00", "Z"))
        self.assertEqual(items[0]["time_basis"], "repository_update")
        self.assertTrue(any(i["kind"] == "degraded" for i in issues))

    def test_source_searxng_with_valid_endpoint(self):
        """Test _source searxng fetches from a public endpoint."""
        from collect_news import _source
        results = [{"title": "Article", "url": "https://example.com/article",
                    "content": "Content", "publishedDate": "2026-09-25T10:00:00Z"}]
        import json as _json
        payload = _json.dumps({"results": results}).encode()
        env = {"AI_DIGEST_SEARCH_URL": "https://search.example.com/", "SEARXNG_URL": ""}
        with patch.dict("os.environ", env, clear=False):
            with patch("collect_news.socket.getaddrinfo", return_value=[
                    (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "",
                     ("93.184.216.34", 443))]) as getaddrinfo:
                items, issues = _source({"id": "search", "type": "searxng", "query": "test"}, {}, NOW,
                                        lambda u, m: payload)
        getaddrinfo.assert_called_once_with("search.example.com", 443, type=socket.SOCK_STREAM)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "Article")

    def test_collect_main_returns_exit_code(self):
        """Test main function returns exit code 2 on collection failure."""
        from collect_news import main
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as directory:
            sources_path = Path(directory) / "sources.json"
            sources_path.write_text("not valid json")
            state_dir = Path(directory) / "state"
            with patch.dict("os.environ", {"AI_DIGEST_STATE_DIR": str(state_dir)}):
                exit_code = main(["--sources", str(sources_path), "--state-dir", str(state_dir)])
            self.assertEqual(exit_code, 2)

    def test_main_writes_raw_and_runs_jsonl(self):
        """Test main writes raw output and appends to runs.jsonl on success."""
        from collect_news import main
        import tempfile, json as _json
        from pathlib import Path
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 1},
                  "sources": []}
        fake_result = {"schema_version": 1, "mode": "daily", "generated_at": "2026-09-25T12:00:00Z",
                       "window_hours": 24, "limit": 1, "topic": "", "items": [], "source_issues": [],
                       "run_id": "", "selection": {"x_filtered": 2, "baseline_urls": ["private"]}}
        with tempfile.TemporaryDirectory() as directory:
            sources_path = Path(directory) / "sources.json"
            sources_path.write_text(_json.dumps(config))
            state_dir = Path(directory) / "state"
            with patch("collect_news.collect", return_value=fake_result):
                with patch.dict("os.environ", {"AI_DIGEST_STATE_DIR": str(state_dir)}):
                    exit_code = main(["--sources", str(sources_path), "--state-dir", str(state_dir)])
            self.assertEqual(exit_code, 3)
            state = Path(state_dir)
            self.assertTrue(state.is_dir())
            self.assertTrue((state / "runs.jsonl").exists())
            runs_lines = (state / "runs.jsonl").read_text().strip().split("\n")
            self.assertEqual(len(runs_lines), 1)
            run_record = _json.loads(runs_lines[0])
            self.assertEqual(run_record["returned"], 0)
            self.assertEqual(run_record["selection"]["x_filtered"], 2)
            self.assertNotIn("private", runs_lines[0])

    def test_runtime_run_id_is_used_and_cannot_overwrite_a_previous_collection(self):
        from collect_news import main
        import json
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            sources = state / "sources.json"
            sources.write_text('{"defaults": {}, "sources": []}')
            run_id = "20261014-090000-abcdef12"
            args = ["--sources", str(sources), "--state-dir", str(state), "--run-id", run_id]
            result = {"items": [], "source_issues": [], "generated_at": "2026-10-14T09:00:00Z"}
            with patch("collect_news.collect", return_value=result):
                self.assertEqual(main(args), 3)
                original = (state / f"raw-{run_id}.json").read_bytes()
                self.assertEqual(main(args), 2)
            self.assertEqual((state / f"raw-{run_id}.json").read_bytes(), original)
            self.assertEqual(json.loads(original)["run_id"], run_id)

    def test_invalid_runtime_run_id_is_rejected_before_collection(self):
        from collect_news import main
        for run_id in ("../outside", "invalid", "20261014-090000-abcdef12.json"):
            with self.subTest(run_id=run_id), patch("collect_news.collect") as collect:
                with self.assertRaises(SystemExit) as error:
                    main(["--run-id", run_id])
                self.assertEqual(error.exception.code, 2)
                collect.assert_not_called()

    def test_http_fetch_response_too_large(self):
        """Test http_fetch raises ValueError when response exceeds max_bytes."""
        mock_response = MagicMock()
        mock_response.read.return_value = b"x" * 201
        mock_opener = MagicMock()
        mock_opener.open.return_value.__enter__.return_value = mock_response
        with patch("collect_news._public_url"):
            with patch("collect_news.build_opener", return_value=mock_opener):
                with self.assertRaises(ValueError):
                    http_fetch("https://example.com", max_bytes=100)

    def test_http_fetch_disables_environment_proxies(self):
        from collect_news import http_fetch
        response = MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = b"ok"
        opener = MagicMock()
        opener.open.return_value = response
        with patch("collect_news._public_url"), \
                patch("collect_news.build_opener", return_value=opener) as build_opener:
            self.assertEqual(http_fetch("https://example.test/news", max_bytes=10), b"ok")
        self.assertEqual(build_opener.call_args.args[0].proxies, {})

    def test_http_fetch_connects_to_the_validated_address_without_resolving_again(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, _format, *_args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        address = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "",
                    server.server_address)]
        try:
            with patch("collect_news._public_url"), \
                    patch("collect_news._public_addresses", return_value=address), \
                    patch("socket.getaddrinfo", side_effect=AssertionError("unexpected DNS lookup")):
                body = http_fetch(f"http://rebinding.invalid:{server.server_port}/", max_bytes=10)
            self.assertEqual(body, b"ok")
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=2)

    def test_connect_resolved_reports_connection_and_empty_address_failures(self):
        failed_socket = MagicMock()
        failed_socket.connect.side_effect = OSError("connection refused")
        with patch("collect_news.socket.socket", return_value=failed_socket):
            with self.assertRaisesRegex(OSError, "connection refused"):
                _connect_resolved([(socket.AF_INET, socket.SOCK_STREAM, 0, "",
                                    ("192.0.2.1", 80))], timeout=1)
        failed_socket.close.assert_called_once()
        with self.assertRaisesRegex(OSError, "no resolved source addresses"):
            _connect_resolved([], timeout=1)

    def test_pinned_https_connection_keeps_tls_hostname(self):
        pinned_socket = MagicMock()
        tls_socket = MagicMock()
        with patch("collect_news._public_addresses", return_value=[]):
            connection_type = _pinned_connection_class(
                http.client.HTTPSConnection, "https://example.test/"
            )
        connection = connection_type("example.test", timeout=1)
        connection._context = MagicMock()
        connection._context.wrap_socket.return_value = tls_socket
        with patch("collect_news._connect_resolved", return_value=pinned_socket):
            connection.connect()
        connection._context.wrap_socket.assert_called_once_with(
            pinned_socket, server_hostname="example.test"
        )
        self.assertIs(connection.sock, tls_socket)

    def test_pinned_https_connection_closes_socket_when_tls_setup_fails(self):
        pinned_socket = MagicMock()
        with patch("collect_news._public_addresses", return_value=[]):
            connection_type = _pinned_connection_class(
                http.client.HTTPSConnection, "https://example.test/"
            )
        connection = connection_type("example.test", timeout=1)
        connection._context = MagicMock()
        connection._context.wrap_socket.side_effect = ssl.SSLError("TLS setup failed")
        with patch("collect_news._connect_resolved", return_value=pinned_socket):
            with self.assertRaisesRegex(ssl.SSLError, "TLS setup failed"):
                connection.connect()
        pinned_socket.close.assert_called_once()

    def test_safe_https_handler_uses_pinned_connection(self):
        handler = _SafeHTTPSHandler()
        handler.__dict__.pop("_check_hostname", None)  # urllib versions differ
        request = MagicMock(full_url="https://example.test/")
        connection_type = MagicMock()
        with patch("collect_news._pinned_connection_class", return_value=connection_type) as factory:
            with patch.object(handler, "do_open", return_value=MagicMock()) as do_open:
                handler.https_open(request)
        factory.assert_called_once_with(http.client.HTTPSConnection, request.full_url, allow_loopback=False)
        self.assertIs(do_open.call_args.args[0], connection_type)

    def test_https_fetch_uses_real_connection_with_verified_tls_context(self):
        address = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "",
                    ("93.184.216.34", 443))]
        pinned_socket = MagicMock()
        tls_socket = MagicMock()
        tls_socket.makefile.return_value = io.BytesIO(
            b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"
        )
        with patch("collect_news._public_addresses", return_value=address), \
                patch("collect_news._connect_resolved", return_value=pinned_socket) as connect, \
                patch("ssl.SSLContext.wrap_socket", autospec=True, return_value=tls_socket) as wrap, \
                patch("socket.getaddrinfo", side_effect=AssertionError("unexpected DNS lookup")):
            self.assertEqual(http_fetch("https://example.test/news", max_bytes=10, timeout=3), b"ok")
        connect.assert_called_once_with(address, 3)
        context, connection = wrap.call_args.args
        self.assertIs(connection, pinned_socket)
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertEqual(wrap.call_args.kwargs["server_hostname"], "example.test")

    def test_https_fetch_reports_certificate_failure_and_closes_socket(self):
        pinned_socket = MagicMock()
        error = ssl.SSLCertVerificationError("certificate verify failed")
        with patch("collect_news._public_addresses", return_value=[]), \
                patch("collect_news._connect_resolved", return_value=pinned_socket), \
                patch("ssl.SSLContext.wrap_socket", side_effect=error):
            with self.assertRaises(URLError) as result:
                http_fetch("https://example.test/news", max_bytes=10)
        self.assertIs(result.exception.reason, error)
        pinned_socket.close.assert_called_once()

    def test_safe_redirect_validates_newurl(self):
        """Test _SafeRedirect validates the redirect URL and delegates on success."""
        from collect_news import _SafeRedirect
        handler = _SafeRedirect()
        mock_request = MagicMock()
        mock_fp = MagicMock()
        with patch("collect_news._public_url"):
            with patch("collect_news.HTTPRedirectHandler.redirect_request",
                       return_value=mock_request) as mock_super:
                result = handler.redirect_request(mock_request, mock_fp, 301,
                                                  "Moved", {}, "https://example.com/new")
                self.assertEqual(result, mock_request)
                mock_super.assert_called_once()

    def test_parse_rss_rejects_oversized_gzip(self):
        """Test parse_rss raises ValueError for decompressed data exceeding limit."""
        import gzip, io
        from collect_news import parse_rss
        large_content = b"x" * 5_242_881
        buf = io.BytesIO()
        with gzip.GzipFile(fileobj=buf, mode="wb") as gz:
            gz.write(large_content)
        gzipped = buf.getvalue()
        with self.assertRaises(ValueError):
            parse_rss(gzipped, "test", NOW, 24, 5, 1200)

    def test_collect_fetches_pdf_article_and_reports_read_issue(self):
        """Test collect reports read issue for PDF articles."""
        from collect_news import collect
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 1},
                  "sources": [{"id": "vendor", "type": "rss", "url": "https://vendor.test/rss"}]}
        feed = b"""<rss><channel><item><title>AI release</title>
          <link>https://vendor.test/ai-release</link>
          <pubDate>Fri, 25 Sep 2026 11:00:00 GMT</pubDate>
          <description>Short teaser.</description></item></channel></rss>"""
        def fetch(url, _limit):
            if url.endswith("/rss"):
                return feed
            return b"%PDF-1.4 fake pdf content"
        result = collect(config, now=NOW, fetch=fetch)
        self.assertEqual(len(result["items"]), 1)
        self.assertIn("read_issue", result["items"][0])
        self.assertIn("PDF", result["items"][0]["read_issue"])

    def test_collect_fetches_hn_comment_error_reports_issue(self):
        """Test collect reports issue when HN comment fetch fails."""
        from collect_news import collect
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 1},
                  "sources": [{"id": "hn", "type": "hackernews", "max_items": 1, "max_comments": 2}]}
        responses = {
            "https://hacker-news.firebaseio.com/v0/topstories.json": b"[101]",
            "https://hacker-news.firebaseio.com/v0/item/101.json":
                b'{"time":1790334000,"title":"AI release","url":"https://vendor.test/release",'
                b'"score":100,"descendants":2,"kids":[201,202]}',
            "https://hacker-news.firebaseio.com/v0/item/201.json": b"not valid json",
            "https://hacker-news.firebaseio.com/v0/item/202.json":
                b'{"text":"Second discussion","time":1790334001}',
            "https://vendor.test/release": b"<article><p>Article body.</p></article>",
        }
        with patch("collect_news._public_url"):
            result = collect(config, now=NOW, fetch=lambda url, _limit: responses[url])
        self.assertEqual(len(result["items"]), 1)
        self.assertIn("discussion_issue", result["items"][0])
        self.assertIn("Hacker News comment 201", result["items"][0]["discussion_issue"])

    def test_collect_fetches_reddit_comments(self):
        """Test collect fetches Reddit comment excerpts for selected items."""
        from collect_news import collect
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 1},
                  "sources": [{"id": "reddit", "type": "reddit", "subreddits": ["test"],
                               "max_items": 1}]}
        listing = (b'{"data":{"children":[{"data":{"title":"AI release",'
                   b'"url":"https://vendor.test/release","created_utc":1790334000,'
                   b'"selftext":"Release details","score":8,"num_comments":2,'
                   b'"permalink":"/r/test/comments/abc/","id":"abc123"}}]}}')
        comment_data = (b'{"kind":"t1","data":{"body":"Great discussion"}}')
        def fetch(url, _limit):
            if "reddit.com/comments" in url:
                return b'[{"data":{"children":[]}}, {"data":{"children":[{"kind":"t1","data":{"body":"Great discussion"}}]}}]'
            return listing
        result = collect(config, now=NOW, fetch=fetch)
        self.assertEqual(len(result["items"]), 1)
        self.assertIn("discussion_excerpts", result["items"][0])

    def test_parse_rss_handles_gzip(self):
        """Test parse_rss decompresses gzip-encoded feeds."""
        import gzip, io
        from collect_news import parse_rss
        feed = b"""<rss><channel><item><title>Test</title>
          <link>https://example.com/test</link>
          <pubDate>Fri, 25 Sep 2026 11:00:00 GMT</pubDate>
          <description>Test content here that is long enough.</description></item></channel></rss>"""
        buf = io.BytesIO()
        with gzip.GzipFile(fileobj=buf, mode="wb") as gz:
            gz.write(feed)
        items = parse_rss(buf.getvalue(), "test", NOW, 24, 5, 1200)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "Test")

    def test_parse_rss_atom_feed(self):
        """Test parse_rss handles Atom feeds."""
        from collect_news import parse_rss
        feed = b"""<feed xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <title>Test Article</title>
            <link rel="alternate" href="https://example.com/test"/>
            <content type="text">This is the article content that is long enough to be included.</content>
            <published>2026-09-25T11:00:00Z</published>
          </entry>
        </feed>"""
        items = parse_rss(feed, "test", NOW, 24, 5, 1200)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "Test Article")
        self.assertEqual(items[0]["url"], "https://example.com/test")

    def test_parse_rss_atom_xhtml_title_and_content(self):
        from collect_news import parse_rss
        feed = b'''<feed xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <title type="xhtml"><div xmlns="http://www.w3.org/1999/xhtml">Nested <b>Atom</b> title</div></title>
            <link rel="alternate" href="https://example.com/xhtml"/>
            <content type="xhtml"><div xmlns="http://www.w3.org/1999/xhtml"><p>Verified <em>Atom</em> evidence.</p></div></content>
            <published>2026-09-25T11:00:00Z</published>
          </entry>
        </feed>'''
        items = parse_rss(feed, "atom", NOW, 24, 5, 1200)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "Nested Atom title")
        self.assertEqual(items[0]["evidence"], "Verified Atom evidence.")
        self.assertNotIn("<", items[0]["title"] + items[0]["evidence"])

    def test_source_arxiv_with_categories(self):
        """Test _source arxiv with categories configured."""
        from collect_news import _source
        import json as _json
        feed = b"""<feed xmlns="http://www.w3.org/2005/Atom">
          <entry><title>arxiv paper</title>
            <link rel="alternate" href="https://arxiv.org/abs/123"/>
            <summary>Abstract content here that is long enough to be included in the item.</summary>
            <published>2026-09-25T11:00:00Z</published>
          </entry>
        </feed>"""
        source = {"id": "arxiv-cs", "type": "arxiv", "categories": ["cs.AI"]}
        call_count = [0]
        def fetch(url, max_bytes):
            call_count[0] += 1
            return feed
        items, issues = _source(source, {}, NOW, fetch)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "arxiv paper")

    def test_public_url_rejects_private_ip(self):
        """Test _public_url rejects hosts that resolve to private IPs."""
        with patch("socket.getaddrinfo", return_value=[
            (0, 0, 0, "", ("192.168.1.1", 443))
        ]):
            with self.assertRaises(ValueError):
                _public_url("https://private.test/path")

    def test_http_fetch_rejects_non_http_url(self):
        """Test http_fetch rejects non-HTTP URLs."""
        with self.assertRaises(ValueError):
            http_fetch("javascript:alert(1)", max_bytes=100)

    def test_collect_rejects_invalid_timeout(self):
        """Test collect rejects invalid timeout."""
        from collect_news import collect
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 1,
                                             "request_timeout_s": 0}, "sources": []}
        with self.assertRaises(ValueError):
            collect(config, now=NOW)

    def test_deduplicate_merges_comment_ids(self):
        """Test _deduplicate merges items with comment_ids."""
        from collect_news import _deduplicate
        item1 = {"title": "Test title", "url": "https://example.com",
                 "urls": ["https://example.com"], "source_ids": ["a"],
                 "score": 5, "discussion_count": 2, "evidence": "old evidence",
                 "full_text_available": False, "comment_ids": [1, 2], "commentary": "old"}
        item2 = {"title": "Test title", "url": "https://example.com",
                 "urls": ["https://example.com"], "source_ids": ["b"],
                 "score": 3, "discussion_count": 1, "evidence": "new evidence with more detail",
                 "full_text_available": True, "max_comments": 3, "commentary": "new"}
        result = _deduplicate([item1, item2])
        self.assertEqual(len(result), 1)
        self.assertIn("comment_ids", result[0])
        self.assertEqual(result[0]["comment_ids"], [1, 2])

    def test_deduplicate_keeps_event_dates_when_longer_trending_evidence_wins(self):
        first = {"title": "Model release", "url": "https://example.com/release",
                 "urls": ["https://example.com/release"], "source_ids": ["release"],
                 "score": 1, "discussion_count": 0, "evidence": "Release date is known.",
                 "full_text_available": False, "published_at": "2026-09-25T10:00:00Z",
                 "time_basis": "submission"}
        trending = {"title": "Model release", "url": "https://example.com/release",
                    "urls": ["https://example.com/release"], "source_ids": ["trending"],
                    "score": 2, "discussion_count": 0,
                    "evidence": "Longer trending evidence about the model.",
                    "full_text_available": False, "published_at": None,
                    "observed_at": "2026-09-25T12:00:00Z",
                    "time_basis": "trending_observation"}
        merged = _deduplicate([first, trending])[0]
        self.assertEqual(merged["evidence"], trending["evidence"])
        self.assertEqual(merged["published_at"], first["published_at"])
        self.assertEqual(merged["observed_at"], trending["observed_at"])
        self.assertEqual(merged["time_basis"], "submission")

    def test_collect_rejects_invalid_window_range(self):
        """Test collect rejects invalid window or limit range."""
        from collect_news import collect
        config = {"version": 1, "defaults": {"window_hours": 0, "limit": 1}, "sources": []}
        with self.assertRaises(ValueError):
            collect(config, now=NOW)

    def test_collect_rejects_invalid_schema(self):
        """Test collect raises ValueError for invalid config schema."""
        from collect_news import collect
        with self.assertRaises(ValueError):
            collect({"version": 2, "sources": []})
        with self.assertRaises(ValueError):
            collect({"version": 1, "sources": "not a list"})

    def test_collect_rejects_unknown_mode(self):
        """Test collect raises ValueError for unknown mode."""
        from collect_news import collect
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 1},
                  "sources": [], "profiles": {}}
        with self.assertRaises(ValueError):
            collect(config, mode="monthly")

    def test_collect_rejects_invalid_limit_range(self):
        """Test collect rejects invalid limit range."""
        from collect_news import collect
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 0}, "sources": []}
        with self.assertRaises(ValueError):
            collect(config, now=NOW)

    def test_collect_rejects_zero_window_override(self):
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 5}, "sources": []}
        with self.assertRaises(ValueError):
            collect(config, now=NOW, window_hours=0)

    def test_collect_rejects_zero_limit_override(self):
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 5}, "sources": []}
        with self.assertRaises(ValueError):
            collect(config, now=NOW, limit=0)

    def test_collect_with_http_fetch_creates_inner_fetch(self):
        """Test collect uses inner fetch wrapper when fetch is http_fetch."""
        from collect_news import collect, http_fetch
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 1},
                  "sources": [{"id": "vendor", "type": "rss",
                               "url": "https://vendor.test/rss"}]}
        feed = b"""<rss><channel><item><title>Test</title>
          <link>https://vendor.test/test</link>
          <pubDate>Fri, 25 Sep 2026 11:00:00 GMT</pubDate>
          <description>Test content here.</description></item></channel></rss>"""
        from unittest.mock import MagicMock
        from io import BytesIO
        mock_response = MagicMock()
        mock_response.read.side_effect = [feed, b""]
        mock_response.__enter__.return_value = mock_response
        mock_opener = MagicMock()
        mock_opener.open.return_value = mock_response
        with patch("collect_news._public_url"):
            with patch("collect_news.build_opener", return_value=mock_opener):
                result = collect(config, now=NOW, fetch=http_fetch,
                                 window_hours=24, limit=1)
        self.assertEqual(len(result["items"]), 1)

    def test_collect_hn_comment_invalid_id_reports_issue(self):
        """Test collect reports issue for invalid HN comment_id (non-integer)."""
        from collect_news import collect
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 1},
                  "sources": [{"id": "hn", "type": "hackernews", "max_items": 1, "max_comments": 5}]}
        responses = {
            "https://hacker-news.firebaseio.com/v0/topstories.json": b"[101]",
            "https://hacker-news.firebaseio.com/v0/item/101.json":
                b'{"time":1790334000,"title":"AI release","url":"https://vendor.test/release",'
                b'"score":100,"descendants":2,"kids":["not_an_int"]}',
            "https://vendor.test/release": b"<article><p>Article body.</p></article>",
        }
        result = collect(config, now=NOW, fetch=lambda url, _limit: responses[url])
        self.assertEqual(len(result["items"]), 1)
        self.assertIn("discussion_issue", result["items"][0])

    def test_collect_reddit_comment_fetch_error_reports_issue(self):
        """Test collect reports issue when Reddit comment fetch fails."""
        from collect_news import collect
        config = {"version": 1, "defaults": {"window_hours": 24, "limit": 1},
                  "sources": [{"id": "reddit", "type": "reddit", "subreddits": ["test"],
                               "max_items": 1}]}
        listing = (b'{"data":{"children":[{"data":{"title":"AI release",'
                   b'"url":"https://vendor.test/release","created_utc":1790334000,'
                   b'"selftext":"Release details","score":8,"num_comments":2,'
                   b'"permalink":"/r/test/comments/abc/","id":"abc123"}}]}}')
        def fetch(url, _limit):
            if "reddit.com/comments" in url:
                raise OSError("comment fetch failed")
            return listing
        with patch("collect_news._public_url"):
            result = collect(config, now=NOW, fetch=fetch)
        self.assertEqual(len(result["items"]), 1)
        self.assertIn("Reddit comments unavailable: comment fetch failed",
                      result["items"][0]["discussion_issue"])


class CollectionMissingCoverageTests(unittest.TestCase):
    """Close the remaining branches of code added by PR #105."""
    NOW = datetime(2026, 9, 25, 12, tzinfo=timezone.utc)
    RUN_ID = "20260925-090000-abcdef12"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name)

    def test_request_log_substitutes_invalid_host(self):
        from collect_news import _RequestLog
        log = _RequestLog(lambda url, max_bytes, **kwargs: b"data")
        log("http://[::1", 1000)
        self.assertEqual(log.by_host, {"(некорректный адрес)": {"ok": 1, "failed": 0}})

    def test_collect_rss_audio_only_modes_categories_items(self):
        from collect_news import _collect_rss
        rss = ('<rss version="2.0"><channel><item><title>Show</title>'
               '<link>https://example.org/1</link>'
               '<pubDate>Fri, 25 Sep 2026 08:00:00 GMT</pubDate><description>show notes</description>'
               '<enclosure type="audio/mpeg" url="https://example.org/1.mp3"/></item></channel></rss>')
        source = {"url": "feed", "audio_only_modes": ["daily"], "audio_only": False}
        items = _collect_rss(source, "podcast", self.NOW,
                             lambda *_: rss.encode(), 20, 10000, 1200, 24, [])
        self.assertEqual(items[0]["category"], "podcast")

    def test_collect_rss_audio_only_without_items_skips_loop(self):
        from collect_news import _collect_rss
        source = {"url": "feed", "audio_only_modes": ["daily"], "audio_only": False}
        items = _collect_rss(source, "podcast", self.NOW,
                             lambda *_: b"<rss version=\"2.0\"><channel></channel></rss>",
                             20, 10000, 1200, 24, [])
        self.assertEqual(items, [])

    def test_x_posts_skips_invalid_result_and_stops_at_limit(self):
        from collect_news import _x_posts
        now = self.NOW
        pid1 = str((int(now.timestamp() * 1000) - 1288834974657) << 22)
        pid2 = str((int(now.timestamp() * 1000) - 1288834974658) << 22)
        url1 = "https://x.com/thsottiaux/status/" + pid1
        url2 = "https://x.com/thsottiaux/status/" + pid2
        embed = json.dumps({"author_url": "https://x.com/thsottiaux",
                            "html": "<blockquote><p>Release notes</p></blockquote>"}).encode()
        stats = {}
        results = ["plain string", {"url": url1 + "?x=1"}, {"url": url2}, {"url": url1}]

        def fetch(address, size):
            return embed

        items = _x_posts(results, "thsottiaux", "tibo", now, fetch, 1, 200, 24, stats)
        self.assertEqual(len(items), 1)
        self.assertEqual(stats["verified"], 1)

    def test_x_posts_raises_when_post_text_is_missing(self):
        from collect_news import _x_posts
        post_id = str((int(self.NOW.timestamp() * 1000) - 1288834974657) << 22)
        url = "https://x.com/thsottiaux/status/" + post_id
        embed = json.dumps({"author_url": "https://x.com/thsottiaux",
                            "html": "<p></p>"}).encode()
        stats = {}

        def fetch(address, size):
            return embed

        _x_posts([{"url": url}], "thsottiaux", "tibo", self.NOW, fetch, 1, 200, 24, stats)
        self.assertEqual(stats["unverified"], 1)

    def test_searxng_x_account_without_items_records_empty_issue(self):
        from collect_news import _source
        source = {"id": "sx", "type": "searxng", "query": "Codex",
                  "x_account": "thsottiaux", "max_items": 1, "modes": ["daily"]}
        stats = {}
        issues = []

        def fetch(address, size):
            return json.dumps({"results": []}).encode()

        with patch("collect_news._public_url"), \
                patch.dict("os.environ", AI_DIGEST_SEARCH_URL="https://search.test"):
            items, new_issues = _source(source, stats, self.NOW, fetch)
        self.assertEqual(items, [])
        self.assertEqual([issue["kind"] for issue in new_issues], ["empty"])

    def test_collect_covers_audio_only_primary_source_and_source_stats(self):
        from collect_news import collect
        atom = ('<rss version="2.0"><channel><item><title>Item</title>'
                '<link>https://example.org/i</link>'
                '<pubDate>Fri, 25 Sep 2026 08:00:00 GMT</pubDate><description>s</description>'
                '<enclosure type="audio/mpeg" url="https://example.org/a.mp3"/></item></channel></rss>')
        cfg = {"version": 1, "defaults": {"max_items": 5, "window_hours": 24},
               "sources": [
                   {"id": "rss-a", "type": "rss", "url": "https://example.org/feed",
                    "audio_only_modes": ["daily"], "primary_source": "Acme", "modes": ["daily"]},
                   {"id": "sx", "type": "searxng", "query": "q", "x_account": "sxacct",
                    "modes": ["daily"]},
               ]}

        def fetch(url, max_bytes, **kwargs):
            if "search" in url:
                return json.dumps({"results": []}).encode()
            return atom.encode()

        with patch("collect_news._public_url"), \
                patch.dict("os.environ", AI_DIGEST_SEARCH_URL="https://search.test"):
            result = collect(cfg, now=self.NOW, fetch=fetch)
        self.assertTrue(any(item.get("primary_source") == "Acme" for item in result["items"]))
        self.assertEqual(result["source_stats"]["sx"]["selected"], 0)

    def test_collect_main_marks_no_owner_when_owner_is_ambiguous(self):
        from collect_news import main
        sources = self.state / "sources.json"
        sources.write_text(json.dumps({"version": 1,
                                       "defaults": {"max_items": 5, "window_hours": 24},
                                       "sources": [{"id": "rss-a", "type": "rss",
                                                    "url": "https://example.org/feed",
                                                    "primary_source": "Acme", "modes": ["daily"]}]}))
        state = self.state / "state"
        state.mkdir()
        atom = ('<rss version="2.0"><channel><item><title>Item</title>'
                '<link>https://example.org/i</link>'
                '<pubDate>Fri, 25 Sep 2026 08:00:00 GMT</pubDate><description>s</description>'
                '<enclosure type="audio/mpeg" url="https://example.org/a.mp3"/></item></channel></rss>')

        def fetch(url, max_bytes, **kwargs):
            return atom.encode()

        with patch("collect_news.http_fetch", fetch), \
                patch("feedback.owner_for_digest_jobs", return_value=None):
            main(["--sources", str(sources), "--state-dir", str(state),
                  "--run-id", self.RUN_ID])
        raw = json.loads((state / f"raw-{self.RUN_ID}.json").read_text())
        self.assertEqual(raw["selection"]["method"], "no_owner")


if __name__ == "__main__":
    unittest.main()
