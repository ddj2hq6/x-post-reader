import contextlib
import email.message
import importlib.util
import io
import json
import os
import sys
import tempfile
import types
import unittest
import urllib.error
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import xpost  # noqa: E402


def _make_http_error(code, reason="Error", body=b"", headers=None, url="https://api.fxtwitter.com/test"):
    hdrs = email.message.Message()
    for k, v in (headers or {}).items():
        hdrs[k] = v
    return urllib.error.HTTPError(url, code, reason, hdrs, io.BytesIO(body))


class _FakeResponse:
    def __init__(self, payload: bytes):
        self._payload = payload

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TestParseRef(unittest.TestCase):
    def test_standard_x_url(self):
        self.assertEqual(
            xpost.parse_ref("https://x.com/OpenAI/status/2097151445883899913"),
            ("OpenAI", "2097151445883899913"),
        )

    def test_twitter_mobile_with_query(self):
        self.assertEqual(
            xpost.parse_ref("  https://mobile.twitter.com/user_1/status/1234567890123456789?s=20&t=abc  "),
            ("user_1", "1234567890123456789"),
        )

    def test_without_scheme(self):
        self.assertEqual(
            xpost.parse_ref("www.x.com/elonmusk/status/1234567890123456789"),
            ("elonmusk", "1234567890123456789"),
        )

    def test_bare_id(self):
        self.assertEqual(
            xpost.parse_ref("2097151445883899913"),
            (None, "2097151445883899913"),
        )

    def test_invalid_inputs(self):
        for bad in ("", "   ", "12345", "https://example.com/status/1234567890", "not-a-tweet"):
            self.assertEqual(xpost.parse_ref(bad), (None, None), msg=bad)


class TestNormaliseSyndication(unittest.TestCase):
    def test_basic_fields_and_full_text_preference(self):
        raw = {
            "id_str": "1234567890123456789",
            "full_text": "full body",
            "text": "truncated",
            "created_at": "2026-01-01T00:00:00Z",
            "favorite_count": 42,
            "retweet_count": 7,
            "conversation_count": 3,
            "user": {"name": "Alice", "screen_name": "alice", "followers_count": 999},
        }
        out = xpost._normalise_syndication(raw)
        self.assertEqual(out["url"], "https://x.com/alice/status/1234567890123456789")
        self.assertEqual(out["text"], "full body")
        self.assertEqual(out["likes"], 42)
        self.assertEqual(out["retweets"], 7)
        self.assertEqual(out["replies"], 3)
        self.assertEqual(out["author"], {"name": "Alice", "screen_name": "alice", "followers": 999})
        self.assertIsNone(out["media"])

    def test_media_normalisation_photos_and_video(self):
        raw = {
            "id_str": "1111111111111111111",
            "text": "media post",
            "user": {"name": "Bob", "screen_name": "bob"},
            "photos": [{"url": "https://pbs.twimg.com/media/p1.jpg"}],
            "mediaDetails": [
                {"type": "photo", "media_url_https": "https://pbs.twimg.com/media/p1.jpg"},
                {"type": "photo", "media_url_https": "https://pbs.twimg.com/media/p2.jpg"},
                {
                    "type": "video",
                    "video_info": {
                        "variants": [
                            {"content_type": "application/x-mpegURL", "url": "https://v.example/a.m3u8"},
                            {"content_type": "video/mp4", "bitrate": 832000, "url": "https://v.example/low.mp4"},
                            {"content_type": "video/mp4", "bitrate": 2176000, "url": "https://v.example/hi.mp4"},
                        ]
                    },
                },
            ],
        }
        out = xpost._normalise_syndication(raw)
        self.assertEqual(
            out["media"],
            {
                "photos": [
                    {"url": "https://pbs.twimg.com/media/p1.jpg"},
                    {"url": "https://pbs.twimg.com/media/p2.jpg"},
                ],
                "videos": [{"url": "https://v.example/hi.mp4"}],
            },
        )
        rendered = xpost.fmt_v1("syndication", out)
        self.assertIn("media[photos]: https://pbs.twimg.com/media/p1.jpg", rendered)
        self.assertIn("media[videos]: https://v.example/hi.mp4", rendered)


class TestArticleFormatting(unittest.TestCase):
    def test_empty_article(self):
        self.assertEqual(xpost._article_text(None), "")
        self.assertEqual(xpost._article_text({}), "")

    def test_rich_article_with_list_entity_map(self):
        article = {
            "title": "Deep Dive",
            "cover_media": {
                "media_info": {"original_img_url": "https://pbs.twimg.com/media/cover.jpg"}
            },
            "media_entities": [
                {
                    "media_id": "9001",
                    "media_info": {"original_img_url": "https://pbs.twimg.com/media/inline1.png"},
                }
            ],
            "content": {
                "blocks": [
                    {"type": "header-one", "text": "Intro"},
                    {"type": "header-two", "text": "Details"},
                    {"type": "header-three", "text": "Sub"},
                    {
                        "type": "unstyled",
                        "text": "🚀 Check docs here",
                        # '🚀' is 2 UTF-16 code units; 'docs' starts at UTF-16 offset 9, len 4
                        "entityRanges": [{"key": 0, "offset": 9, "length": 4}],
                    },
                    {"type": "blockquote", "text": "Quoted line 1\nQuoted line 2"},
                    {"type": "unordered-list-item", "text": "Bullet A"},
                    {"type": "unordered-list-item", "text": "Bullet B"},
                    {"type": "ordered-list-item", "text": "Step one"},
                    {"type": "ordered-list-item", "text": "Step two"},
                    {"type": "code-block", "text": "print('hi')"},
                    {"type": "atomic", "text": " ", "entityRanges": [{"key": 1, "offset": 0, "length": 1}]},
                    {"type": "atomic", "text": " ", "entityRanges": [{"key": 2, "offset": 0, "length": 1}]},
                    {"type": "atomic", "text": " ", "entityRanges": [{"key": 3, "offset": 0, "length": 1}]},
                    {"type": "atomic", "text": " ", "entityRanges": [{"key": 4, "offset": 0, "length": 1}]},
                    {"type": "atomic", "text": " ", "entityRanges": []},
                ],
                "entityMap": [
                    {"key": "0", "value": {"type": "LINK", "data": {"url": "https://example.com"}}},
                    {"key": "1", "value": {"type": "MEDIA", "data": {"caption": "Fig 1", "mediaItems": [{"mediaId": "9001"}]}}},
                    {"key": "2", "value": {"type": "TWEET", "data": {"tweetId": "2007148707180167220"}}},
                    {"key": "3", "value": {"type": "MARKDOWN", "data": {"markdown": "```py\nx = 1\n```"}}},
                    {"key": "4", "value": {"type": "DIVIDER", "data": {}}},
                ],
            },
        }
        rendered = xpost._article_text(article)
        self.assertTrue(rendered.startswith("### Deep Dive\n\n![cover](https://pbs.twimg.com/media/cover.jpg)"))
        self.assertIn("## Intro", rendered)
        self.assertIn("### Details", rendered)
        self.assertIn("#### Sub", rendered)
        self.assertIn("🚀 Check [docs](https://example.com) here", rendered)
        self.assertIn("> Quoted line 1\n> Quoted line 2", rendered)
        self.assertIn("- Bullet A\n- Bullet B", rendered)
        self.assertIn("1. Step one\n2. Step two", rendered)
        self.assertIn("```\nprint('hi')\n```", rendered)
        self.assertIn("![Fig 1](https://pbs.twimg.com/media/inline1.png)", rendered)
        self.assertIn("[Embedded post](https://x.com/i/status/2007148707180167220)", rendered)
        self.assertIn("```py\nx = 1\n```", rendered)
        self.assertTrue(rendered.endswith("\n\n---"))

    def test_dict_entity_map_and_ordered_list_reset(self):
        article = {
            "title": "Lists",
            "content": {
                "blocks": [
                    {"type": "ordered-list-item", "text": "A"},
                    {"type": "ordered-list-item", "text": "B"},
                    {"type": "unstyled", "text": "Break"},
                    {"type": "ordered-list-item", "text": "C"},
                ],
                "entityMap": {},
            },
        }
        body = xpost._article_body(article)
        self.assertEqual(body, "1. A\n2. B\n\nBreak\n\n1. C")


class TestRetryAndErrors(unittest.TestCase):
    def test_retry_on_429_respects_retry_after(self):
        err429 = _make_http_error(429, "Too Many Requests", headers={"Retry-After": "2"})
        with mock.patch("urllib.request.urlopen", side_effect=[err429, _FakeResponse(b'{"ok":true}')]) as m_open, \
             mock.patch("time.sleep") as m_sleep:
            data = xpost.get_json("https://api.fxtwitter.com/2/trends")
        self.assertEqual(data, {"ok": True})
        self.assertEqual(m_open.call_count, 2)
        m_sleep.assert_called_once_with(2.0)

    def test_retry_on_502_exponential_backoff(self):
        errs = [_make_http_error(502, "Bad Gateway"), _make_http_error(502, "Bad Gateway"), _FakeResponse(b"ok")]
        with mock.patch("urllib.request.urlopen", side_effect=errs), \
             mock.patch("time.sleep") as m_sleep:
            data = xpost.get("https://api.fxtwitter.com/test", retries=3)
        self.assertEqual(data, b"ok")
        self.assertEqual([c.args[0] for c in m_sleep.call_args_list], [0.5, 1.0])

    def test_no_retry_on_non_transient_503(self):
        body = json.dumps({"code": 503, "message": "X/Twitter search is unavailable due to current API limitations."}).encode()
        err503 = _make_http_error(503, "Service Unavailable", body=body)
        with mock.patch("urllib.request.urlopen", side_effect=err503) as m_open, \
             mock.patch("time.sleep") as m_sleep:
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                xpost.get("https://api.fxtwitter.com/2/search?q=test", retries=3)
        self.assertEqual(m_open.call_count, 1)
        m_sleep.assert_not_called()
        self.assertIn("unavailable due to current API limitations", xpost._http_error_detail(ctx.exception))

    def test_no_retry_on_404(self):
        err404 = _make_http_error(404, "Not Found")
        with mock.patch("urllib.request.urlopen", side_effect=err404) as m_open, \
             mock.patch("time.sleep") as m_sleep:
            with self.assertRaises(urllib.error.HTTPError):
                xpost.get("https://api.fxtwitter.com/missing", retries=3)
        self.assertEqual(m_open.call_count, 1)
        m_sleep.assert_not_called()

    def test_main_catches_http_error_cleanly(self):
        body = json.dumps({"code": 503, "message": "X/Twitter search is unavailable due to current API limitations."}).encode()
        err503 = _make_http_error(503, "Service Unavailable", body=body)
        with mock.patch("xpost.get_json", side_effect=err503):
            with self.assertRaises(SystemExit) as ctx:
                xpost.main(["search", "openai"])
        self.assertIn("error: HTTP 503: X/Twitter search is unavailable", str(ctx.exception))

    def test_main_catches_missing_batch_file(self):
        with self.assertRaises(SystemExit) as ctx:
            xpost.main(["batch", "nonexistent_file_xyz_123.txt"])
        self.assertTrue(str(ctx.exception).startswith("error: "))


class TestPaginationAndCommands(unittest.TestCase):
    def test_cursor_hint_ignores_end_cursor(self):
        self.assertEqual(xpost._cursor_hint({"cursor": {"bottom": "0|12345"}}), "")
        self.assertEqual(xpost._cursor_hint({"cursor": {"bottom": None}}), "")
        self.assertEqual(
            xpost._cursor_hint({"cursor": {"bottom": "CUR123"}}),
            "(more available: --cursor CUR123)",
        )

    def test_timeline_pages_dedup_and_cursor_param(self):
        pages = [
            {
                "results": [
                    {"id": "1", "text": "p1a", "author": {"screen_name": "u"}},
                    {"id": "2", "text": "p1b", "author": {"screen_name": "u"}},
                ],
                "cursor": {"bottom": "CUR_P2"},
            },
            {
                "results": [
                    {"id": "2", "text": "p1b-dup", "author": {"screen_name": "u"}},
                    {"id": "3", "text": "p2a", "author": {"screen_name": "u"}},
                ],
                "cursor": {"bottom": "CUR_P3"},
            },
        ]
        seen_urls = []

        def fake_get_json(url):
            seen_urls.append(url)
            return pages[len(seen_urls) - 1]

        buf = io.StringIO()
        with mock.patch("xpost.get_json", side_effect=fake_get_json), contextlib.redirect_stdout(buf):
            xpost.main(["timeline", "@OpenAI", "--count", "2", "--pages", "2"])

        out = buf.getvalue()
        self.assertEqual(len(seen_urls), 2)
        self.assertNotIn("cursor=", seen_urls[0])
        self.assertIn("cursor=CUR_P2", seen_urls[1])
        self.assertIn("@OpenAI: 3 posts", out)
        self.assertIn("(more available: --cursor CUR_P3)", out)

    def test_pagination_stops_cleanly_on_page2_404(self):
        calls = []

        def fake_get_json(url):
            calls.append(url)
            if len(calls) == 1:
                return {
                    "results": [{"id": "10", "text": "only one", "author": {"screen_name": "u"}}],
                    "cursor": {"bottom": "CUR_END"},
                }
            raise _make_http_error(404, "Not Found")

        buf = io.StringIO()
        with mock.patch("xpost.get_json", side_effect=fake_get_json), contextlib.redirect_stdout(buf):
            xpost.main(["timeline", "u", "--pages", "3"])

        self.assertEqual(len(calls), 2)
        self.assertIn("@u: 1 posts", buf.getvalue())
        self.assertNotIn("--cursor", buf.getvalue())

    def test_replies_cursor_and_null_root_safe(self):
        resp = {
            "status": None,
            "thread": [],
            "replies": [{"id": "99", "text": "nice", "author": {"screen_name": "r1"}}],
            "cursor": {"bottom": "NEXT_R"},
        }
        seen = []

        def fake_get_json(url):
            seen.append(url)
            return resp

        buf = io.StringIO()
        with mock.patch("xpost.get_json", side_effect=fake_get_json), contextlib.redirect_stdout(buf):
            xpost.main(["replies", "2104912748794589515", "--cursor", "START_R"])

        self.assertIn("cursor=START_R", seen[0])
        self.assertIn("--- replies (1) ---", buf.getvalue())
        self.assertIn("(more available: --cursor NEXT_R)", buf.getvalue())

    def test_replies_multipage_prints_root_once_and_accumulates(self):
        pages = [
            {
                "status": {"id": "1", "text": "root", "author": {"screen_name": "op"}},
                "thread": [{"id": "2", "text": "t1", "author": {"screen_name": "op"}}],
                "replies": [
                    {"id": "10", "text": "r1", "author": {"screen_name": "a"}},
                    {"id": "11", "text": "r2", "author": {"screen_name": "b"}},
                ],
                "cursor": {"bottom": "R_P2"},
            },
            {
                "status": {"id": "1", "text": "root", "author": {"screen_name": "op"}},
                "thread": [{"id": "2", "text": "t1", "author": {"screen_name": "op"}}],
                "replies": [
                    {"id": "11", "text": "r2-dup", "author": {"screen_name": "b"}},
                    {"id": "12", "text": "r3", "author": {"screen_name": "c"}},
                ],
                "cursor": {"bottom": "R_P3"},
            },
        ]
        seen = []

        def fake_get_json(url):
            seen.append(url)
            return pages[len(seen) - 1]

        buf = io.StringIO()
        with mock.patch("xpost.get_json", side_effect=fake_get_json), contextlib.redirect_stdout(buf):
            xpost.main(["replies", "2104912748794589515", "--count", "2", "--pages", "2"])

        out = buf.getvalue()
        self.assertEqual(len(seen), 2)
        self.assertIn("cursor=R_P2", seen[1])
        self.assertEqual(out.count("### ROOT POST:"), 1)
        self.assertIn("--- replies (3) ---", out)
        self.assertIn("r3", out)
        self.assertIn("(more available: --cursor R_P3)", out)

    def test_search_users_accepts_cursor_and_pages(self):
        resp = {
            "results": [{"user": {"id": "u1", "screen_name": "openai", "name": "OpenAI", "followers": 100}}],
            "cursor": {"bottom": "0|end"},
        }
        seen = []

        def fake_get_json(url):
            seen.append(url)
            return resp

        buf = io.StringIO()
        with mock.patch("xpost.get_json", side_effect=fake_get_json), contextlib.redirect_stdout(buf):
            xpost.main(["search-users", "OpenAI", "--cursor", "C1", "--pages", "2"])

        self.assertEqual(len(seen), 1)  # stopped early because cursor starts with "0|"
        self.assertIn("cursor=C1", seen[0])
        self.assertIn("@openai", buf.getvalue())
        self.assertNotIn("--cursor", buf.getvalue())

    def test_invalid_pages_rejected(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                xpost.main(["timeline", "OpenAI", "--pages", "0"])
        self.assertEqual(ctx.exception.code, 2)

    def test_batch_dedup_and_comments(self):
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as tf:
            tf.write("# comment line\n\nhttps://x.com/a/status/1234567890123456789\n1234567890123456789\n")
            path = tf.name
        try:
            tweet = {"id": "1234567890123456789", "url": "https://x.com/a/status/1234567890123456789", "text": "hi", "author": {"name": "A", "screen_name": "a"}}
            with mock.patch("xpost.v1_tweet", return_value=("fxtwitter", tweet)) as m_v1, \
                 contextlib.redirect_stdout(io.StringIO()):
                xpost.main(["batch", path])
            self.assertEqual(m_v1.call_count, 1)
        finally:
            os.unlink(path)


class TestMcpServerCompatibility(unittest.TestCase):
    def _load_mcp_server(self):
        fake_mcp = types.ModuleType("mcp")
        fake_server_pkg = types.ModuleType("mcp.server")
        fake_fastmcp_mod = types.ModuleType("mcp.server.fastmcp")

        class _StubFastMCP:
            def __init__(self, name):
                self.name = name

            def tool(self):
                return lambda fn: fn

        fake_fastmcp_mod.FastMCP = _StubFastMCP
        with mock.patch.dict(
            sys.modules,
            {
                "mcp": fake_mcp,
                "mcp.server": fake_server_pkg,
                "mcp.server.fastmcp": fake_fastmcp_mod,
            },
        ):
            spec = importlib.util.spec_from_file_location(
                "xpost_mcp_server_test", os.path.join(ROOT, "mcp", "server.py")
            )
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod

    def test_compact_and_cursor_passthrough(self):
        srv = self._load_mcp_server()
        self.assertIsNone(srv._compact(None))
        compacted = srv._compact(
            {
                "id": "1",
                "text": "t",
                "author": {"name": "A", "screen_name": "a"},
                "article": {
                    "title": "Title",
                    "content": {"blocks": [{"type": "header-two", "text": "Sec"}]},
                },
            }
        )
        self.assertEqual(compacted["article"], {"title": "Title", "text": "### Sec"})

        seen = []

        def fake_get_json(url):
            seen.append(url)
            return {"results": [], "cursor": {"bottom": None}}

        with mock.patch.object(srv.xpost, "get_json", side_effect=fake_get_json):
            srv.get_timeline("OpenAI", count=5, cursor="CUR_MCP")
            srv.get_replies("2104912748794589515", count=5, cursor="CUR_REP")
            srv.search_users("OpenAI", count=5, cursor="CUR_SU")

        self.assertIn("cursor=CUR_MCP", seen[0])
        self.assertIn("cursor=CUR_REP", seen[1])
        self.assertIn("cursor=CUR_SU", seen[2])


if __name__ == "__main__":
    unittest.main()
