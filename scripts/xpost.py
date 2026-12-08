#!/usr/bin/env python3
"""xpost — read and browse X/Twitter without login or an API key.

Powered by the free public mirror API (FxEmbed / fxtwitter) and Twitter's
official syndication endpoint. Standard library only — no pip install.

Usage:
  xpost.py tweet <url-or-id>                 one post, full detail (incl. X Article)
  xpost.py thread <url-or-id>                unroll a thread
  xpost.py replies <url-or-id> [--count N] [--cursor C] [--pages N]
  xpost.py timeline <handle> [--count N] [--replies] [--cursor C] [--pages N]
  xpost.py media <handle> [--count N] [--cursor C] [--pages N]
  xpost.py followers <handle> [--count N] [--cursor C] [--pages N]
  xpost.py following <handle> [--count N] [--cursor C] [--pages N]
  xpost.py user <handle>                     profile
  xpost.py trending [--count N]              trending topics
  xpost.py search <query> [--count N] [--cursor C] [--pages N]
  xpost.py search-users <query> [--count N] [--cursor C] [--pages N]
  xpost.py batch <file>                      read many posts (one URL/id per line)

Environment:
  HTTP_PROXY / HTTPS_PROXY   honoured automatically (also Windows system proxy).
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

UA = "curl/8.0"
V1 = "https://api.fxtwitter.com"
V2 = "https://api.fxtwitter.com/2"
SYND = "https://cdn.syndication.twimg.com/tweet-result"

RETRYABLE_HTTP_CODES = frozenset({429, 500, 502, 503, 504})
NON_TRANSIENT_503_HINTS = (
    "unavailable due to current api limitations",
    "not implemented",
)

TWEET_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.|mobile\.)?(?:x|twitter)\.com/"
    r"([A-Za-z0-9_]{1,20})/status/(\d{10,25})", re.I)
BARE_ID_RE = re.compile(r"^\d{10,25}$")


def _read_http_error_body(err):
    body = getattr(err, "_xpost_body", None)
    if body is None:
        try:
            body = err.read() or b""
        except Exception:
            body = b""
        err._xpost_body = body
    return body


def _http_error_message(err):
    body = _read_http_error_body(err)
    if body:
        try:
            data = json.loads(body.decode("utf-8", errors="replace"))
            if isinstance(data, dict):
                msg = data.get("message") or data.get("error")
                if msg:
                    return str(msg)
        except ValueError:
            pass
    return ""


def _http_error_detail(err):
    msg = _http_error_message(err)
    if msg:
        return f"HTTP {err.code}: {msg}"
    return f"HTTP {err.code}: {err.reason}"


def _is_non_transient_503(err):
    if err.code != 503:
        return False
    msg = _http_error_message(err).lower()
    return any(h in msg for h in NON_TRANSIENT_503_HINTS)


def _retry_delay(attempt, err=None):
    if isinstance(err, urllib.error.HTTPError) and err.code == 429 and err.headers:
        ra = err.headers.get("Retry-After")
        if ra:
            try:
                return min(max(float(ra.strip()), 0.1), 10.0)
            except ValueError:
                pass
    return 0.5 * (2 ** attempt)


def get(url, timeout=30, retries=3):
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if (
                attempt < retries
                and e.code in RETRYABLE_HTTP_CODES
                and not _is_non_transient_503(e)
            ):
                time.sleep(_retry_delay(attempt, e))
                continue
            raise
        except urllib.error.URLError as e:
            if attempt < retries and isinstance(e.reason, (TimeoutError, ConnectionError)):
                time.sleep(_retry_delay(attempt))
                continue
            raise
        except TimeoutError:
            if attempt < retries:
                time.sleep(_retry_delay(attempt))
                continue
            raise


def get_json(url, timeout=30, retries=3):
    return json.loads(get(url, timeout=timeout, retries=retries).decode("utf-8"))


def parse_ref(value):
    m = TWEET_URL_RE.search(value.strip())
    if m:
        return m.group(1), m.group(2)
    if BARE_ID_RE.match(value.strip()):
        return None, value.strip()
    return None, None


def _quote_handle(handle):
    return urllib.parse.quote(handle.lstrip("@"), safe=":")


def _positive_int(value):
    try:
        n = int(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError(f"invalid integer value: {value!r}") from e
    if n < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return n


# ---------------- v1: single post with full detail --------------------------

def v1_tweet(ref):
    handle, tid = parse_ref(ref)
    if not tid:
        raise SystemExit(f"error: could not parse a tweet id from: {ref!r}")
    errors = []
    for name, url in (
        ("fxtwitter", f"{V1}/i/status/{tid}" if not handle else f"{V1}/{handle}/status/{tid}"),
        ("vxtwitter", f"https://api.vxtwitter.com/{handle}/status/{tid}" if handle else f"https://api.vxtwitter.com/i/status/{tid}"),
        ("syndication", f"{SYND}?id={tid}&lang=en&token=a"),
    ):
        try:
            d = get_json(url)
            if name == "syndication":
                if d.get("__typename") == "Tweet":
                    return name, _normalise_syndication(d)
            else:
                if d.get("tweet"):
                    return name, d["tweet"]
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ValueError) as e:
            detail = _http_error_detail(e) if isinstance(e, urllib.error.HTTPError) else str(e)
            errors.append(f"{name}: {detail}")
    raise SystemExit("error: all tweet sources failed.\n  " + "\n  ".join(errors))


def _normalise_syndication_media(d):
    raw_media = d.get("media")
    if isinstance(raw_media, dict):
        return raw_media
    photos = []
    videos = []
    seen_urls = set()

    for p in (d.get("photos") or []):
        if isinstance(p, dict) and p.get("url") and p["url"] not in seen_urls:
            seen_urls.add(p["url"])
            photos.append({"url": p["url"]})

    for m in (d.get("mediaDetails") or []):
        if not isinstance(m, dict):
            continue
        mtype = m.get("type")
        if mtype == "photo":
            url = m.get("media_url_https") or m.get("url")
            if url and url not in seen_urls:
                seen_urls.add(url)
                photos.append({"url": url})
        elif mtype in ("video", "animated_gif"):
            variants = ((m.get("video_info") or {}).get("variants") or [])
            mp4s = [v for v in variants if isinstance(v, dict) and v.get("url") and "mp4" in (v.get("content_type") or "")]
            best = max(mp4s, key=lambda v: v.get("bitrate") or 0, default=None)
            url = (best or {}).get("url") or m.get("media_url_https")
            if url and url not in seen_urls:
                seen_urls.add(url)
                videos.append({"url": url})

    if photos or videos:
        out = {}
        if photos:
            out["photos"] = photos
        if videos:
            out["videos"] = videos
        return out
    return None


def _normalise_syndication(d):
    u = d.get("user") or {}
    return {
        "url": f"https://x.com/{u.get('screen_name')}/status/{d.get('id_str')}",
        "id": d.get("id_str"),
        "text": d.get("full_text") or d.get("text") or "",
        "created_at": d.get("created_at"),
        "likes": d.get("favorite_count"),
        "retweets": d.get("retweet_count"),
        "replies": d.get("conversation_count"),
        "author": {"name": u.get("name"), "screen_name": u.get("screen_name"),
                   "followers": u.get("followers_count")},
        "media": _normalise_syndication_media(d),
    }


def _normalize_entity_map(raw):
    if not raw:
        return {}
    if isinstance(raw, dict):
        return {str(k): v for k, v in raw.items()}
    if isinstance(raw, list):
        out = {}
        for item in raw:
            if isinstance(item, dict) and "key" in item:
                out[str(item["key"])] = item.get("value")
        return out
    return {}


def _build_article_media_map(media_entities):
    lookup = {}
    for me in (media_entities or []):
        if not isinstance(me, dict):
            continue
        mid = me.get("media_id")
        if mid is None:
            continue
        info = me.get("media_info") or {}
        url = info.get("original_img_url")
        if not url:
            variants = info.get("variants") or []
            mp4s = [v for v in variants if isinstance(v, dict) and v.get("url") and "mp4" in (v.get("content_type") or "")]
            best = max(mp4s, key=lambda v: v.get("bitrate") or 0, default=None)
            url = (best or {}).get("url") or me.get("url")
        if url:
            lookup[str(mid)] = url
    return lookup


def _utf16_offset_to_py(text, utf16_pos):
    """Convert a UTF-16 code-unit offset (Draft.js) to a Python str index."""
    if utf16_pos <= 0:
        return 0
    units = 0
    for idx, ch in enumerate(text):
        if units >= utf16_pos:
            return idx
        units += 2 if ord(ch) > 0xFFFF else 1
    return len(text)


def _apply_inline_links(text, entity_ranges, entity_map):
    if not text or not entity_ranges or not entity_map:
        return text
    spans = []
    for rng in entity_ranges:
        if not isinstance(rng, dict):
            continue
        ent = entity_map.get(str(rng.get("key")))
        if not isinstance(ent, dict) or ent.get("type") != "LINK":
            continue
        url = (ent.get("data") or {}).get("url")
        if not url:
            continue
        off = rng.get("offset")
        length = rng.get("length")
        if not isinstance(off, int) or not isinstance(length, int) or length <= 0:
            continue
        start = _utf16_offset_to_py(text, off)
        end = _utf16_offset_to_py(text, off + length)
        if 0 <= start < end <= len(text):
            spans.append((start, end, url))
    if not spans:
        return text
    spans.sort(key=lambda s: s[0], reverse=True)
    last_start = len(text) + 1
    for start, end, url in spans:
        if end > last_start:
            continue
        label = text[start:end]
        if label.strip() and label.strip() != url:
            text = text[:start] + f"[{label}]({url})" + text[end:]
            last_start = start
    return text


def _render_atomic_block(block, entity_map, media_map):
    out = []
    for rng in (block.get("entityRanges") or []):
        if not isinstance(rng, dict):
            continue
        ent = entity_map.get(str(rng.get("key")))
        if not isinstance(ent, dict):
            continue
        etype = (ent.get("type") or "").upper()
        data = ent.get("data") or {}
        if etype == "MEDIA":
            caption = (data.get("caption") or "").strip()
            for item in (data.get("mediaItems") or []):
                if not isinstance(item, dict):
                    continue
                mid = item.get("mediaId") or item.get("media_id")
                url = media_map.get(str(mid)) if mid is not None else None
                url = url or item.get("url")
                if url:
                    out.append(f"![{caption}]({url})")
        elif etype == "IMAGE":
            url = data.get("src") or data.get("url")
            if url:
                caption = (data.get("caption") or data.get("alt") or "").strip()
                out.append(f"![{caption}]({url})")
        elif etype == "TWEET":
            tid = data.get("tweetId") or data.get("id")
            if tid:
                out.append(f"[Embedded post](https://x.com/i/status/{tid})")
        elif etype == "MARKDOWN":
            md = (data.get("markdown") or "").strip()
            if md:
                out.append(md)
        elif etype == "DIVIDER":
            out.append("---")
        elif etype == "LINK":
            url = data.get("url")
            if url:
                out.append(url)
    return out


def _article_body(article):
    if not article:
        return ""
    content = article.get("content") or {}
    blocks = content.get("blocks") or []
    entity_map = _normalize_entity_map(content.get("entityMap"))
    media_map = _build_article_media_map(article.get("media_entities"))

    sections = []
    cover_info = (article.get("cover_media") or {}).get("media_info") or {}
    cover_url = cover_info.get("original_img_url")
    if cover_url:
        sections.append(("media", f"![cover]({cover_url})"))

    ol_counter = 0
    for b in blocks:
        if not isinstance(b, dict):
            continue
        btype = b.get("type") or "unstyled"
        raw_text = b.get("text") or ""

        if btype != "ordered-list-item":
            ol_counter = 0

        if btype == "atomic":
            rendered = _render_atomic_block(b, entity_map, media_map)
            for item in rendered:
                sections.append(("block", item))
            continue

        if btype == "code-block":
            if raw_text.strip():
                sections.append(("block", f"```\n{raw_text}\n```"))
            continue

        text = _apply_inline_links(raw_text, b.get("entityRanges"), entity_map)
        stripped = text.strip()
        if not stripped:
            continue

        if btype == "header-one":
            sections.append(("block", f"## {stripped}"))
        elif btype == "header-two":
            sections.append(("block", f"### {stripped}"))
        elif btype == "header-three":
            sections.append(("block", f"#### {stripped}"))
        elif btype == "blockquote":
            quoted = "\n".join(f"> {ln}" for ln in stripped.splitlines())
            sections.append(("block", quoted))
        elif btype == "unordered-list-item":
            sections.append(("ul", f"- {stripped}"))
        elif btype == "ordered-list-item":
            ol_counter += 1
            sections.append(("ol", f"{ol_counter}. {stripped}"))
        else:
            sections.append(("block", stripped))

    if not sections:
        return ""

    out = []
    prev_kind = None
    for kind, text in sections:
        if out:
            sep = "\n" if (kind in ("ul", "ol") and prev_kind == kind) else "\n\n"
            out.append(sep)
        out.append(text)
        prev_kind = kind
    return "".join(out)


def _article_text(article):
    if not article:
        return ""
    title = (article.get("title") or "").strip()
    body = _article_body(article)
    header = f"### {title}" if title else "###"
    return f"{header}\n\n{body}" if body else header


def fmt_v1(source, t):
    a = t.get("author") or {}
    lines = [
        f"### {a.get('name')} (@{a.get('screen_name')})",
        f"URL: {t.get('url')}  (source: {source})",
    ]
    if t.get("created_at"):
        lines.append(f"created: {t.get('created_at')}")
    lines.append(
        f"likes={t.get('likes')} reposts={t.get('retweets')} replies={t.get('replies')} "
        f"quotes={t.get('quotes')} bookmarks={t.get('bookmarks')} views={t.get('views')}")
    lines += ["", (t.get('text') or '').strip()]
    art = _article_text(t.get("article"))
    if art:
        lines += ["", "--- long-form post (X Article) ---", art]
    if t.get("quote"):
        q = t["quote"]
        qa = q.get("author") or {}
        lines += ["", f"> quoted @{qa.get('screen_name')}: {q.get('text')}"]
    media = t.get("media")
    if isinstance(media, dict):
        for key in ("videos", "photos"):
            for item in (media.get(key) or []):
                if isinstance(item, dict) and item.get("url"):
                    lines.append(f"media[{key}]: {item.get('url')}")
    return "\n".join(lines)


# ---------------- v2: browse endpoints --------------------------------------

def _status_line(s, full=False):
    if not isinstance(s, dict):
        return ""
    a = s.get("author") or {}
    txt = (s.get("text") or "").strip().replace("\n", " ")
    head = f"@{a.get('screen_name', '?')}"
    meta = []
    for k in ("likes", "reposts", "replies", "bookmarks"):
        if s.get(k) is not None:
            meta.append(f"{k}={s[k]}")
    if s.get("created_at"):
        meta.append(str(s["created_at"])[:16])
    line = f"{head} ({s.get('id')})"
    if meta:
        line += "  [" + ", ".join(meta) + "]"
    line += f"\n    {txt if full else txt[:200]}"
    return line


def _is_end_cursor(value):
    if not value:
        return True
    return str(value).startswith("0|")


def _cursor_hint(d):
    c = (d or {}).get("cursor") or {}
    bottom = c.get("bottom")
    if not _is_end_cursor(bottom):
        return f"(more available: --cursor {bottom})"
    return ""


def _print_cursor_hint(d):
    hint = _cursor_hint(d)
    if hint:
        print(hint)


def _paginate(fetch_page, extract_items, item_key, start_cursor=None, pages=1):
    """Fetch up to `pages` pages using cursor.bottom, deduplicating across pages."""
    cursor = start_cursor
    seen_ids = set()
    seen_cursors = set()
    items = []
    first_data = {}
    last_data = {}

    for page_idx in range(pages):
        try:
            d = fetch_page(cursor)
        except urllib.error.HTTPError as e:
            if page_idx > 0 and e.code == 404:
                last_data = {}
                break
            raise
        if page_idx == 0:
            first_data = d
        last_data = d
        page_items = extract_items(d) or []
        for it in page_items:
            k = item_key(it)
            if k is not None:
                if k in seen_ids:
                    continue
                seen_ids.add(k)
            items.append(it)

        next_cursor = ((d or {}).get("cursor") or {}).get("bottom")
        if (
            not page_items
            or _is_end_cursor(next_cursor)
            or next_cursor == cursor
            or next_cursor in seen_cursors
        ):
            break
        if cursor:
            seen_cursors.add(cursor)
        cursor = next_cursor

    return items, first_data, last_data


def _build_query(params, cursor=None):
    q = dict(params)
    if cursor:
        q["cursor"] = cursor
    return urllib.parse.urlencode(q)


def cmd_tweet(args):
    source, t = v1_tweet(args.ref)
    if args.json:
        print(json.dumps(t, ensure_ascii=False, indent=2))
    else:
        print(fmt_v1(source, t))


def cmd_thread(args):
    handle, tid = parse_ref(args.ref)
    if not tid:
        raise SystemExit(f"error: bad ref {args.ref!r}")
    d = get_json(f"{V2}/thread/{tid}")
    thread = d.get("thread") or []
    print(f"thread: {len(thread)} posts")
    for s in thread:
        print(_status_line(s, full=True))
        print()


def cmd_replies(args):
    handle, tid = parse_ref(args.ref)
    if not tid:
        raise SystemExit(f"error: bad ref {args.ref!r}")

    def fetch(cur):
        url = f"{V2}/conversation/{tid}"
        if cur:
            url += "?" + urllib.parse.urlencode({"cursor": cur})
        return get_json(url)

    replies, first_d, last_d = _paginate(
        fetch,
        lambda d: d.get("replies") or [],
        lambda s: s.get("id") if isinstance(s, dict) else None,
        start_cursor=args.cursor,
        pages=args.pages,
    )
    root = first_d.get("status")
    thread = first_d.get("thread") or []
    if root:
        print(f"### ROOT POST: {_status_line(root, full=True)}\n")
    if thread:
        print(f"--- thread ({len(thread)}) ---")
        for s in thread:
            print(_status_line(s, full=True))
        print()
    limit = args.count * args.pages
    print(f"--- replies ({len(replies)}) ---")
    for s in replies[:limit]:
        print(_status_line(s, full=True))
        print()
    _print_cursor_hint(last_d)


def cmd_timeline(args):
    h = args.handle.lstrip("@")
    hq = _quote_handle(h)
    base_params = {
        "count": args.count,
        "with_replies": "1" if args.replies else "0",
    }
    res, _first, last_d = _paginate(
        lambda cur: get_json(f"{V2}/profile/{hq}/statuses?{_build_query(base_params, cur)}"),
        lambda d: d.get("results") or [],
        lambda s: s.get("id") if isinstance(s, dict) else None,
        start_cursor=args.cursor,
        pages=args.pages,
    )
    print(f"@{h}: {len(res)} posts")
    for s in res:
        print(_status_line(s))
    _print_cursor_hint(last_d)


def cmd_media(args):
    h = args.handle.lstrip("@")
    hq = _quote_handle(h)
    base_params = {"count": args.count}
    res, _first, last_d = _paginate(
        lambda cur: get_json(f"{V2}/profile/{hq}/media?{_build_query(base_params, cur)}"),
        lambda d: d.get("results") or [],
        lambda s: s.get("id") if isinstance(s, dict) else None,
        start_cursor=args.cursor,
        pages=args.pages,
    )
    for s in res:
        print(_status_line(s))
    _print_cursor_hint(last_d)


def _user_item_key(it):
    if not isinstance(it, dict):
        return None
    u = it.get("user") or it
    if not isinstance(u, dict):
        return None
    return u.get("id") or u.get("screen_name")


def _people_list(args, which):
    h = args.handle.lstrip("@")
    hq = _quote_handle(h)
    base_params = {"count": args.count}
    res, _first, last_d = _paginate(
        lambda cur: get_json(f"{V2}/profile/{hq}/{which}?{_build_query(base_params, cur)}"),
        lambda d: d.get("results") or [],
        _user_item_key,
        start_cursor=args.cursor,
        pages=args.pages,
    )
    print(f"@{h} {which}: {len(res)}")
    for it in res:
        u = it.get("user") or it
        print(f"  @{u.get('screen_name')}  {u.get('name')}  followers={u.get('followers')} following={u.get('following')}")
    _print_cursor_hint(last_d)


def cmd_followers(args):
    _people_list(args, "followers")


def cmd_following(args):
    _people_list(args, "following")


def cmd_user(args):
    hq = _quote_handle(args.handle)
    d = get_json(f"{V2}/profile/{hq}")
    print(json.dumps(d.get("user") or d, ensure_ascii=False, indent=2))


def cmd_trending(args):
    d = get_json(f"{V2}/trends?count={args.count}")
    for t in (d.get("trends") or []):
        print(f"- {t.get('name')}  ({t.get('context', '')})")


def cmd_search(args):
    base_params = {"q": args.query, "count": args.count, "feed": args.feed}
    try:
        res, _first, last_d = _paginate(
            lambda cur: get_json(f"{V2}/search?{_build_query(base_params, cur)}"),
            lambda d: d.get("results") or [],
            lambda it: (it.get("status") or it).get("id") if isinstance(it, dict) else None,
            start_cursor=args.cursor,
            pages=args.pages,
        )
    except urllib.error.HTTPError as e:
        if e.code == 404:
            print("no results (free search may not index this query)")
            return
        raise
    print(f"search '{args.query}': {len(res)} results")
    for it in res:
        s = it.get("status") or it
        print(_status_line(s))
    _print_cursor_hint(last_d)


def cmd_search_users(args):
    base_params = {"q": args.query, "count": args.count}
    try:
        res, _first, last_d = _paginate(
            lambda cur: get_json(f"{V2}/search/users?{_build_query(base_params, cur)}"),
            lambda d: d.get("results") or [],
            _user_item_key,
            start_cursor=args.cursor,
            pages=args.pages,
        )
    except urllib.error.HTTPError as e:
        if e.code == 404:
            print("no results (free search may not index this query)")
            return
        raise
    for it in res:
        u = it.get("user") or it
        print(f"  @{u.get('screen_name')}  {u.get('name')}  followers={u.get('followers')}")
    _print_cursor_hint(last_d)


def cmd_batch(args):
    with open(args.file, encoding="utf-8") as fh:
        refs = [
            ln.strip() for ln in fh
            if ln.strip() and not ln.lstrip().startswith("#")
        ]
    cache = {}
    for ref in refs:
        try:
            _h, tid = parse_ref(ref)
            if tid and tid in cache:
                source, t = cache[tid]
            else:
                source, t = v1_tweet(ref)
                if tid:
                    cache[tid] = (source, t)
            print(fmt_v1(source, t))
        except SystemExit as e:
            print(f"[{ref}] -> {e}")
        print("\n" + "-" * 72 + "\n")


def _add_pagination_args(parser):
    parser.add_argument("--cursor", default=None, help="pagination cursor from previous response")
    parser.add_argument("--pages", type=_positive_int, default=1, help="max pages to fetch (default 1)")


def main(argv=None):
    p = argparse.ArgumentParser(prog="xpost", description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    t = sub.add_parser("tweet", help="one post, full detail")
    t.add_argument("ref")
    t.add_argument("--json", action="store_true")
    t.set_defaults(fn=cmd_tweet)

    th = sub.add_parser("thread", help="unroll a thread")
    th.add_argument("ref")
    th.set_defaults(fn=cmd_thread)

    r = sub.add_parser("replies", help="thread + comments")
    r.add_argument("ref")
    r.add_argument("--count", type=_positive_int, default=20)
    _add_pagination_args(r)
    r.set_defaults(fn=cmd_replies)

    tl = sub.add_parser("timeline", help="a user's recent posts")
    tl.add_argument("handle")
    tl.add_argument("--count", type=_positive_int, default=20)
    tl.add_argument("--replies", action="store_true")
    _add_pagination_args(tl)
    tl.set_defaults(fn=cmd_timeline)

    m = sub.add_parser("media", help="a user's posts with media")
    m.add_argument("handle")
    m.add_argument("--count", type=_positive_int, default=20)
    _add_pagination_args(m)
    m.set_defaults(fn=cmd_media)

    f = sub.add_parser("followers", help="list followers")
    f.add_argument("handle")
    f.add_argument("--count", type=_positive_int, default=50)
    _add_pagination_args(f)
    f.set_defaults(fn=cmd_followers)

    fg = sub.add_parser("following", help="list accounts they follow")
    fg.add_argument("handle")
    fg.add_argument("--count", type=_positive_int, default=50)
    _add_pagination_args(fg)
    fg.set_defaults(fn=cmd_following)

    u = sub.add_parser("user", help="profile")
    u.add_argument("handle")
    u.set_defaults(fn=cmd_user)

    tr = sub.add_parser("trending", help="trending topics")
    tr.add_argument("--count", type=_positive_int, default=20)
    tr.set_defaults(fn=cmd_trending)

    s = sub.add_parser("search", help="search posts (may be empty)")
    s.add_argument("query")
    s.add_argument("--count", type=_positive_int, default=20)
    s.add_argument("--feed", default="latest", choices=["latest", "top"])
    _add_pagination_args(s)
    s.set_defaults(fn=cmd_search)

    su = sub.add_parser("search-users", help="search people")
    su.add_argument("query")
    su.add_argument("--count", type=_positive_int, default=20)
    _add_pagination_args(su)
    su.set_defaults(fn=cmd_search_users)

    b = sub.add_parser("batch", help="read many posts")
    b.add_argument("file")
    b.set_defaults(fn=cmd_batch)

    args = p.parse_args(argv)
    try:
        args.fn(args)
    except BrokenPipeError:
        try:
            sys.stdout.close()
        except OSError:
            pass
        raise SystemExit(0)
    except KeyboardInterrupt:
        raise SystemExit(130)
    except urllib.error.HTTPError as e:
        raise SystemExit(f"error: {_http_error_detail(e)}")
    except urllib.error.URLError as e:
        raise SystemExit(f"error: network failure: {e.reason}")
    except (OSError, ValueError) as e:
        raise SystemExit(f"error: {e}")


if __name__ == "__main__":
    main()
