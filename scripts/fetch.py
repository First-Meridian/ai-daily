#!/usr/bin/env python3
"""
AI Daily 零依赖信息抓取与去重脚本（纯 Python 3 标准库）。

功能：
  1. 并发抓取 config/sources.json 中启用的信源：
     - rss / Atom（官博、爆料站、媒体、GitHub Releases）
     - reddit（优先 .json 拿点赞与评论数，失败自动降级 .rss）
     - hackernews（Algolia 公开 API + AI 关键词词边界过滤）
     - hf_papers（Hugging Face Daily Papers 公开 API）
  2. 同日跨源去重聚合（同一新闻同时出现在官博/Reddit/HN 时自动合并并附讨论链接）。
  3. SQLite 跨天去重（data/seen.db）：按 first_seen_date 过滤“前几天已看过”的旧闻，
     同一天重复运行保持幂等，不会吞掉当天刚抓的内容。
  4. 自动合并 inbox/YYYY-MM-DD*.md（你的手动线索 + 浏览器读取 X List 的汇总）。
  5. 输出 output/YYYY-MM-DD/raw.json 与 output/YYYY-MM-DD/digest.md。

常用命令：
  python scripts/fetch.py --check
  python scripts/fetch.py --init-inbox
  python scripts/fetch.py --proxy http://127.0.0.1:7890
  python scripts/fetch.py --only-inbox
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import email.utils
import gzip
import hashlib
import html
import http.client
import json
import os
import re
import sqlite3
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

# Windows 终端（常见 cp936/GBK）输出 emoji 安全处理
for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = ROOT_DIR / "config" / "sources.json"
DEFAULT_WATCHLIST = ROOT_DIR / "config" / "x_watchlist.json"
DEFAULT_DB = ROOT_DIR / "data" / "seen.db"
DEFAULT_TIMING_LOG = ROOT_DIR / "data" / "fetch_timings.jsonl"
INBOX_DIR = ROOT_DIR / "inbox"
OUTPUT_DIR = ROOT_DIR / "output"

DONE_OPT_STATUSES = {"done", "ignored", "skipped", "completed"}
ACTION_LABELS = {
    "fix_handle": "修正账号",
    "check_active": "核查活跃/更名",
    "move_or_remove": "移出/降噪",
    "add": "新增账号",
}

TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "utm_id", "utm_reader", "ref", "ref_src", "ref_url", "fbclid", "gclid",
    "si", "feature", "s", "t", "share_id",
}

CREDIBILITY_BADGE = {
    "official": "🟢 已官宣",
    "clue": "🟡 强线索",
    "rumor": "🟠 业内传闻",
    "community": "💬 社区反馈",
}

CATEGORY_TITLES = {
    "inbox": "一、X List 与手动线索（高优先级）",
    "official": "二、官方发布与博客",
    "leak_preview": "三、前瞻线索与灰度爆料站",
    "sdk_clue": "四、开源仓库与 SDK 更新线索",
    "curator": "五、一线博主实测与点评",
    "media": "六、科技/AI 媒体快讯",
    "community": "七、社区热议与真实反馈（Reddit / HN）",
    "research": "八、前沿高赞论文（Hugging Face）",
}

CATEGORY_ORDER = [
    "inbox",
    "official",
    "leak_preview",
    "sdk_clue",
    "curator",
    "media",
    "community",
    "research",
]


def local_today_str() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d")


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def clean_html(text: str, max_len: int = 380) -> str:
    if not text:
        return ""
    text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text


SKIP_IMAGE_RE = re.compile(
    r"(?:^data:|favicon|1x1|spacer|blank\.gif|pixel\.(?:gif|png|jpg)|gravatar\.com|"
    r"doubleclick\.net|feedburner\.com|stats\.wp\.com|/emoji/|twemoji|"
    r"abs\.twimg\.com|profile_images|profile_banners|img\.shields\.io|"
    r"\.(?:svg|ico|mp4|webm|mov|m3u8)(?:\?|$))",
    re.IGNORECASE,
)
IMAGE_EXT_RE = re.compile(r"\.(?:png|jpe?g|webp|gif|avif)(?:\?|$)", re.IGNORECASE)
IMAGE_FORMAT_QS_RE = re.compile(r"[?&]format=(?:png|jpe?g|webp|gif)(?:&|$)", re.IGNORECASE)


def normalize_image_url(raw_url: str, base_url: str = "") -> str:
    u = html.unescape((raw_url or "").strip()).rstrip(".,;:")
    if not u:
        return ""
    if u.startswith("//"):
        u = "https:" + u
    elif base_url and not re.match(r"^https?://", u, re.IGNORECASE):
        u = urllib.parse.urljoin(base_url, u)
    if not re.match(r"^https?://", u, re.IGNORECASE):
        return ""
    if SKIP_IMAGE_RE.search(u):
        return ""
    try:
        parsed = urllib.parse.urlsplit(u)
        if parsed.netloc.lower() == "pbs.twimg.com" and parsed.path.startswith("/media/"):
            qs = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=False))
            if qs.get("name") in (None, "", "small", "medium", "thumb", "360x360", "240x240", "120x120"):
                qs["name"] = "large"
            u = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(qs), ""))
    except Exception:
        pass
    return u


def is_likely_image_url(raw_url: str) -> bool:
    u = html.unescape((raw_url or "").strip()).rstrip(".,;:")
    if not re.match(r"^https?://", u, re.IGNORECASE) or SKIP_IMAGE_RE.search(u):
        return False
    try:
        parsed = urllib.parse.urlsplit(u)
        if parsed.netloc.lower() == "pbs.twimg.com" and parsed.path.startswith(
            ("/media/", "/card_img/", "/ext_tw_video_thumb/", "/amplify_video_thumb/")
        ):
            return True
    except Exception:
        pass
    return bool(IMAGE_EXT_RE.search(u) or IMAGE_FORMAT_QS_RE.search(u))


def dedupe_image_urls(urls: list[str], limit: int = 6) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in urls:
        norm = normalize_image_url(raw)
        if not norm:
            continue
        key = norm.split("#", 1)[0]
        if key in seen:
            continue
        seen.add(key)
        out.append(norm)
        if len(out) >= limit:
            break
    return out


def extract_html_images(html_text: str, base_url: str = "") -> list[str]:
    if not html_text:
        return []
    found: list[str] = []
    for tag_m in re.finditer(r"(?is)<img\b[^>]*>", html_text):
        tag = tag_m.group(0)
        wm = re.search(r"""\bwidth\s*=\s*["']?(\d+)""", tag, re.IGNORECASE)
        hm = re.search(r"""\bheight\s*=\s*["']?(\d+)""", tag, re.IGNORECASE)
        if (wm and int(wm.group(1)) < 50) or (hm and int(hm.group(1)) < 50):
            continue
        sm = re.search(r"""\b(?:src|data-src)\s*=\s*["']([^"']+)["']""", tag, re.IGNORECASE)
        if not sm:
            continue
        norm = normalize_image_url(sm.group(1), base_url=base_url)
        if norm:
            found.append(norm)
    return found


def extract_feed_images(
    elem: ET.Element,
    html_blobs: list[str],
    base_url: str = "",
    limit: int = 6,
) -> list[str]:
    candidates: list[str] = []
    for sub in elem.iter():
        tag = local_tag(sub.tag)
        if tag in ("content", "thumbnail"):
            u = (sub.attrib.get("url") or "").strip()
            medium = (sub.attrib.get("medium") or "").lower()
            ctype = (sub.attrib.get("type") or "").lower()
            if u and (tag == "thumbnail" or medium == "image" or ctype.startswith("image/") or is_likely_image_url(u)):
                norm = normalize_image_url(u, base_url=base_url)
                if norm:
                    candidates.append(norm)
        elif tag == "enclosure":
            u = (sub.attrib.get("url") or "").strip()
            ctype = (sub.attrib.get("type") or "").lower()
            if u and (ctype.startswith("image/") or is_likely_image_url(u)):
                norm = normalize_image_url(u, base_url=base_url)
                if norm:
                    candidates.append(norm)
        elif tag == "link":
            rel = (sub.attrib.get("rel") or "").lower()
            ctype = (sub.attrib.get("type") or "").lower()
            href = (sub.attrib.get("href") or "").strip()
            if rel == "enclosure" and href and (ctype.startswith("image/") or is_likely_image_url(href)):
                norm = normalize_image_url(href, base_url=base_url)
                if norm:
                    candidates.append(norm)
        elif tag == "image":
            u = child_text(sub, ("url",)) or (sub.text or "").strip()
            if u:
                norm = normalize_image_url(u, base_url=base_url)
                if norm:
                    candidates.append(norm)

    for blob in html_blobs:
        candidates.extend(extract_html_images(blob, base_url=base_url))

    return dedupe_image_urls(candidates, limit=limit)


def all_children_text(elem: ET.Element, names: tuple[str, ...]) -> list[str]:
    out: list[str] = []
    for child in elem:
        if local_tag(child.tag) in names and child.text:
            val = child.text.strip()
            if val:
                out.append(val)
    return out


def canonicalize_url(raw_url: str) -> str:
    if not raw_url:
        return ""
    url = raw_url.strip()
    try:
        parsed = urllib.parse.urlsplit(url)
    except Exception:
        return url
    scheme = (parsed.scheme or "https").lower()
    netloc = parsed.netloc.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
    if netloc.endswith(":80") and scheme == "http":
        netloc = netloc[:-3]
    if netloc.endswith(":443") and scheme == "https":
        netloc = netloc[:-4]
    path = parsed.path or "/"
    if path != "/" and path.endswith("/"):
        path = path[:-1]
    query_pairs = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in TRACKING_PARAMS
    ]
    query_pairs.sort()
    query = urllib.parse.urlencode(query_pairs)
    return urllib.parse.urlunsplit((scheme, netloc, path, query, ""))


def url_hash(url: str) -> str:
    return hashlib.sha256(canonicalize_url(url).encode("utf-8")).hexdigest()[:24]


def normalize_title(title: str) -> str:
    s = html.unescape(title or "").lower()
    s = re.sub(r"https?://\S+", " ", s)
    s = re.sub(r"[^\w\u4e00-\u9fff]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def parse_datetime(raw: str | int | float | None) -> dt.datetime | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)):
        try:
            return dt.datetime.fromtimestamp(float(raw), tz=dt.timezone.utc)
        except Exception:
            return None
    s = str(raw).strip()
    if not s:
        return None
    # RFC 2822 (RSS pubDate)
    try:
        parsed = email.utils.parsedate_to_datetime(s)
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
            return parsed.astimezone(dt.timezone.utc)
    except Exception:
        pass
    # ISO 8601 (Atom / JSON API)
    iso = s.replace("Z", "+00:00")
    iso = re.sub(r"\.(\d{6})\d+", r".\1", iso)
    try:
        parsed = dt.datetime.fromisoformat(iso)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc)
    except Exception:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(s[:19], fmt).replace(tzinfo=dt.timezone.utc)
        except Exception:
            continue
    return None


def compile_keyword_matcher(keywords: list[str]):
    ascii_patterns: list[re.Pattern[str]] = []
    unicode_terms: list[str] = []
    for kw in keywords:
        k = kw.strip().lower()
        if not k:
            continue
        if all(ord(ch) < 128 for ch in k):
            pat = re.compile(rf"(?<![a-z0-9]){re.escape(k)}(?![a-z0-9])", re.IGNORECASE)
            ascii_patterns.append(pat)
        else:
            unicode_terms.append(k)

    def matches(text: str) -> bool:
        if not text:
            return False
        low = text.lower()
        for term in unicode_terms:
            if term in low:
                return True
        for pat in ascii_patterns:
            if pat.search(text):
                return True
        return False

    return matches


_REDDIT_LOCK = threading.Lock()
_REDDIT_LAST_TS = 0.0


def build_ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    # OpenSSL 3.0 兼容部分代理/服务端关闭连接时不发 close_notify 的情况（证书校验保持开启）
    if hasattr(ssl, "OP_IGNORE_UNEXPECTED_EOF"):
        ctx.options |= ssl.OP_IGNORE_UNEXPECTED_EOF
    return ctx


def build_opener(proxy: str) -> urllib.request.OpenerDirector:
    handlers: list[urllib.request.BaseHandler] = [
        urllib.request.HTTPSHandler(context=build_ssl_context())
    ]
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    return urllib.request.build_opener(*handlers)


def http_get(
    opener: urllib.request.OpenerDirector,
    url: str,
    timeout: int,
    user_agent: str,
    accept: str = "*/*",
    retries: int = 2,
) -> tuple[int, bytes]:
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": user_agent,
                "Accept": accept,
                "Accept-Encoding": "gzip",
                "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8",
                "Connection": "close",
            },
        )
        try:
            with opener.open(req, timeout=timeout) as resp:
                data = resp.read()
                encoding = (resp.headers.get("Content-Encoding") or "").lower()
                if "gzip" in encoding and data[:2] == b"\x1f\x8b":
                    data = gzip.decompress(data)
                return getattr(resp, "status", 200), data
        except urllib.error.HTTPError as exc:
            last_err = exc
            # 仅对 5xx 服务端临时错误重试；403/404/429 不重试
            if exc.code >= 500 and attempt < retries:
                time.sleep(1.2 * (attempt + 1))
                continue
            raise
        except (
            urllib.error.URLError,
            ssl.SSLError,
            TimeoutError,
            http.client.HTTPException,
            OSError,
        ) as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(1.2 * (attempt + 1))
                continue
            raise
    assert last_err is not None
    raise last_err


def local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1].lower()
    return tag.lower()


def child_text(elem: ET.Element, names: tuple[str, ...]) -> str:
    for child in elem:
        if local_tag(child.tag) in names and child.text:
            val = child.text.strip()
            if val:
                return val
    return ""


def parse_feed_xml(data: bytes, source: dict[str, Any]) -> list[dict[str, Any]]:
    # 清理 XML 中偶发的非法控制字符
    text = data.decode("utf-8", errors="replace")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
    root = ET.fromstring(text.encode("utf-8"))
    root_name = local_tag(root.tag)
    items: list[dict[str, Any]] = []

    if root_name == "feed":
        entries = [el for el in root if local_tag(el.tag) == "entry"]
        for entry in entries:
            title = clean_html(child_text(entry, ("title",)), max_len=240)
            link = ""
            for child in entry:
                if local_tag(child.tag) == "link":
                    href = (child.attrib.get("href") or "").strip()
                    rel = (child.attrib.get("rel") or "alternate").lower()
                    if href and (rel == "alternate" or not link):
                        link = href
                        if rel == "alternate":
                            break
            pub_raw = child_text(entry, ("published", "updated", "date"))
            pub_dt = parse_datetime(pub_raw)
            summary_raw = child_text(entry, ("summary", "content"))
            html_blobs = all_children_text(entry, ("content", "summary", "encoded", "description"))
            author = ""
            for child in entry:
                if local_tag(child.tag) == "author":
                    author = child_text(child, ("name",)) or (child.text or "").strip()
                    break
            if title and link:
                items.append({
                    "title": title,
                    "url": link,
                    "published_at": pub_dt.isoformat() if pub_dt else "",
                    "summary": clean_html(summary_raw, max_len=360),
                    "author": author,
                    "score": None,
                    "comments": None,
                    "discussion_url": "",
                    "image_urls": extract_feed_images(entry, html_blobs, base_url=link),
                })
    else:
        # RSS 2.0 或 RDF/RSS 1.0
        nodes = [el for el in root.iter() if local_tag(el.tag) == "item"]
        for node in nodes:
            title = clean_html(child_text(node, ("title",)), max_len=240)
            link = child_text(node, ("link", "guid"))
            pub_raw = child_text(node, ("pubdate", "date", "published", "updated"))
            pub_dt = parse_datetime(pub_raw)
            summary_raw = child_text(node, ("description", "encoded", "summary", "content"))
            html_blobs = all_children_text(node, ("encoded", "content", "description", "summary"))
            author = child_text(node, ("creator", "author"))
            if title and link:
                items.append({
                    "title": title,
                    "url": link,
                    "published_at": pub_dt.isoformat() if pub_dt else "",
                    "summary": clean_html(summary_raw, max_len=360),
                    "author": author,
                    "score": None,
                    "comments": None,
                    "discussion_url": "",
                    "image_urls": extract_feed_images(node, html_blobs, base_url=link),
                })

    return items


def pace_reddit(min_interval: float = 1.6) -> None:
    global _REDDIT_LAST_TS
    with _REDDIT_LOCK:
        now = time.monotonic()
        wait = min_interval - (now - _REDDIT_LAST_TS)
        if wait > 0:
            time.sleep(wait)
        _REDDIT_LAST_TS = time.monotonic()


def fetch_reddit(
    opener: urllib.request.OpenerDirector,
    source: dict[str, Any],
    settings: dict[str, Any],
    timeout: int,
    retries: int,
) -> tuple[list[dict[str, Any]], str]:
    sub = source["subreddit"]
    sort = source.get("sort", "hot")
    min_score = int(source.get("min_score", settings.get("reddit_min_score", 80)))
    json_url = f"https://www.reddit.com/r/{sub}/{sort}.json?limit=25&raw_json=1"
    rss_url = f"https://www.reddit.com/r/{sub}/{sort}.rss"
    ua = "python:ai-daily-reader:v1.0 (personal aggregator)"

    try:
        pace_reddit()
        _, raw = http_get(opener, json_url, timeout, ua, accept="application/json", retries=retries)
        payload = json.loads(raw.decode("utf-8", errors="replace"))
        children = payload.get("data", {}).get("children", [])
        results: list[dict[str, Any]] = []
        for child in children:
            d = child.get("data", {})
            if d.get("stickied") or d.get("pinned"):
                continue
            score = int(d.get("score") or 0)
            if score < min_score:
                continue
            permalink = d.get("permalink") or ""
            discussion_url = f"https://www.reddit.com{permalink}" if permalink else ""
            ext_url = (d.get("url") or "").strip()
            url = ext_url if ext_url and not d.get("is_self") else discussion_url
            flair = (d.get("link_flair_text") or "").strip()
            title = clean_html(d.get("title") or "", max_len=240)
            if flair:
                title = f"[{flair}] {title}"
            pub_dt = parse_datetime(d.get("created_utc"))
            img_candidates: list[str] = []
            if ext_url and is_likely_image_url(ext_url):
                img_candidates.append(ext_url)
            for p_img in (d.get("preview") or {}).get("images", []) or []:
                src_u = (p_img.get("source") or {}).get("url") or ""
                if src_u:
                    img_candidates.append(src_u)
            results.append({
                "title": title,
                "url": url or discussion_url,
                "published_at": pub_dt.isoformat() if pub_dt else "",
                "summary": clean_html(d.get("selftext") or "", max_len=360),
                "author": f"u/{d.get('author')}" if d.get("author") else "",
                "score": score,
                "comments": int(d.get("num_comments") or 0),
                "discussion_url": discussion_url,
                "image_urls": dedupe_image_urls(img_candidates, limit=4),
            })
        return results, "json"
    except Exception as json_err:
        # 降级到 Reddit 原生 RSS
        pace_reddit()
        _, raw = http_get(
            opener,
            rss_url,
            timeout,
            settings["user_agent"],
            accept="application/atom+xml,application/xml",
            retries=1,
        )
        items = parse_feed_xml(raw, source)
        for it in items:
            it["discussion_url"] = it["url"]
        return items, f"rss-fallback ({type(json_err).__name__})"


def fetch_hackernews(
    opener: urllib.request.OpenerDirector,
    source: dict[str, Any],
    settings: dict[str, Any],
    timeout: int,
    since_dt: dt.datetime,
    retries: int,
) -> tuple[list[dict[str, Any]], str]:
    min_points = int(source.get("min_points", settings.get("hn_min_points", 60)))
    since_ts = int(since_dt.timestamp())
    params = urllib.parse.urlencode({
        "tags": "story",
        "numericFilters": f"created_at_i>{since_ts},points>{min_points}",
        "hitsPerPage": 100,
    })
    url = f"https://hn.algolia.com/api/v1/search_by_date?{params}"
    _, raw = http_get(opener, url, timeout, settings["user_agent"], accept="application/json", retries=retries)
    payload = json.loads(raw.decode("utf-8", errors="replace"))
    results: list[dict[str, Any]] = []
    for hit in payload.get("hits", []):
        obj_id = hit.get("objectID") or ""
        hn_url = f"https://news.ycombinator.com/item?id={obj_id}" if obj_id else ""
        story_url = (hit.get("url") or "").strip() or hn_url
        pub_dt = parse_datetime(hit.get("created_at") or hit.get("created_at_i"))
        title = clean_html(hit.get("title") or "", max_len=240)
        if not title:
            continue
        results.append({
            "title": title,
            "url": story_url,
            "published_at": pub_dt.isoformat() if pub_dt else "",
            "summary": clean_html(hit.get("story_text") or "", max_len=300),
            "author": hit.get("author") or "",
            "score": int(hit.get("points") or 0),
            "comments": int(hit.get("num_comments") or 0),
            "discussion_url": hn_url,
            "image_urls": [],
        })
    return results, "algolia-api"


def fetch_hf_papers(
    opener: urllib.request.OpenerDirector,
    source: dict[str, Any],
    settings: dict[str, Any],
    timeout: int,
    retries: int,
) -> tuple[list[dict[str, Any]], str]:
    min_upvotes = int(source.get("min_upvotes", 25))
    url = "https://huggingface.co/api/daily_papers"
    _, raw = http_get(opener, url, timeout, settings["user_agent"], accept="application/json", retries=retries)
    rows = json.loads(raw.decode("utf-8", errors="replace"))
    results: list[dict[str, Any]] = []
    for row in rows:
        paper = row.get("paper") or row
        upvotes = int(paper.get("upvotes") or row.get("upvotes") or 0)
        if upvotes < min_upvotes:
            continue
        pid = paper.get("id") or ""
        title = clean_html(paper.get("title") or row.get("title") or "", max_len=240)
        summary = clean_html(paper.get("summary") or row.get("summary") or "", max_len=360)
        pub_dt = parse_datetime(row.get("publishedAt") or paper.get("publishedAt"))
        if not title or not pid:
            continue
        hf_imgs: list[str] = []
        thumb = row.get("thumbnail") or paper.get("thumbnail") or ""
        if thumb:
            hf_imgs.append(str(thumb))
        for mu in (row.get("mediaUrls") or []) + (paper.get("mediaUrls") or []):
            if isinstance(mu, str) and not SKIP_IMAGE_RE.search(mu):
                hf_imgs.append(mu)
        results.append({
            "title": title,
            "url": f"https://huggingface.co/papers/{pid}",
            "published_at": pub_dt.isoformat() if pub_dt else "",
            "summary": summary,
            "author": "",
            "score": upvotes,
            "comments": int(row.get("numComments") or 0),
            "discussion_url": f"https://huggingface.co/papers/{pid}",
            "image_urls": dedupe_image_urls(hf_imgs, limit=4),
        })
    return results, "hf-api"


def fetch_one_source(
    source: dict[str, Any],
    settings: dict[str, Any],
    proxy: str,
    timeout: int,
    since_dt: dt.datetime,
    kw_match,
) -> dict[str, Any]:
    t0 = time.monotonic()
    opener = build_opener(proxy)
    stype = source.get("type", "rss")
    max_items = int(source.get("max_items", settings.get("max_items_per_source", 15)))
    retries = int(settings.get("retries", 2))
    mode = stype

    try:
        if stype == "rss":
            url = (source.get("url") or "").strip()
            if not url:
                return {
                    "source_id": source["id"],
                    "name": source["name"],
                    "ok": False,
                    "mode": "rss",
                    "raw_count": 0,
                    "kept_count": 0,
                    "latest_pub": "",
                    "elapsed_ms": 0,
                    "error": "未配置 url",
                    "items": [],
                }
            _, raw = http_get(
                opener,
                url,
                timeout,
                settings["user_agent"],
                accept="application/rss+xml,application/atom+xml,application/xml,text/xml;q=0.9,*/*;q=0.8",
                retries=retries,
            )
            raw_items = parse_feed_xml(raw, source)
        elif stype == "reddit":
            raw_items, mode = fetch_reddit(opener, source, settings, timeout, retries)
        elif stype == "hackernews":
            raw_items, mode = fetch_hackernews(opener, source, settings, timeout, since_dt, retries)
        elif stype == "hf_papers":
            raw_items, mode = fetch_hf_papers(opener, source, settings, timeout, retries)
        else:
            raise ValueError(f"不支持的信源类型: {stype}")

        pub_dates = [
            pd for pd in (parse_datetime(it.get("published_at")) for it in raw_items)
            if pd is not None
        ]
        latest_pub = max(pub_dates).astimezone().strftime("%m-%d") if pub_dates else ""

        kept: list[dict[str, Any]] = []
        for it in raw_items:
            pub_dt = parse_datetime(it.get("published_at"))
            if pub_dt is not None and pub_dt < since_dt:
                continue
            if source.get("filter_ai"):
                blob = f"{it.get('title', '')} {it.get('summary', '')}"
                if not kw_match(blob):
                    continue
            enriched = {
                **it,
                "canonical_url": canonicalize_url(it["url"]),
                "url_hash": url_hash(it["url"]),
                "title_norm": normalize_title(it["title"]),
                "source_id": source["id"],
                "source_name": source["name"],
                "category": source.get("category", "media"),
                "credibility": source.get("credibility", "clue"),
                "priority": int(source.get("priority", 5)),
                "also_seen_on": [],
            }
            kept.append(enriched)

        # 按热度或时间排序后截断
        kept.sort(
            key=lambda x: (
                x.get("score") if x.get("score") is not None else -1,
                x.get("published_at") or "",
            ),
            reverse=True,
        )
        kept = kept[:max_items]
        return {
            "source_id": source["id"],
            "name": source["name"],
            "ok": True,
            "mode": mode,
            "raw_count": len(raw_items),
            "kept_count": len(kept),
            "latest_pub": latest_pub,
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
            "error": "",
            "items": kept,
        }
    except urllib.error.HTTPError as exc:
        err = f"HTTP {exc.code} {exc.reason}"
    except urllib.error.URLError as exc:
        err = f"网络错误: {exc.reason}"
    except ET.ParseError as exc:
        err = f"XML 解析失败: {exc}"
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"

    return {
        "source_id": source["id"],
        "name": source["name"],
        "ok": False,
        "mode": mode,
        "raw_count": 0,
        "kept_count": 0,
        "latest_pub": "",
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
        "error": err,
        "items": [],
    }


def merge_same_day_duplicates(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """合并同一天跨信源的重复条目，保留更高优先级信源为主条，把其他讨论挂到 also_seen_on。"""
    ordered = sorted(
        items,
        key=lambda x: (
            x.get("priority", 0),
            1 if x.get("category") == "official" else 0,
            x.get("score") or 0,
            x.get("published_at") or "",
        ),
        reverse=True,
    )
    merged: list[dict[str, Any]] = []
    by_hash: dict[str, dict[str, Any]] = {}

    def attach(primary: dict[str, Any], dup: dict[str, Any]) -> None:
        ref = {
            "source_name": dup["source_name"],
            "score": dup.get("score"),
            "comments": dup.get("comments"),
            "discussion_url": dup.get("discussion_url") or dup["url"],
        }
        existing_urls = {r["discussion_url"] for r in primary["also_seen_on"]}
        if ref["discussion_url"] not in existing_urls and ref["source_name"] != primary["source_name"]:
            primary["also_seen_on"].append(ref)
        dup_imgs = dup.get("image_urls") or []
        if dup_imgs:
            primary["image_urls"] = dedupe_image_urls(
                (primary.get("image_urls") or []) + dup_imgs,
                limit=8,
            )

    for it in ordered:
        h = it["url_hash"]
        if h in by_hash:
            attach(by_hash[h], it)
            continue

        matched_primary = None
        tn = it["title_norm"]
        if len(tn) >= 22:
            for existing in merged:
                etn = existing["title_norm"]
                if len(etn) < 22:
                    continue
                if abs(len(tn) - len(etn)) > max(len(tn), len(etn)) * 0.35:
                    continue
                if SequenceMatcher(None, tn, etn).ratio() >= 0.86:
                    matched_primary = existing
                    break

        if matched_primary is not None:
            attach(matched_primary, it)
        else:
            by_hash[h] = it
            merged.append(it)

    return merged


def init_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS seen_items (
            url_hash TEXT PRIMARY KEY,
            canonical_url TEXT NOT NULL,
            title_norm TEXT NOT NULL,
            title TEXT NOT NULL,
            source_id TEXT NOT NULL,
            first_seen_date TEXT NOT NULL,
            last_seen_date TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_title_norm ON seen_items(title_norm)")
    conn.commit()
    return conn


def filter_and_record_seen(
    items: list[dict[str, Any]],
    target_date: str,
    db_path: Path,
    include_seen: bool,
    dry_run: bool,
) -> tuple[list[dict[str, Any]], int]:
    """
    仅过滤 first_seen_date < target_date 的历史旧闻。
    同一天重复运行 fetch.py 时，当天首次见到的条目仍会保留（幂等）。
    """
    if not db_path.exists() and dry_run:
        return items, 0

    conn = init_db(db_path)
    kept: list[dict[str, Any]] = []
    skipped = 0
    try:
        cur = conn.cursor()
        for it in items:
            row = cur.execute(
                "SELECT first_seen_date FROM seen_items WHERE url_hash = ?",
                (it["url_hash"],),
            ).fetchone()
            if row is None and len(it["title_norm"]) >= 20:
                row = cur.execute(
                    "SELECT first_seen_date FROM seen_items WHERE title_norm = ? ORDER BY first_seen_date ASC LIMIT 1",
                    (it["title_norm"],),
                ).fetchone()

            if row is not None and row[0] < target_date and not include_seen:
                skipped += 1
                if not dry_run:
                    cur.execute(
                        "UPDATE seen_items SET last_seen_date = ? WHERE url_hash = ?",
                        (target_date, it["url_hash"]),
                    )
                continue

            it["first_seen_date"] = row[0] if row is not None else target_date
            kept.append(it)

            if not dry_run:
                if row is None:
                    cur.execute(
                        """
                        INSERT OR IGNORE INTO seen_items
                        (url_hash, canonical_url, title_norm, title, source_id, first_seen_date, last_seen_date)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            it["url_hash"],
                            it["canonical_url"],
                            it["title_norm"],
                            it["title"],
                            it["source_id"],
                            target_date,
                            target_date,
                        ),
                    )
                else:
                    cur.execute(
                        "UPDATE seen_items SET last_seen_date = ? WHERE url_hash = ?",
                        (target_date, it["url_hash"]),
                    )
        if not dry_run:
            conn.commit()
    finally:
        conn.close()
    return kept, skipped


def extract_inbox_urls_and_images(body: str) -> tuple[str, list[str], list[str]]:
    raw_urls = [u.rstrip(".,;:") for u in re.findall(r"https?://[^\s)>\]\"'`]+", body)]
    img_candidates: list[str] = []
    # Markdown 图片语法 ![alt](url)
    for mu in re.findall(r"!\[[^\]]*\]\((https?://[^\s)]+)\)", body):
        img_candidates.append(mu)
    # 显式配图字段行
    for lm in re.finditer(
        r"(?im)^[ \t>*-]*\*{0,2}(?:配图|图片|附图|截图|media|images?)\*{0,2}[：:]\s*(.+)$",
        body,
    ):
        for iu in re.findall(r"https?://[^\s)>\]\"'`,，、]+", lm.group(1)):
            img_candidates.append(iu)
    for u in raw_urls:
        if is_likely_image_url(u):
            img_candidates.append(u)
    image_urls = dedupe_image_urls(img_candidates, limit=16)
    img_raw_set = {u for u in raw_urls if is_likely_image_url(u)}
    for iu in img_candidates:
        img_raw_set.add(iu.rstrip(".,;:"))
    non_img_urls = [u for u in raw_urls if u not in img_raw_set]
    primary_url = non_img_urls[0] if non_img_urls else (raw_urls[0] if raw_urls else "")
    extra_urls = non_img_urls[1:] if non_img_urls else raw_urls[1:]
    return primary_url, extra_urls, image_urls


def parse_inbox_files(target_date: str) -> list[dict[str, Any]]:
    if not INBOX_DIR.exists():
        return []
    files = sorted(
        p for p in INBOX_DIR.glob(f"{target_date}*.md")
        if p.is_file() and p.name.upper() != "TEMPLATE.MD"
    )
    entries: list[dict[str, Any]] = []
    for path in files:
        content = path.read_text(encoding="utf-8", errors="replace").strip()
        if not content:
            continue
        sections = re.split(r"(?m)^##\s+", content)
        # 丢弃文件顶部 # 标题与说明区块（若无 ## 则整篇保留）
        if len(sections) == 1:
            body = re.sub(r"(?m)^#.*$", "", content).strip()
            body = re.sub(r"(?m)^>.*$", "", body).strip()
            if body:
                primary_url, extra_urls, image_urls = extract_inbox_urls_and_images(body)
                entries.append({
                    "title": f"手动笔记 ({path.name})",
                    "url": primary_url,
                    "extra_urls": extra_urls,
                    "image_urls": image_urls,
                    "credibility": "clue",
                    "source_name": f"Inbox/{path.name}",
                    "source_id": f"inbox:{path.name}",
                    "category": "inbox",
                    "priority": 12,
                    "raw_markdown": body,
                })
            continue

        for sec in sections[1:]:
            lines = sec.strip().splitlines()
            if not lines:
                continue
            title = lines[0].strip()
            body = "\n".join(lines[1:]).strip()
            if not title or title.startswith(("线索 1：一句话标题", "线索 1：把这里改成你的第一条标题")):
                continue
            primary_url, extra_urls, image_urls = extract_inbox_urls_and_images(body)
            cred_match = re.search(
                r"(?:可信度|credibility)\*{0,2}[：:]\s*\*{0,2}`?(official|clue|rumor|community|官宣|强线索|传闻|社区)`?",
                body,
                re.IGNORECASE,
            )
            cred_map = {
                "official": "official", "官宣": "official",
                "clue": "clue", "强线索": "clue",
                "rumor": "rumor", "传闻": "rumor",
                "community": "community", "社区": "community",
            }
            cred = cred_map.get(cred_match.group(1).lower(), "clue") if cred_match else "clue"
            src_match = re.search(r"(?:来源|source)\*{0,2}[：:]\s*(.+)", body, re.IGNORECASE)
            src_label = src_match.group(1).strip() if src_match else f"Inbox/{path.name}"
            entries.append({
                "title": title,
                "url": primary_url,
                "extra_urls": extra_urls,
                "image_urls": image_urls,
                "credibility": cred,
                "source_name": src_label,
                "source_id": f"inbox:{path.name}",
                "category": "inbox",
                "priority": 12,
                "raw_markdown": body,
            })
    return entries


def format_pub_time(iso_str: str) -> str:
    parsed = parse_datetime(iso_str)
    if not parsed:
        return "时间未知"
    local_dt = parsed.astimezone()
    return local_dt.strftime("%m-%d %H:%M")


def load_pending_optimizations(watchlist_path: Path) -> list[dict[str, Any]]:
    """读取 x_watchlist.json 中的 optimization_log，返回仍含未处理项的轮次列表。"""
    if not watchlist_path.exists():
        return []
    try:
        data = json.loads(watchlist_path.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"警告：读取 {watchlist_path} 失败，跳过账号优化提醒（{exc}）", file=sys.stderr)
        return []

    pending_rounds: list[dict[str, Any]] = []
    for entry in data.get("optimization_log", []):
        pending_items = [
            it for it in entry.get("items", [])
            if str(it.get("status", "pending")).strip().lower() not in DONE_OPT_STATUSES
        ]
        if pending_items:
            pending_rounds.append({
                "round": entry.get("round"),
                "title": entry.get("title") or f"第 {entry.get('round')} 次优化",
                "recorded_at": entry.get("recorded_at") or "",
                "items": pending_items,
            })
    return pending_rounds


def print_optimization_reminder(pending_rounds: list[dict[str, Any]]) -> None:
    if not pending_rounds:
        return
    total = sum(len(r["items"]) for r in pending_rounds)
    print(f"\n⚠️  [X 账号优化提醒] config/x_watchlist.json 中仍有 {total} 项未处理：")
    for r in pending_rounds:
        date_hint = f" ({r['recorded_at']})" if r.get("recorded_at") else ""
        print(f"  ● {r['title']}{date_hint} — 待处理 {len(r['items'])} 项")
        for it in r["items"]:
            act = ACTION_LABELS.get(it.get("action", ""), it.get("action", "调整"))
            iid = it.get("id", "-")
            handle = it.get("handle", "")
            lid = it.get("list_id", "")
            sug = it.get("suggestion") or it.get("reason") or ""
            print(f"      - [{iid}] [{act}] {handle} ({lid})：{sug}")
    print('  提示：在 X 处理完后，将对应条目的 "status" 改为 "done"（跳过则改为 "ignored"）即可消除提醒。\n')


def format_duration(ms: int | None) -> str:
    if ms is None:
        return "未记录"
    sec = ms / 1000.0
    if sec >= 60:
        mins = int(sec // 60)
        rem = sec - mins * 60
        return f"{mins}m {rem:.0f}s ({sec:.1f}s)"
    return f"{sec:.2f}s"


def extract_x_timing(
    target_date: str,
    cli_x_seconds: float | None,
    inbox_items: list[dict[str, Any]],
) -> dict[str, Any]:
    """将 X Lists 浏览器扫描作为独立信源提取耗时与条数（支持 inbox 注释或 --x-seconds）。"""
    x_file = INBOX_DIR / f"{target_date}-x.md"
    x_kept = sum(1 for it in inbox_items if it.get("source_id") == f"inbox:{target_date}-x.md")
    meta: dict[str, Any] = {}

    if x_file.exists():
        text = x_file.read_text(encoding="utf-8", errors="replace")
        cm = re.search(r"<!--\s*x-timing:\s*(\{.*?\})\s*-->", text, re.DOTALL | re.IGNORECASE)
        if cm:
            try:
                parsed = json.loads(cm.group(1))
                if isinstance(parsed, dict):
                    meta = parsed
            except Exception:
                pass
        if "elapsed_ms" not in meta and "elapsed_s" not in meta and "total_s" not in meta:
            sm = re.search(r"(?:抓取耗时|耗时)[：:]\s*([0-9]+(?:\.[0-9]+)?)\s*(?:秒|s)\b", text, re.IGNORECASE)
            if sm:
                meta["elapsed_s"] = float(sm.group(1))

    elapsed_ms: int | None = None
    if cli_x_seconds is not None and cli_x_seconds >= 0:
        elapsed_ms = int(round(cli_x_seconds * 1000))
    elif meta.get("elapsed_ms") is not None:
        elapsed_ms = int(round(float(meta["elapsed_ms"])))
    elif meta.get("elapsed_s") is not None:
        elapsed_ms = int(round(float(meta["elapsed_s"]) * 1000))
    elif meta.get("total_s") is not None:
        elapsed_ms = int(round(float(meta["total_s"]) * 1000))

    raw_count = meta.get("scanned_tweets")
    return {
        "source_id": "x-lists-browser",
        "name": "X Lists (内置浏览器)",
        "mode": "browser",
        "ok": True if x_file.exists() else None,
        "elapsed_ms": elapsed_ms,
        "raw_count": int(raw_count) if raw_count is not None else None,
        "kept_count": x_kept,
        "started_at": meta.get("started_at", ""),
        "ended_at": meta.get("ended_at", ""),
        "lists": meta.get("lists", []),
        "note": meta.get("note", "" if x_file.exists() else "本次未生成 X List 汇总文件"),
    }


def build_timing_record(
    target_date: str,
    mode: str,
    hours: int,
    max_workers: int,
    proxy: str,
    wall_ms: int | None,
    reports: list[dict[str, Any]],
    x_timing: dict[str, Any],
) -> dict[str, Any]:
    sorted_sources = sorted(
        [
            {
                "source_id": r["source_id"],
                "name": r["name"],
                "mode": r.get("mode", ""),
                "ok": bool(r.get("ok")),
                "elapsed_ms": int(r.get("elapsed_ms") or 0),
                "raw_count": int(r.get("raw_count") or 0),
                "kept_count": int(r.get("kept_count") or 0),
                "error": r.get("error", ""),
            }
            for r in reports
        ],
        key=lambda x: x["elapsed_ms"],
        reverse=True,
    )
    sum_ms = sum(s["elapsed_ms"] for s in sorted_sources)
    ok_count = sum(1 for s in sorted_sources if s["ok"])
    return {
        "date": target_date,
        "recorded_at": dt.datetime.now().isoformat(timespec="seconds"),
        "mode": mode,
        "hours": hours,
        "max_workers": max_workers,
        "proxy_enabled": bool(proxy),
        "auto_wall_ms": wall_ms,
        "auto_sum_ms": sum_ms,
        "auto_ok_count": ok_count,
        "auto_total_sources": len(sorted_sources),
        "x_source": x_timing,
        "sources": sorted_sources,
    }


def append_timing_log(log_path: Path, record: dict[str, Any]) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def build_digest_markdown(
    target_date: str,
    hours: int,
    inbox_items: list[dict[str, Any]],
    items: list[dict[str, Any]],
    reports: list[dict[str, Any]],
    skipped_seen: int,
    pending_optimizations: list[dict[str, Any]] | None = None,
    timing_record: dict[str, Any] | None = None,
) -> str:
    ok_count = sum(1 for r in reports if r["ok"])
    fail_reports = [r for r in reports if not r["ok"]]
    pending_rounds = pending_optimizations or []
    pending_total = sum(len(r["items"]) for r in pending_rounds)

    lines: list[str] = [
        f"# AI Daily 原始素材简报 — {target_date}",
        "",
        f"- 生成时间：{dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"- 时间窗口：最近 {hours} 小时",
        f"- X / 手动线索：**{len(inbox_items)}** 条",
        f"- 自动抓取新增：**{len(items)}** 条（已自动过滤往日旧闻 {skipped_seen} 条）",
        f"- 信源状态：{ok_count}/{len(reports)} 成功",
        f"- X 账号待优化项：**{pending_total}** 项",
        "",
    ]

    if pending_rounds:
        lines.append(
            f"> **⚠️ X 账号优化待办提醒（共 {pending_total} 项未处理，来源：`config/x_watchlist.json`）**"
        )
        for r in pending_rounds:
            date_hint = f" · {r['recorded_at']}" if r.get("recorded_at") else ""
            lines.append(f"> - **{r['title']}**{date_hint}（{len(r['items'])} 项）")
            for it in r["items"]:
                act = ACTION_LABELS.get(it.get("action", ""), it.get("action", "调整"))
                sug = it.get("suggestion") or it.get("reason") or ""
                lines.append(
                    f">   - `{it.get('id', '-')}` [{act}] **{it.get('handle', '')}**（`{it.get('list_id', '')}`）：{sug}"
                )
        lines.append('> - _处理完后将对应条目的 `"status"` 改为 `"done"`（或 `"ignored"`）即可消除提醒。_')
        lines.append("")

    if fail_reports:
        lines.append("> **部分信源本次拉取失败**（可能需要开启代理或检查 RSS 是否改版）：")
        for r in fail_reports:
            lines.append(f"> - `{r['source_id']}` ({r['name']})：{r['error']}")
        lines.append("")

    grouped: dict[str, list[dict[str, Any]]] = {cat: [] for cat in CATEGORY_ORDER}
    grouped["inbox"] = inbox_items
    for it in items:
        cat = it.get("category", "media")
        grouped.setdefault(cat, []).append(it)

    for cat in CATEGORY_ORDER:
        bucket = grouped.get(cat, [])
        if not bucket:
            if cat == "inbox":
                lines.append(f"## {CATEGORY_TITLES[cat]}")
                lines.append("")
                lines.append(f"_今日暂无手动线索。可将 X List 浏览器汇总写入 `inbox/{target_date}-x.md`，或运行 `python scripts/fetch.py --init-inbox` 创建手记文件。_")
                lines.append("")
            continue

        lines.append(f"## {CATEGORY_TITLES.get(cat, cat)}（{len(bucket)}）")
        lines.append("")

        if cat == "inbox":
            for idx, it in enumerate(bucket, 1):
                badge = CREDIBILITY_BADGE.get(it["credibility"], "🟡 强线索")
                lines.append(f"### {idx}. {badge} {it['title']}")
                lines.append(f"- 来源：{it['source_name']}（文件：`{it['source_id']}`）")
                if it.get("url"):
                    lines.append(f"- 链接：{it['url']}")
                if it.get("raw_markdown"):
                    lines.append("")
                    lines.append(it["raw_markdown"])
                lines.append("")
            continue

        bucket.sort(
            key=lambda x: (
                len(x.get("also_seen_on") or []),
                x.get("priority", 0),
                x.get("score") or 0,
                x.get("published_at") or "",
            ),
            reverse=True,
        )

        for idx, it in enumerate(bucket, 1):
            badge = CREDIBILITY_BADGE.get(it.get("credibility", "clue"), "🟡 强线索")
            meta_parts = [it["source_name"], format_pub_time(it.get("published_at", ""))]
            if it.get("score") is not None:
                meta_parts.append(f"👍 {it['score']}")
            if it.get("comments") is not None:
                meta_parts.append(f"💬 {it['comments']}")
            meta = " · ".join(meta_parts)

            lines.append(f"### {idx}. {badge} {it['title']}")
            lines.append(f"- **元信息**：{meta}")
            lines.append(f"- **原文链接**：{it['url']}")
            if it.get("discussion_url") and it["discussion_url"] != it["url"]:
                lines.append(f"- **社区讨论**：{it['discussion_url']}")
            if it.get("summary"):
                lines.append(f"- **摘要**：{it['summary']}")
            if it.get("image_urls"):
                imgs = it["image_urls"]
                shown = " | ".join(imgs[:2])
                more = f"（另有 {len(imgs) - 2} 张见 `raw.json`）" if len(imgs) > 2 else ""
                lines.append(f"- **候选配图**：{len(imgs)} 张 · {shown}{more}")
            if it.get("also_seen_on"):
                cross = []
                for ref in it["also_seen_on"]:
                    stat = ""
                    if ref.get("score") is not None:
                        stat += f" 👍{ref['score']}"
                    if ref.get("comments") is not None:
                        stat += f" 💬{ref['comments']}"
                    cross.append(f"[{ref['source_name']}{stat}]({ref['discussion_url']})")
                lines.append(f"- **跨源同题热议**：{' | '.join(cross)}")
            lines.append("")

    if timing_record:
        lines.append("## 九、各信源抓取耗时统计（按耗时降序）")
        lines.append("")
        xs = timing_record.get("x_source") or {}
        wall_str = format_duration(timing_record.get("auto_wall_ms"))
        sum_str = format_duration(timing_record.get("auto_sum_ms"))
        x_str = format_duration(xs.get("elapsed_ms"))
        lines.append(
            f"- **X 独立源耗时**：{x_str} ｜ **自动信源并发总耗时**：{wall_str}（累计请求耗时 {sum_str}，历史日志见 `data/fetch_timings.jsonl`）"
        )
        lines.append("")
        lines.append("| 信源 ID | 名称 | 方式 | 状态 | 耗时 | 保留/扫描 |")
        lines.append("| :--- | :--- | :--- | :--- | ---: | ---: |")
        all_rows: list[dict[str, Any]] = []
        if xs:
            all_rows.append(xs)
        all_rows.extend(timing_record.get("sources") or [])
        all_rows.sort(key=lambda r: r.get("elapsed_ms") if r.get("elapsed_ms") is not None else -1, reverse=True)
        for row in all_rows:
            ok_val = row.get("ok")
            st = "✅" if ok_val is True else ("⚪ 未抓" if ok_val is None else "❌")
            raw_c = row.get("raw_count")
            kept_c = row.get("kept_count")
            cnt_str = f"{kept_c if kept_c is not None else '-'} / {raw_c if raw_c is not None else '-'}"
            lines.append(
                f"| `{row.get('source_id', '')}` | {row.get('name', '')} | {row.get('mode', '')} "
                f"| {st} | {format_duration(row.get('elapsed_ms'))} | {cnt_str} |"
            )
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def init_inbox_file(target_date: str) -> Path:
    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    target = INBOX_DIR / f"{target_date}.md"
    if target.exists():
        print(f"已存在，未覆盖：{target}")
        return target
    header = (
        f"# {target_date} 手动线索池（Inbox）\n\n"
        f"> 随手粘贴今天刷 X / 社区 / 群聊看到的爆料、高管剧透、实测链接或你的想法。\n"
        f"> 支持直接按 `## 标题` 分条，也支持直接丢链接和几句话。\n\n"
        f"## 线索 1：把这里改成你的第一条标题\n"
        f"- **来源**：@账号名 / X\n"
        f"- **链接**：\n"
        f"- **可信度**：clue（可选 official / clue / rumor / community）\n"
        f"- **核心内容**：\n"
        f"- **评论区反馈**：\n"
        f"- **我的想法**：\n"
    )
    target.write_text(header, encoding="utf-8")
    print(f"已创建：{target}")
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description="AI Daily 零依赖信源抓取与跨天去重工具")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="信源配置文件路径")
    parser.add_argument("--watchlist", type=Path, default=DEFAULT_WATCHLIST, help="X 账号与优化日志配置文件路径")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="SQLite 去重库路径")
    parser.add_argument("--timing-log", type=Path, default=DEFAULT_TIMING_LOG, help="各信源耗时历史 JSONL 日志路径")
    parser.add_argument("--x-seconds", type=float, default=None, help="手动传入本次 X List 浏览器扫描耗时（秒）")
    parser.add_argument("--date", default=local_today_str(), help="目标日期 YYYY-MM-DD（默认今天）")
    parser.add_argument("--hours", type=int, default=0, help="抓取最近多少小时的内容（默认读配置）")
    parser.add_argument("--proxy", default="", help="HTTP/HTTPS 代理，如 http://127.0.0.1:7890")
    parser.add_argument("--timeout", type=int, default=0, help="单个请求超时秒数（默认读配置）")
    parser.add_argument("--only", default="", help="仅抓取指定 source id，逗号分隔")
    parser.add_argument("--check", action="store_true", help="体检所有启用信源的连通性，不写文件与去重库")
    parser.add_argument("--init-inbox", action="store_true", help="创建当日 inbox/YYYY-MM-DD.md 模板")
    parser.add_argument("--only-inbox", action="store_true", help="跳过网络请求，仅合并已有 raw.json 与最新 inbox")
    parser.add_argument("--include-seen", action="store_true", help="包含往日已看过的条目（临时关闭跨天过滤）")
    parser.add_argument("--dry-run", action="store_true", help="演习模式：执行抓取与统计，但不写入输出和去重库")
    args = parser.parse_args()

    if args.init_inbox:
        init_inbox_file(args.date)
        return 0

    if not args.config.exists():
        print(f"错误：找不到配置文件 {args.config}", file=sys.stderr)
        return 1

    cfg = json.loads(args.config.read_text(encoding="utf-8"))
    settings = cfg.get("settings", {})
    hours = args.hours or int(settings.get("default_hours", 36))
    timeout = args.timeout or int(settings.get("timeout_seconds", 15))
    proxy = (
        args.proxy
        or settings.get("proxy")
        or os.environ.get("HTTPS_PROXY")
        or os.environ.get("HTTP_PROXY")
        or ""
    ).strip()
    max_workers = int(settings.get("max_workers", 8))
    kw_match = compile_keyword_matcher(settings.get("ai_keywords", []))

    only_ids = {s.strip() for s in args.only.split(",") if s.strip()}
    sources = [
        s for s in cfg.get("sources", [])
        if s.get("enabled", True) and (not only_ids or s.get("id") in only_ids)
    ]

    out_dir = OUTPUT_DIR / args.date
    raw_path = out_dir / "raw.json"
    digest_path = out_dir / "digest.md"
    pending_opts = load_pending_optimizations(args.watchlist)

    if args.only_inbox:
        prev_items: list[dict[str, Any]] = []
        prev_reports: list[dict[str, Any]] = []
        prev_wall_ms: int | None = None
        skipped_seen = 0
        if raw_path.exists():
            prev = json.loads(raw_path.read_text(encoding="utf-8"))
            prev_items = prev.get("items", [])
            prev_reports = prev.get("reports", [])
            prev_wall_ms = (prev.get("timings") or {}).get("auto_wall_ms")
            skipped_seen = int(prev.get("skipped_seen", 0))
        inbox_items = parse_inbox_files(args.date)
        x_timing = extract_x_timing(args.date, args.x_seconds, inbox_items)
        timing_rec = build_timing_record(
            args.date, "only_inbox", hours, max_workers, proxy, prev_wall_ms, prev_reports, x_timing
        )
        digest_md = build_digest_markdown(
            args.date, hours, inbox_items, prev_items, prev_reports, skipped_seen, pending_opts, timing_rec
        )
        if not args.dry_run:
            out_dir.mkdir(parents=True, exist_ok=True)
            raw_payload = {
                "date": args.date,
                "generated_at": dt.datetime.now().isoformat(),
                "hours": hours,
                "skipped_seen": skipped_seen,
                "pending_optimizations": pending_opts,
                "timings": timing_rec,
                "inbox_items": inbox_items,
                "items": prev_items,
                "reports": prev_reports,
            }
            raw_path.write_text(json.dumps(raw_payload, ensure_ascii=False, indent=2), encoding="utf-8")
            digest_path.write_text(digest_md, encoding="utf-8")
            append_timing_log(args.timing_log, timing_rec)
            print(
                f"已更新合并简报：{digest_path}（Inbox {len(inbox_items)} 条 + 已有抓取 {len(prev_items)} 条）\n"
                f"耗时已记录至：{args.timing_log}（X：{format_duration(x_timing['elapsed_ms'])}）"
            )
        else:
            print(f"[dry-run] Inbox {len(inbox_items)} 条 + 已有抓取 {len(prev_items)} 条")
        print_optimization_reminder(pending_opts)
        return 0

    since_dt = utc_now() - dt.timedelta(hours=hours)
    print(f"开始抓取 {len(sources)} 个信源（窗口：近 {hours} 小时" + (f"，代理：{proxy}" if proxy else "") + "）...")

    t_wall = time.monotonic()
    reports: list[dict[str, Any]] = []
    all_items: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        future_map = {
            pool.submit(fetch_one_source, src, settings, proxy, timeout, since_dt, kw_match): src
            for src in sources
        }
        for fut in concurrent.futures.as_completed(future_map):
            res = fut.result()
            status = "OK  " if res["ok"] else "FAIL"
            latest_hint = f", 最新 {res['latest_pub']}" if res.get("latest_pub") else ""
            detail = (
                f"{res['kept_count']:>2}/{res['raw_count']:<4} 条 ({res['mode']}{latest_hint}, {res['elapsed_ms']}ms)"
                if res["ok"]
                else f"{res['error']} ({res['elapsed_ms']}ms)"
            )
            print(f"  [{status}] {res['source_id']:<20} {detail}")
            reports.append({k: v for k, v in res.items() if k != "items"})
            if res["ok"]:
                all_items.extend(res["items"])

    wall_ms = int((time.monotonic() - t_wall) * 1000)
    reports.sort(key=lambda r: (not r["ok"], r["source_id"]))

    if args.check:
        ok_n = sum(1 for r in reports if r["ok"])
        print(f"\n体检完成：{ok_n}/{len(reports)} 个信源可用（并发总耗时 {format_duration(wall_ms)}）。")
        if not args.dry_run:
            x_timing = extract_x_timing(args.date, args.x_seconds, [])
            timing_rec = build_timing_record(
                args.date, "check", hours, max_workers, proxy, wall_ms, reports, x_timing
            )
            append_timing_log(args.timing_log, timing_rec)
            print(f"耗时已记录至：{args.timing_log}")
        print_optimization_reminder(pending_opts)
        return 0 if ok_n > 0 else 2

    merged_items = merge_same_day_duplicates(all_items)
    fresh_items, skipped_seen = filter_and_record_seen(
        merged_items,
        target_date=args.date,
        db_path=args.db,
        include_seen=args.include_seen,
        dry_run=args.dry_run,
    )
    inbox_items = parse_inbox_files(args.date)
    x_timing = extract_x_timing(args.date, args.x_seconds, inbox_items)
    timing_rec = build_timing_record(
        args.date, "fetch", hours, max_workers, proxy, wall_ms, reports, x_timing
    )
    digest_md = build_digest_markdown(
        args.date, hours, inbox_items, fresh_items, reports, skipped_seen, pending_opts, timing_rec
    )

    print(
        f"\n汇总完成：原始 {len(all_items)} 条 → 同日聚合 {len(merged_items)} 条 "
        f"→ 过滤往日旧闻 {skipped_seen} 条 → 新增 {len(fresh_items)} 条；Inbox {len(inbox_items)} 条。\n"
        f"耗时统计：自动信源并发 {format_duration(wall_ms)}（累计 {format_duration(timing_rec['auto_sum_ms'])}）"
        f"｜ X 独立源 {format_duration(x_timing['elapsed_ms'])}。"
    )

    if args.dry_run:
        print("[dry-run] 未写入文件与 SQLite 去重库。")
        print_optimization_reminder(pending_opts)
        return 0

    out_dir.mkdir(parents=True, exist_ok=True)
    raw_payload = {
        "date": args.date,
        "generated_at": dt.datetime.now().isoformat(),
        "hours": hours,
        "skipped_seen": skipped_seen,
        "pending_optimizations": pending_opts,
        "timings": timing_rec,
        "inbox_items": inbox_items,
        "items": fresh_items,
        "reports": reports,
    }
    raw_path.write_text(json.dumps(raw_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    digest_path.write_text(digest_md, encoding="utf-8")
    append_timing_log(args.timing_log, timing_rec)
    print(f"已写入：\n  - {digest_path}\n  - {raw_path}\n  - {args.timing_log}")
    print_optimization_reminder(pending_opts)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
