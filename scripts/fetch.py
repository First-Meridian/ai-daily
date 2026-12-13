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

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from common import (  # noqa: E402
    IMAGE_EXT_RE,
    IMAGE_FORMAT_QS_RE,
    ROOT_DIR,
    SKIP_IMAGE_RE,
    build_opener,
    build_ssl_context,
    configure_utf8_stdio,
    dedupe_image_urls,
    extract_tweet_status_id,
    is_likely_image_url,
    load_merged_settings,
    normalize_image_url,
    resolve_proxy,
)

configure_utf8_stdio()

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
    "community": "🟣 社区反馈",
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


BJ_TZ = dt.timezone(dt.timedelta(hours=8))


def local_today_str() -> str:
    return dt.datetime.now(BJ_TZ).strftime("%Y-%m-%d")


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def extract_edition_date(edition_id: str) -> str:
    m = re.match(r"^(\d{4}-\d{2}-\d{2})", (edition_id or "").strip())
    if m:
        try:
            return dt.date.fromisoformat(m.group(1)).isoformat()
        except ValueError:
            pass
    return local_today_str()


def parse_user_since(raw: str | None) -> dt.datetime | None:
    """解析用户传入的 --since 起点：含显式时区按原时区转 UTC，无时区按北京时间 (UTC+8) 理解。"""
    s = (raw or "").strip()
    if not s:
        return None
    if re.search(r"(?:[Zz]|[+-]\d{2}:?\d{2})$", s):
        return parse_datetime(s)
    norm = s.replace("T", " ").replace("/", "-")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            naive = dt.datetime.strptime(norm, fmt)
            return naive.replace(tzinfo=BJ_TZ).astimezone(dt.timezone.utc)
        except ValueError:
            continue
    return parse_datetime(s)


def format_bj_time(raw: dt.datetime | str | None, with_seconds: bool = True) -> str:
    parsed = raw if isinstance(raw, dt.datetime) else parse_datetime(raw)
    if parsed is None:
        return ""
    fmt = "%Y-%m-%d %H:%M:%S" if with_seconds else "%Y-%m-%d %H:%M"
    return parsed.astimezone(BJ_TZ).strftime(fmt)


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


def http_get_conditional(
    opener: urllib.request.OpenerDirector,
    url: str,
    timeout: int,
    user_agent: str,
    accept: str = "*/*",
    retries: int = 2,
    etag: str = "",
    last_modified: str = "",
) -> tuple[int, dict[str, str], bytes]:
    last_err: Exception | None = None
    headers = {
        "User-Agent": user_agent,
        "Accept": accept,
        "Accept-Encoding": "gzip",
        "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8",
        "Connection": "close",
    }
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified

    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers=headers)
        try:
            with opener.open(req, timeout=timeout) as resp:
                data = resp.read()
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                encoding = (resp_headers.get("content-encoding") or "").lower()
                if "gzip" in encoding and data[:2] == b"\x1f\x8b":
                    data = gzip.decompress(data)
                return int(getattr(resp, "status", 200)), resp_headers, data
        except urllib.error.HTTPError as exc:
            if exc.code == 304:
                resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
                return 304, resp_headers, b""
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


def http_get(
    opener: urllib.request.OpenerDirector,
    url: str,
    timeout: int,
    user_agent: str,
    accept: str = "*/*",
    retries: int = 2,
) -> tuple[int, bytes]:
    status, _, data = http_get_conditional(
        opener, url, timeout, user_agent, accept=accept, retries=retries
    )
    return status, data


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


def parse_feed_xml(
    data: bytes,
    source: dict[str, Any],
    since_dt: dt.datetime | None = None,
    stats: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    # 清理 XML 中偶发的非法控制字符
    text = data.decode("utf-8", errors="replace")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
    root = ET.fromstring(text.encode("utf-8"))
    root_name = local_tag(root.tag)
    items: list[dict[str, Any]] = []
    raw_total = 0
    latest_dt: dt.datetime | None = None

    if root_name == "feed":
        entries = [el for el in root if local_tag(el.tag) == "entry"]
        for entry in entries:
            raw_total += 1
            pub_raw = child_text(entry, ("published", "updated", "date"))
            pub_dt = parse_datetime(pub_raw)
            if pub_dt is not None and (latest_dt is None or pub_dt > latest_dt):
                latest_dt = pub_dt
            # 时间窗口前移：对超大 Atom 源（如 Hugging Face）直接跳过旧条目的 HTML 清洗与图片正则扫描
            if since_dt is not None and pub_dt is not None and pub_dt < since_dt:
                continue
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
            raw_total += 1
            pub_raw = child_text(node, ("pubdate", "date", "published", "updated"))
            pub_dt = parse_datetime(pub_raw)
            if pub_dt is not None and (latest_dt is None or pub_dt > latest_dt):
                latest_dt = pub_dt
            # 时间窗口前移：对超大 RSS 源（如 OpenAI News 1,400+ 条）直接跳过旧条目，避免无谓解析
            if since_dt is not None and pub_dt is not None and pub_dt < since_dt:
                continue
            title = clean_html(child_text(node, ("title",)), max_len=240)
            link = child_text(node, ("link", "guid"))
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

    if stats is not None:
        stats["raw_count"] = raw_total
        stats["latest_pub"] = latest_dt.astimezone().strftime("%m-%d") if latest_dt else ""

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
    cache_entry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    opener = build_opener(proxy)
    stype = source.get("type", "rss")
    max_items = int(source.get("max_items", settings.get("max_items_per_source", 0)))
    retries = int(settings.get("retries", 2))
    mode = stype
    cache_update: dict[str, Any] | None = None
    feed_stats: dict[str, Any] = {}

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
                    "cache_update": None,
                }
            req_etag = (cache_entry or {}).get("etag", "") if (cache_entry and cache_entry.get("body_gz")) else ""
            req_lm = (cache_entry or {}).get("last_modified", "") if (cache_entry and cache_entry.get("body_gz")) else ""
            status, resp_headers, raw = http_get_conditional(
                opener,
                url,
                timeout,
                settings["user_agent"],
                accept="application/rss+xml,application/atom+xml,application/xml,text/xml;q=0.9,*/*;q=0.8",
                retries=retries,
                etag=req_etag,
                last_modified=req_lm,
            )
            if status == 304 and cache_entry and cache_entry.get("body_gz"):
                raw = gzip.decompress(cache_entry["body_gz"])
                mode = "rss (304-cached)"
            else:
                new_etag = (resp_headers.get("etag") or "").strip()
                new_lm = (resp_headers.get("last-modified") or "").strip()
                if new_etag or new_lm:
                    cache_update = {
                        "source_id": source["id"],
                        "etag": new_etag,
                        "last_modified": new_lm,
                        "body_gz": gzip.compress(raw, compresslevel=5),
                    }
            raw_items = parse_feed_xml(raw, source, since_dt=since_dt, stats=feed_stats)
        elif stype == "reddit":
            raw_items, mode = fetch_reddit(opener, source, settings, timeout, retries)
        elif stype == "hackernews":
            raw_items, mode = fetch_hackernews(opener, source, settings, timeout, since_dt, retries)
        elif stype == "hf_papers":
            raw_items, mode = fetch_hf_papers(opener, source, settings, timeout, retries)
        else:
            raise ValueError(f"不支持的信源类型: {stype}")

        raw_count = int(feed_stats.get("raw_count", len(raw_items)))
        if feed_stats.get("latest_pub"):
            latest_pub = str(feed_stats["latest_pub"])
        else:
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

        # 按热度或时间排序；max_items <= 0 表示不限制单源条数
        kept.sort(
            key=lambda x: (
                x.get("score") if x.get("score") is not None else -1,
                x.get("published_at") or "",
            ),
            reverse=True,
        )
        if max_items > 0:
            kept = kept[:max_items]
        return {
            "source_id": source["id"],
            "name": source["name"],
            "ok": True,
            "mode": mode,
            "raw_count": raw_count,
            "kept_count": len(kept),
            "latest_pub": latest_pub,
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
            "error": "",
            "items": kept,
            "cache_update": cache_update,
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
        "cache_update": None,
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
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS feed_cache (
            source_id TEXT PRIMARY KEY,
            etag TEXT NOT NULL DEFAULT '',
            last_modified TEXT NOT NULL DEFAULT '',
            body_gz BLOB,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS editions (
            edition_id TEXT PRIMARY KEY,
            edition_date TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'draft',
            since_utc TEXT NOT NULL DEFAULT '',
            until_utc TEXT NOT NULL DEFAULT '',
            auto_watermark_utc TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            committed_at TEXT NOT NULL DEFAULT ''
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_editions_status ON editions(status, edition_date DESC)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS edition_seen (
            edition_id TEXT NOT NULL,
            url_hash TEXT NOT NULL,
            canonical_url TEXT NOT NULL DEFAULT '',
            title_norm TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL DEFAULT '',
            source_id TEXT NOT NULL DEFAULT '',
            seen_at TEXT NOT NULL,
            PRIMARY KEY (edition_id, url_hash)
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_edition_seen_hash ON edition_seen(url_hash)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_edition_seen_title ON edition_seen(title_norm)")

    # 兼容迁移旧版 x_watermarks（无 edition_id 列时自动升级）
    wm_cols = [r[1] for r in conn.execute("PRAGMA table_info(x_watermarks)").fetchall()]
    if wm_cols and "edition_id" not in wm_cols:
        conn.execute("ALTER TABLE x_watermarks RENAME TO _x_watermarks_legacy")
        conn.execute(
            """
            CREATE TABLE x_watermarks (
                list_id TEXT NOT NULL,
                edition_id TEXT NOT NULL,
                source_date TEXT NOT NULL,
                latest_tweet_at TEXT NOT NULL,
                latest_tweet_url TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (list_id, edition_id)
            )
            """
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO x_watermarks (list_id, edition_id, source_date, latest_tweet_at, latest_tweet_url, updated_at)
            SELECT list_id, source_date, source_date, latest_tweet_at, latest_tweet_url, updated_at
            FROM _x_watermarks_legacy
            """
        )
        conn.execute("DROP TABLE _x_watermarks_legacy")
    else:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS x_watermarks (
                list_id TEXT NOT NULL,
                edition_id TEXT NOT NULL,
                source_date TEXT NOT NULL,
                latest_tweet_at TEXT NOT NULL,
                latest_tweet_url TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (list_id, edition_id)
            )
            """
        )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_x_watermarks_list_time "
        "ON x_watermarks(list_id, latest_tweet_at DESC)"
    )

    # 一次性回填迁移：若已有旧 seen_items / x_watermarks 但 editions 为空，平滑迁移为期次结构
    ed_cnt = conn.execute("SELECT COUNT(*) FROM editions").fetchone()[0]
    if ed_cnt == 0:
        legacy_dates: set[str] = set()
        for (d,) in conn.execute("SELECT DISTINCT first_seen_date FROM seen_items").fetchall():
            if d:
                legacy_dates.add(d)
        for (eid,) in conn.execute("SELECT DISTINCT edition_id FROM x_watermarks").fetchall():
            if eid:
                legacy_dates.add(eid)
        if legacy_dates:
            now_utc_iso = utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")
            check_output = db_path.resolve() == DEFAULT_DB.resolve()
            for eid in sorted(legacy_dates):
                edate = extract_edition_date(eid)
                max_wm_row = conn.execute(
                    "SELECT MAX(latest_tweet_at) FROM x_watermarks WHERE edition_id = ?",
                    (eid,),
                ).fetchone()
                wm_iso = normalize_utc_iso(max_wm_row[0]) if max_wm_row and max_wm_row[0] else ""
                is_published = check_output and (OUTPUT_DIR / eid / "article.html").is_file()
                status = "committed" if is_published else "draft"
                committed_at = (wm_iso or now_utc_iso) if is_published else ""
                conn.execute(
                    """
                    INSERT OR IGNORE INTO editions
                    (edition_id, edition_date, status, since_utc, until_utc, auto_watermark_utc, created_at, committed_at)
                    VALUES (?, ?, ?, '', ?, ?, ?, ?)
                    """,
                    (eid, edate, status, wm_iso, wm_iso, now_utc_iso, committed_at),
                )
            conn.execute(
                """
                INSERT OR IGNORE INTO edition_seen
                (edition_id, url_hash, canonical_url, title_norm, title, source_id, seen_at)
                SELECT first_seen_date, url_hash, canonical_url, title_norm, title, source_id, last_seen_date
                FROM seen_items
                """
            )

    conn.commit()
    return conn


def load_feed_cache(db_path: Path) -> dict[str, dict[str, Any]]:
    if not db_path.exists():
        return {}
    conn = init_db(db_path)
    try:
        rows = conn.execute(
            "SELECT source_id, etag, last_modified, body_gz FROM feed_cache"
        ).fetchall()
        return {
            r[0]: {"etag": r[1] or "", "last_modified": r[2] or "", "body_gz": r[3]}
            for r in rows
        }
    finally:
        conn.close()


def normalize_utc_iso(raw: str | None) -> str:
    parsed = parse_datetime(raw)
    if parsed is None:
        return ""
    return parsed.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def upsert_edition_draft(
    db_path: Path,
    edition_id: str,
    since_utc: str = "",
    until_utc: str = "",
    auto_watermark_utc: str = "",
) -> None:
    """记录或更新期次草稿信息（不降低已 committed 期次的状态）。"""
    conn = init_db(db_path)
    now_iso = utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")
    edate = extract_edition_date(edition_id)
    s_norm = normalize_utc_iso(since_utc) if since_utc else ""
    u_norm = normalize_utc_iso(until_utc) if until_utc else ""
    w_norm = normalize_utc_iso(auto_watermark_utc) if auto_watermark_utc else u_norm
    try:
        conn.execute(
            """
            INSERT INTO editions
            (edition_id, edition_date, status, since_utc, until_utc, auto_watermark_utc, created_at, committed_at)
            VALUES (?, ?, 'draft', ?, ?, ?, ?, '')
            ON CONFLICT(edition_id) DO UPDATE SET
                since_utc = CASE WHEN excluded.since_utc != '' THEN excluded.since_utc ELSE editions.since_utc END,
                until_utc = CASE WHEN excluded.until_utc != '' THEN excluded.until_utc ELSE editions.until_utc END,
                auto_watermark_utc = CASE
                    WHEN excluded.auto_watermark_utc != '' AND excluded.auto_watermark_utc >= editions.auto_watermark_utc
                    THEN excluded.auto_watermark_utc
                    ELSE editions.auto_watermark_utc
                END
            """,
            (edition_id, edate, s_norm, u_norm, w_norm, now_iso),
        )
        conn.commit()
    finally:
        conn.close()


def commit_edition(
    db_path: Path,
    edition_id: str,
    auto_watermark_utc: str = "",
) -> dict[str, Any]:
    """将指定期次标记为 committed（已定稿生效），推进往期去重与 X 水位基准线。"""
    conn = init_db(db_path)
    now_iso = utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")
    edate = extract_edition_date(edition_id)
    try:
        row = conn.execute(
            "SELECT since_utc, until_utc, auto_watermark_utc FROM editions WHERE edition_id = ?",
            (edition_id,),
        ).fetchone()
        max_wm = conn.execute(
            "SELECT MAX(latest_tweet_at) FROM x_watermarks WHERE edition_id = ?",
            (edition_id,),
        ).fetchone()
        max_x_iso = normalize_utc_iso(max_wm[0]) if max_wm and max_wm[0] else ""

        existing_until = normalize_utc_iso(row[1]) if row and row[1] else ""
        existing_auto_wm = normalize_utc_iso(row[2]) if row and row[2] else ""
        arg_wm = normalize_utc_iso(auto_watermark_utc) if auto_watermark_utc else ""
        chosen_wm = arg_wm or existing_auto_wm or existing_until or max_x_iso or now_iso

        if row is None:
            conn.execute(
                """
                INSERT INTO editions
                (edition_id, edition_date, status, since_utc, until_utc, auto_watermark_utc, created_at, committed_at)
                VALUES (?, ?, 'committed', '', ?, ?, ?, ?)
                """,
                (edition_id, edate, chosen_wm, chosen_wm, now_iso, now_iso),
            )
        else:
            conn.execute(
                """
                UPDATE editions
                SET status = 'committed',
                    auto_watermark_utc = ?,
                    committed_at = ?
                WHERE edition_id = ?
                """,
                (chosen_wm, now_iso, edition_id),
            )
        conn.commit()
        seen_cnt = conn.execute(
            "SELECT COUNT(*) FROM edition_seen WHERE edition_id = ?", (edition_id,)
        ).fetchone()[0]
        x_cnt = conn.execute(
            "SELECT COUNT(*) FROM x_watermarks WHERE edition_id = ?", (edition_id,)
        ).fetchone()[0]
        return {
            "edition_id": edition_id,
            "edition_date": edate,
            "status": "committed",
            "committed_at": now_iso,
            "auto_watermark_utc": chosen_wm,
            "seen_count": int(seen_cnt),
            "x_watermark_count": int(x_cnt),
        }
    finally:
        conn.close()


def uncommit_edition(db_path: Path, edition_id: str) -> dict[str, Any]:
    """将指定期次撤回为 draft（未定稿），回退去重基准线与 X 水位。"""
    conn = init_db(db_path)
    try:
        cur = conn.execute(
            "UPDATE editions SET status = 'draft', committed_at = '' WHERE edition_id = ?",
            (edition_id,),
        )
        conn.commit()
        return {
            "edition_id": edition_id,
            "found": cur.rowcount > 0,
            "status": "draft" if cur.rowcount > 0 else "not_found",
        }
    finally:
        conn.close()


def list_editions(db_path: Path, limit: int = 15) -> list[dict[str, Any]]:
    if not db_path.exists():
        return []
    conn = init_db(db_path)
    try:
        rows = conn.execute(
            """
            SELECT e.edition_id, e.edition_date, e.status, e.since_utc, e.until_utc,
                   e.auto_watermark_utc, e.created_at, e.committed_at,
                   (SELECT COUNT(*) FROM edition_seen es WHERE es.edition_id = e.edition_id) AS seen_cnt,
                   (SELECT COUNT(*) FROM x_watermarks xw WHERE xw.edition_id = e.edition_id) AS x_cnt
            FROM editions e
            ORDER BY e.edition_date DESC, e.created_at DESC, e.edition_id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [
            {
                "edition_id": r[0],
                "edition_date": r[1],
                "status": r[2],
                "since_utc": r[3],
                "until_utc": r[4],
                "auto_watermark_utc": r[5],
                "created_at": r[6],
                "committed_at": r[7],
                "seen_count": int(r[8]),
                "x_watermark_count": int(r[9]),
            }
            for r in rows
        ]
    finally:
        conn.close()


def print_editions_list(rows: list[dict[str, Any]], as_json: bool = False) -> None:
    if as_json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return
    if not rows:
        print("暂无已记录期次。")
        return
    print("近期期次状态（仅 committed 期次参与往期去重与水位衔接）：")
    print("-" * 96)
    for r in rows:
        badge = "✅ committed" if r["status"] == "committed" else "📝 draft    "
        wm_bj = format_bj_time(r["auto_watermark_utc"], with_seconds=False) or "-"
        since_bj = format_bj_time(r["since_utc"], with_seconds=False) or "-"
        print(
            f"  {r['edition_id']:<14} | {badge} | 起点 {since_bj:<16} | 水位 {wm_bj:<16} "
            f"| 审阅 {r['seen_count']:>3} 条 | X水位 {r['x_watermark_count']} 个"
        )
    print("-" * 96)


def save_x_watermarks(
    db_path: Path,
    edition_id: str,
    lists_meta: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """按 (list_id, edition_id) 持久化本期扫描到的最新非置顶非转推推文时间水位（同期只增不减）。"""
    if not lists_meta:
        return []
    edate = extract_edition_date(edition_id)
    candidates: list[dict[str, str]] = []
    for entry in lists_meta:
        if not isinstance(entry, dict):
            continue
        list_id = str(entry.get("id") or "").strip()
        norm_iso = normalize_utc_iso(entry.get("latest_tweet_at"))
        if not list_id or not norm_iso:
            continue
        candidates.append(
            {
                "list_id": list_id,
                "edition_id": edition_id,
                "source_date": edate,
                "latest_tweet_at": norm_iso,
                "latest_tweet_url": str(entry.get("latest_tweet_url") or "").strip(),
            }
        )
    if not candidates:
        return []

    upsert_edition_draft(db_path, edition_id)
    conn = init_db(db_path)
    now_iso = dt.datetime.now().isoformat(timespec="seconds")
    saved: list[dict[str, Any]] = []
    try:
        for item in candidates:
            existing = conn.execute(
                "SELECT latest_tweet_at FROM x_watermarks WHERE list_id = ? AND edition_id = ?",
                (item["list_id"], item["edition_id"]),
            ).fetchone()
            if existing and existing[0] and existing[0] > item["latest_tweet_at"]:
                continue
            conn.execute(
                """
                INSERT INTO x_watermarks (list_id, edition_id, source_date, latest_tweet_at, latest_tweet_url, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(list_id, edition_id) DO UPDATE SET
                    latest_tweet_at = excluded.latest_tweet_at,
                    latest_tweet_url = CASE
                        WHEN excluded.latest_tweet_url != '' THEN excluded.latest_tweet_url
                        ELSE x_watermarks.latest_tweet_url
                    END,
                    updated_at = excluded.updated_at
                """,
                (
                    item["list_id"],
                    item["edition_id"],
                    item["source_date"],
                    item["latest_tweet_at"],
                    item["latest_tweet_url"],
                    now_iso,
                ),
            )
            saved.append(item)
        conn.commit()
    finally:
        conn.close()
    return saved


def _scan_inbox_fallback_watermarks(
    exclude_edition_id: str,
    target_date: str,
    inbox_dir: Path | None = None,
) -> dict[str, dict[str, str]]:
    """仅在 SQLite 库文件缺失（删库重建）时，兜底扫描早于等于 target_date 的已出稿 inbox/*-x.md。"""
    base_dir = inbox_dir or INBOX_DIR
    if not base_dir.exists():
        return {}
    check_published = inbox_dir is None
    found: dict[str, dict[str, str]] = {}
    ed_re = re.compile(r"^(\d{4}-\d{2}-\d{2}(?:-[A-Za-z0-9_]+)?)-x\.md$", re.IGNORECASE)
    files: list[tuple[str, Path]] = []
    for path in base_dir.glob("*-x.md"):
        m = ed_re.match(path.name)
        if not m:
            continue
        eid = m.group(1)
        if eid == exclude_edition_id:
            continue
        if extract_edition_date(eid) <= target_date:
            if check_published and not (OUTPUT_DIR / eid / "article.html").is_file():
                continue
            files.append((eid, path))
    files.sort(key=lambda x: x[0], reverse=True)

    for eid, path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        cm = re.search(r"<!--\s*x-timing:\s*(\{.*?\})\s*-->", text, re.DOTALL | re.IGNORECASE)
        if not cm:
            continue
        try:
            parsed = json.loads(cm.group(1))
        except Exception:
            continue
        for entry in parsed.get("lists") or []:
            if not isinstance(entry, dict):
                continue
            list_id = str(entry.get("id") or "").strip()
            norm_iso = normalize_utc_iso(entry.get("latest_tweet_at"))
            if not list_id or not norm_iso:
                continue
            prev = found.get(list_id)
            if prev is None or norm_iso > prev["latest_tweet_at"]:
                found[list_id] = {
                    "edition_id": eid,
                    "source_date": extract_edition_date(eid),
                    "latest_tweet_at": norm_iso,
                    "latest_tweet_url": str(entry.get("latest_tweet_url") or "").strip(),
                    "source": "inbox_fallback",
                }
    return found


def _get_edition_status(db_path: Path, edition_id: str) -> str:
    if not db_path.exists():
        return ""
    conn = init_db(db_path)
    try:
        row = conn.execute("SELECT status FROM editions WHERE edition_id = ?", (edition_id,)).fetchone()
        return str(row[0]) if row and row[0] else ""
    finally:
        conn.close()


def _suggest_next_edition_id(conn: sqlite3.Connection | None, target_date: str) -> str:
    """若当日尚无 committed 期次则返回 YYYY-MM-DD，否则返回 YYYY-MM-DD-2 / -3...（复用已有 draft 后缀）。"""
    if conn is None:
        return target_date
    rows = conn.execute(
        "SELECT edition_id, status FROM editions WHERE edition_date = ?",
        (target_date,),
    ).fetchall()
    committed_ids = {r[0] for r in rows if r[1] == "committed"}
    if not committed_ids:
        return target_date
    idx = 2
    while f"{target_date}-{idx}" in committed_ids:
        idx += 1
    return f"{target_date}-{idx}"


def build_fetch_plan(
    db_path: Path,
    watchlist_path: Path,
    target_date: str,
    edition_id: str = "",
    since_override: str = "",
    hours_override: int = 0,
    overlap_buffer_hours: float = 2.0,
    now_utc: dt.datetime | None = None,
    inbox_dir: Path | None = None,
) -> dict[str, Any]:
    """统一计算本期期次 ID、自动信源起点与各 X List 截断水位（供 --plan、--x-cutoff 与默认抓取共用）。

    规则：
      1. 显式传入 --since 或 --hours：自动信源与全部 X List 统一按指定起点截断；
      2. 当日已有 committed 期次（同日加更）：新开 YYYY-MM-DD-2，衔接今天上一期 committed 水位 → 现在；
      3. 昨天刚有 committed 期次（连续日更）：衔接昨天各 List committed 水位 → 现在；
      4. 断更 1 天及以上（上期早于昨天）或首次运行：默认取「前一天全部到现在」（前一天北京时间 00:00:00 → 现在）。
    """
    now = now_utc or utc_now()
    now_utc_iso = now.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    now_bj_str = now.astimezone(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")
    base_date = extract_edition_date(edition_id) if edition_id else extract_edition_date(target_date)
    base_date_obj = dt.date.fromisoformat(base_date)

    lists_cfg: list[dict[str, Any]] = []
    if watchlist_path.exists():
        try:
            wl = json.loads(watchlist_path.read_text(encoding="utf-8"))
            lists_cfg = [x for x in (wl.get("x_lists") or []) if x.get("enabled", True)]
        except Exception:
            lists_cfg = []

    last_committed: dict[str, Any] | None = None
    db_wm: dict[str, dict[str, str]] = {}
    resolved_edition = edition_id.strip()

    if db_path.exists():
        conn = init_db(db_path)
        try:
            if not resolved_edition:
                resolved_edition = _suggest_next_edition_id(conn, base_date)

            lc_row = conn.execute(
                """
                SELECT edition_id, edition_date, auto_watermark_utc, until_utc, committed_at
                FROM editions
                WHERE status = 'committed' AND edition_id != ? AND edition_date <= ?
                ORDER BY COALESCE(NULLIF(auto_watermark_utc, ''), NULLIF(until_utc, ''), NULLIF(committed_at, ''), created_at) DESC,
                         edition_id DESC
                LIMIT 1
                """,
                (resolved_edition, base_date),
            ).fetchone()
            if lc_row:
                lc_wm = normalize_utc_iso(lc_row[2] or lc_row[3] or lc_row[4])
                last_committed = {
                    "edition_id": lc_row[0],
                    "edition_date": lc_row[1],
                    "watermark_utc": lc_wm,
                    "watermark_bj": format_bj_time(lc_wm) if lc_wm else "",
                    "committed_at": normalize_utc_iso(lc_row[4]),
                }
                # 严格取最近一期 committed 自身记录的各 List 水位；若某 List 当期 0 新帖则自动回退到该期整体水位，绝不跨期拉几天前的老水位
                wm_rows = conn.execute(
                    """
                    SELECT list_id, edition_id, source_date, latest_tweet_at, latest_tweet_url
                    FROM x_watermarks
                    WHERE edition_id = ?
                    ORDER BY latest_tweet_at DESC
                    """,
                    (lc_row[0],),
                ).fetchall()
                for lid, weid, sdate, t_at, t_url in wm_rows:
                    norm_iso = normalize_utc_iso(t_at)
                    if not norm_iso:
                        continue
                    db_wm[lid] = {
                        "edition_id": weid,
                        "source_date": sdate,
                        "latest_tweet_at": norm_iso,
                        "latest_tweet_url": t_url or "",
                        "source": "committed_watermark",
                    }
        finally:
            conn.close()
    else:
        if not resolved_edition:
            resolved_edition = base_date

    # 仅在 SQLite 文件不存在（删库重建场景）时，尝试从历史 inbox 兜底恢复；库存在时严格以 editions.status 为唯一真相
    inbox_wm: dict[str, dict[str, str]] = {}
    if not db_path.exists():
        inbox_wm = _scan_inbox_fallback_watermarks(resolved_edition, base_date, inbox_dir=inbox_dir)
        if inbox_wm:
            latest_fb = max(inbox_wm.values(), key=lambda x: x["latest_tweet_at"])
            last_committed = {
                "edition_id": latest_fb["edition_id"],
                "edition_date": latest_fb["source_date"],
                "watermark_utc": latest_fb["latest_tweet_at"],
                "watermark_bj": format_bj_time(latest_fb["latest_tweet_at"]),
                "committed_at": "",
            }
            # 仅保留最新一期 inbox 的各 List 水位，避免混入更早历史期次
            inbox_wm = {
                lid: wm for lid, wm in inbox_wm.items() if wm["edition_id"] == latest_fb["edition_id"]
            }

    # 计算断更天数
    day_gap: int | None = None
    skipped_days = 0
    if last_committed and last_committed.get("edition_date"):
        try:
            prev_date_obj = dt.date.fromisoformat(last_committed["edition_date"])
            day_gap = (base_date_obj - prev_date_obj).days
            skipped_days = max(0, day_gap - 1)
        except ValueError:
            day_gap = None

    # 默认“前一天全部到现在”起点 = 前一天北京时间 00:00:00
    prev_day = base_date_obj - dt.timedelta(days=1)
    prev_day_start_bj = dt.datetime(prev_day.year, prev_day.month, prev_day.day, 0, 0, 0, tzinfo=BJ_TZ)
    prev_day_start_utc = prev_day_start_bj.astimezone(dt.timezone.utc)

    manual_dt: dt.datetime | None = None
    if since_override:
        manual_dt = parse_user_since(since_override)
        if manual_dt is None:
            raise ValueError(f"无法解析 --since 时间：{since_override}（示例：'2026-12-13 00:00' 或 '2026-12-12T16:00:00Z'）")
    elif hours_override and hours_override > 0:
        manual_dt = now - dt.timedelta(hours=hours_override)

    if manual_dt is not None:
        mode = "manual_since" if since_override else "manual_hours"
        mode_label = "手动指定起点" if since_override else f"手动指定近 {hours_override} 小时"
        use_per_list_wm = False
        unified_since_dt = manual_dt
        auto_since_dt = manual_dt
    elif last_committed is not None and day_gap == 0:
        mode = "same_day_update"
        mode_label = "今日加更（衔接今天上一期已发水位）"
        use_per_list_wm = True
        unified_since_dt = parse_datetime(last_committed["watermark_utc"]) or prev_day_start_utc
        auto_since_dt = unified_since_dt - dt.timedelta(hours=overlap_buffer_hours)
    elif last_committed is not None and day_gap == 1:
        mode = "consecutive_daily"
        mode_label = "连续日更（衔接昨天已发水位）"
        use_per_list_wm = True
        unified_since_dt = parse_datetime(last_committed["watermark_utc"]) or prev_day_start_utc
        auto_since_dt = unified_since_dt - dt.timedelta(hours=overlap_buffer_hours)
    elif last_committed is not None and day_gap is not None and day_gap >= 2:
        mode = "gap_reset"
        mode_label = f"断更 {skipped_days} 天恢复（前一天全部到现在）"
        use_per_list_wm = False
        unified_since_dt = prev_day_start_utc
        auto_since_dt = prev_day_start_utc
    else:
        mode = "first_run"
        mode_label = "首次运行（前一天全部到现在）"
        use_per_list_wm = False
        unified_since_dt = prev_day_start_utc
        auto_since_dt = prev_day_start_utc

    list_results: list[dict[str, Any]] = []
    min_list_dt: dt.datetime | None = None
    for cfg_item in lists_cfg:
        lid = str(cfg_item.get("id") or "").strip()
        if not lid:
            continue
        wm_src = db_wm.get(lid) or inbox_wm.get(lid)
        if use_per_list_wm and wm_src:
            cutoff_dt = parse_datetime(wm_src["latest_tweet_at"]) or unified_since_dt
            src_kind = wm_src["source"]
            src_edition = wm_src["edition_id"]
            src_url = wm_src.get("latest_tweet_url", "")
        else:
            cutoff_dt = unified_since_dt
            src_kind = mode
            src_edition = ""
            src_url = ""
        if min_list_dt is None or cutoff_dt < min_list_dt:
            min_list_dt = cutoff_dt
        age_h = round(max(0.0, (now - cutoff_dt).total_seconds() / 3600.0), 2)
        list_results.append(
            {
                "id": lid,
                "name": cfg_item.get("name", lid),
                "url": cfg_item.get("url", ""),
                "cutoff_utc": cutoff_dt.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "cutoff_bj": cutoff_dt.astimezone(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
                "source": src_kind,
                "source_edition": src_edition,
                "latest_tweet_url": src_url,
                "age_hours": age_h,
            }
        )

    # 连续日更/今日加更时，自动信源也确保不晚于最慢那个 List 的水位再减缓冲
    if use_per_list_wm and min_list_dt is not None:
        buffered_min = min_list_dt - dt.timedelta(hours=overlap_buffer_hours)
        if buffered_min < auto_since_dt:
            auto_since_dt = buffered_min

    auto_since_iso = auto_since_dt.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    auto_since_bj = auto_since_dt.astimezone(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")
    display_since_dt = min_list_dt if (use_per_list_wm and min_list_dt is not None) else unified_since_dt
    display_since_bj = display_since_dt.astimezone(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")
    span_hours = round(max(0.0, (now - auto_since_dt).total_seconds() / 3600.0), 2)

    return {
        "edition_id": resolved_edition,
        "edition_date": base_date,
        "mode": mode,
        "mode_label": mode_label,
        "skipped_days": skipped_days,
        "generated_at_utc": now_utc_iso,
        "generated_at_bj": now_bj_str,
        "last_committed": last_committed,
        "display_since_bj": display_since_bj,
        "auto_since_utc": auto_since_iso,
        "auto_since_bj": auto_since_bj,
        "auto_span_hours": span_hours,
        "overlap_buffer_hours": overlap_buffer_hours if use_per_list_wm else 0.0,
        "lists": list_results,
    }


def print_fetch_plan(
    plan: dict[str, Any],
    pending_opts: list[dict[str, Any]] | None = None,
    as_json: bool = False,
) -> None:
    if as_json:
        payload = {**plan, "pending_optimizations": pending_opts or []}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    print(f"【AI Daily 抓取时间规划】建议期次：{plan['edition_id']} ｜ 模式：{plan['mode_label']}")
    print("=" * 92)
    lc = plan.get("last_committed")
    if lc:
        lc_dt = parse_datetime(lc.get("watermark_utc"))
        now_dt = parse_datetime(plan.get("generated_at_utc")) or utc_now()
        gap_h = f"，距今 {(now_dt - lc_dt).total_seconds() / 3600.0:.1f}h" if lc_dt else ""
        print(f"上一期已定稿：{lc['edition_id']}（水位：{lc.get('watermark_bj') or '-'}{gap_h}）")
    else:
        print("上一期已定稿：无（首次运行）")

    buf_note = f"，含 {plan['overlap_buffer_hours']:g}h 缓冲，重叠旧闻自动去重" if plan["overlap_buffer_hours"] else ""
    print(f"建议时间范围：{plan['display_since_bj']} ~ {plan['generated_at_bj']}（北京时间）")
    print(f"全网自动信源：{plan['auto_since_bj']} ~ {plan['generated_at_bj']}（约 {plan['auto_span_hours']:.1f}h{buf_note}）")
    print("-" * 92)
    print("X Lists 独立截断水位（不设条数限制）：")
    for item in plan.get("lists", []):
        src_note = (
            f"衔接上期 {item['source_edition']} 水位（距今 {item['age_hours']:.1f}h）"
            if item.get("source_edition")
            else f"{plan['mode_label']}（距今 {item['age_hours']:.1f}h）"
        )
        print(f"  - {item['id']}（{item['name']}）")
        print(f"    截断：{item['cutoff_utc']}（北京时间 {item['cutoff_bj']}）｜{src_note}")
        if item.get("latest_tweet_url"):
            print(f"    边界帖：{item['latest_tweet_url']}")
    print("-" * 92)
    print(
        "X 早停规则：不设推文条数上限；各 List 连续遇到 3 条【非置顶且非纯转推（原创/引用）】推文的 "
        "datetime <= 对应 cutoff_utc 立即停滚；连续 3 屏空滚无新增推文 ID 防卡死停滚。"
    )
    cmd_hint = f"python scripts/fetch.py --edition {plan['edition_id']} --since \"{plan['auto_since_utc']}\""
    print(f"确认后抓取命令：{cmd_hint}")
    print("=" * 92)
    if pending_opts:
        print_optimization_reminder(pending_opts)


def resolve_x_cutoffs(
    db_path: Path,
    watchlist_path: Path,
    target_date: str,
    default_hours: int = 30,
    stale_hours: float = 72.0,
    now_utc: dt.datetime | None = None,
    inbox_dir: Path | None = None,
    edition_id: str = "",
    since_override: str = "",
    hours_override: int = 0,
) -> dict[str, Any]:
    """兼容接口：内部委托给统一的 build_fetch_plan。"""
    return build_fetch_plan(
        db_path=db_path,
        watchlist_path=watchlist_path,
        target_date=target_date,
        edition_id=edition_id,
        since_override=since_override,
        hours_override=hours_override,
        now_utc=now_utc,
        inbox_dir=inbox_dir,
    )


def print_x_cutoffs(payload: dict[str, Any], as_json: bool = False) -> None:
    print_fetch_plan(payload, pending_opts=None, as_json=as_json)


def save_feed_cache(db_path: Path, updates: list[dict[str, Any]]) -> None:
    if not updates:
        return
    conn = init_db(db_path)
    now_iso = dt.datetime.now().isoformat(timespec="seconds")
    try:
        for upd in updates:
            conn.execute(
                """
                INSERT INTO feed_cache (source_id, etag, last_modified, body_gz, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(source_id) DO UPDATE SET
                    etag = excluded.etag,
                    last_modified = excluded.last_modified,
                    body_gz = excluded.body_gz,
                    updated_at = excluded.updated_at
                """,
                (
                    upd["source_id"],
                    upd.get("etag") or "",
                    upd.get("last_modified") or "",
                    upd.get("body_gz"),
                    now_iso,
                ),
            )
        conn.commit()
    finally:
        conn.close()


def _prune_old_seen(conn: sqlite3.Connection, target_date: str, keep_days: int = 90) -> None:
    try:
        edate = extract_edition_date(target_date)
        cutoff = (dt.date.fromisoformat(edate) - dt.timedelta(days=keep_days)).isoformat()
        conn.execute("DELETE FROM seen_items WHERE last_seen_date < ?", (cutoff,))
        conn.execute(
            "DELETE FROM edition_seen WHERE edition_id IN (SELECT edition_id FROM editions WHERE edition_date < ?)",
            (cutoff,),
        )
    except Exception:
        pass


def filter_and_record_seen(
    items: list[dict[str, Any]],
    target_date: str,
    db_path: Path,
    include_seen: bool,
    dry_run: bool,
    edition_id: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """
    仅过滤已在「其他已定稿 (committed) 期次」中出现过的历史条目。
    - 同一期次内重复运行 fetch.py：100% 幂等，不会吞掉本期素材；
    - 未定稿 (draft) 期次（例如试抓后放弃）：不会过滤后续期次的新闻；
    - 同一天加更（如 2026-12-14-2）：自动过滤上午已 committed 期次（2026-12-14）的条目。
    """
    if not db_path.exists() and dry_run:
        return items, 0

    ed_id = (edition_id or target_date).strip()
    ed_date = extract_edition_date(ed_id)
    now_iso = utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")

    if not dry_run:
        upsert_edition_draft(db_path, ed_id)

    conn = init_db(db_path)
    kept: list[dict[str, Any]] = []
    skipped = 0
    try:
        cur = conn.cursor()
        for it in items:
            committed_row = cur.execute(
                """
                SELECT es.edition_id
                FROM edition_seen es
                JOIN editions e ON e.edition_id = es.edition_id
                WHERE e.status = 'committed' AND e.edition_date <= ? AND es.edition_id != ? AND es.url_hash = ?
                LIMIT 1
                """,
                (ed_date, ed_id, it["url_hash"]),
            ).fetchone()
            if committed_row is None and len(it["title_norm"]) >= 20:
                committed_row = cur.execute(
                    """
                    SELECT es.edition_id
                    FROM edition_seen es
                    JOIN editions e ON e.edition_id = es.edition_id
                    WHERE e.status = 'committed' AND e.edition_date <= ? AND es.edition_id != ? AND es.title_norm = ?
                    LIMIT 1
                    """,
                    (ed_date, ed_id, it["title_norm"]),
                ).fetchone()

            if committed_row is not None and not include_seen:
                skipped += 1
                continue

            it["first_seen_date"] = committed_row[0] if committed_row is not None else ed_id
            kept.append(it)

            if not dry_run:
                cur.execute(
                    """
                    INSERT OR REPLACE INTO edition_seen
                    (edition_id, url_hash, canonical_url, title_norm, title, source_id, seen_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ed_id,
                        it["url_hash"],
                        it["canonical_url"],
                        it["title_norm"],
                        it["title"],
                        it["source_id"],
                        now_iso,
                    ),
                )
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
                        ed_date,
                        ed_date,
                    ),
                )
                cur.execute(
                    "UPDATE seen_items SET last_seen_date = ? WHERE url_hash = ?",
                    (ed_date, it["url_hash"]),
                )
        if not dry_run:
            _prune_old_seen(conn, ed_date)
            conn.commit()
    finally:
        conn.close()
    return kept, skipped


def filter_and_record_seen_inbox(
    inbox_items: list[dict[str, Any]],
    target_date: str,
    db_path: Path,
    include_seen: bool,
    dry_run: bool,
    edition_id: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """仅对自动扫描的 X 汇总（inbox:{edition_id}-x.md）按精确主 URL / Tweet ID 做已定稿期次去重；
    用户手动编写的 inbox/{edition_id}.md 永不自动过滤。
    """
    if not inbox_items or (not db_path.exists() and dry_run):
        return inbox_items, 0

    ed_id = (edition_id or target_date).strip()
    ed_date = extract_edition_date(ed_id)
    auto_x_sid = f"inbox:{ed_id}-x.md"
    now_iso = utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")

    if not dry_run:
        upsert_edition_draft(db_path, ed_id)

    conn = init_db(db_path)
    kept: list[dict[str, Any]] = []
    skipped = 0
    try:
        cur = conn.cursor()
        for it in inbox_items:
            primary_url = (it.get("url") or "").strip()
            if it.get("source_id") != auto_x_sid or not primary_url:
                kept.append(it)
                continue

            tid = extract_tweet_status_id(primary_url)
            dedup_key = f"x_status:{tid}" if tid else url_hash(primary_url)
            committed_row = cur.execute(
                """
                SELECT es.edition_id
                FROM edition_seen es
                JOIN editions e ON e.edition_id = es.edition_id
                WHERE e.status = 'committed' AND e.edition_date <= ? AND es.edition_id != ? AND es.url_hash = ?
                LIMIT 1
                """,
                (ed_date, ed_id, dedup_key),
            ).fetchone()

            if committed_row is not None and not include_seen:
                skipped += 1
                continue

            kept.append(it)
            if not dry_run:
                cur.execute(
                    """
                    INSERT OR REPLACE INTO edition_seen
                    (edition_id, url_hash, canonical_url, title_norm, title, source_id, seen_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ed_id,
                        dedup_key,
                        canonicalize_url(primary_url),
                        normalize_title(it.get("title") or ""),
                        it.get("title") or "",
                        auto_x_sid,
                        now_iso,
                    ),
                )
                cur.execute(
                    """
                    INSERT OR IGNORE INTO seen_items
                    (url_hash, canonical_url, title_norm, title, source_id, first_seen_date, last_seen_date)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        dedup_key,
                        canonicalize_url(primary_url),
                        normalize_title(it.get("title") or ""),
                        it.get("title") or "",
                        auto_x_sid,
                        ed_date,
                        ed_date,
                    ),
                )
                cur.execute(
                    "UPDATE seen_items SET last_seen_date = ? WHERE url_hash = ?",
                    (ed_date, dedup_key),
                )
        if not dry_run:
            conn.commit()
    finally:
        conn.close()
    return kept, skipped


# ---- Inbox ↔ 自动信源 高精度跨源关联去重 ----

CROSS_VENDOR_FAMILIES: dict[str, set[str]] = {
    "openai": {"openai", "chatgpt", "sora", "codex"},
    "anthropic": {"anthropic", "claude"},
    "google": {"google", "gemini", "deepmind", "notebooklm", "veo", "antigravity"},
    "meta": {"meta", "llama", "muse"},
    "xai": {"xai", "grok"},
    "alibaba": {"alibaba", "qwen", "阿里", "通义", "千问"},
    "deepseek": {"deepseek"},
    "minimax": {"minimax", "hailuo", "海螺"},
    "kimi": {"kimi", "moonshot"},
    "mistral": {"mistral"},
    "cohere": {"cohere"},
    "bfl": {"bfl", "black", "forest", "flux"},
    "ideogram": {"ideogram"},
    "nvidia": {"nvidia", "cuda", "英伟达", "黄仁勋"},
    "apple": {"apple", "苹果"},
    "microsoft": {"microsoft", "copilot", "微软"},
    "canva": {"canva"},
    "manus": {"manus"},
    "midjourney": {"midjourney"},
    "perplexity": {"perplexity"},
    "waymo": {"waymo"},
}

CROSS_GENERIC_STOPWORDS = {
    "the", "and", "for", "with", "from", "that", "this", "into", "over", "after",
    "more", "than", "first", "how", "why", "what", "just", "now", "its", "are",
    "was", "has", "have", "will", "can", "not", "but", "you", "your", "our", "all",
    "one", "two", "new", "next", "big", "top", "best", "most", "some", "also",
    "about", "their", "they", "them", "when", "where", "here", "there", "pdf",
    "out", "off", "via", "per", "far", "too", "own", "any", "few", "yet", "who",
    "ai", "llm", "llms", "api", "app", "apps", "pro", "max", "mini", "plus", "live",
    "model", "models", "agent", "agents", "agentic", "open", "source", "code",
    "launch", "launches", "launched", "release", "releases", "released",
    "announce", "announces", "announced", "report", "reports", "reportedly",
    "update", "updates", "updated", "official", "officially", "public", "preview",
    "beta", "version", "feature", "features", "support", "supports", "tool", "tools",
    "system", "systems", "platform", "service", "services", "cloud", "local",
    "desktop", "mobile", "web", "search", "video", "image", "images", "audio",
    "voice", "text", "speech", "chat", "assistant", "safety", "risk", "security",
    "policy", "law", "court", "rules", "rights", "global", "today", "week", "month",
    "year", "2025", "2026", "2027", "data", "users", "people", "world", "company",
    "companies", "research", "researchers", "study", "paper", "using", "based",
    "shows", "says", "said", "gets", "brings", "comes", "takes", "wants", "seeks",
    "startup", "startups", "tech", "moves", "built", "work", "real", "internal",
    "unreleased", "names", "plans", "tells", "raises", "raised", "series", "valuation",
    "million", "billion", "countries", "third", "party", "coding", "language",
    "black", "forest", "labs", "lab", "hugging", "face", "thinking", "machines",
    "openai", "chatgpt", "anthropic", "claude", "google", "gemini", "deepmind",
    "meta", "llama", "xai", "grok", "apple", "microsoft", "nvidia", "alibaba",
    "mistral", "cohere", "manus", "canva", "midjourney", "ideogram", "minimax",
    "kimi", "deepseek", "qwen", "muse", "flux", "perplexity", "waymo", "arena",
    "openrouter", "moonshot", "zhipu", "stepfun", "xiaomi", "tencent", "hunyuan",
    "kling", "vidu", "samsung", "lockheed", "martin", "unsloth", "goodfire",
    "house", "federal", "china", "chinese", "shanghai", "congress", "trump",
}


def _detect_vendors(text: str) -> set[str]:
    low = (text or "").lower()
    ascii_words = set(re.findall(r"[a-z0-9]+", low))
    found: set[str] = set()
    for fam, kws in CROSS_VENDOR_FAMILIES.items():
        for kw in kws:
            if all(ord(c) < 128 for c in kw):
                if kw in ascii_words:
                    found.add(fam)
                    break
            elif kw in low:
                found.add(fam)
                break
    return found


def _extract_distinctive_tokens(text: str) -> set[str]:
    toks = re.findall(r"[A-Za-z][A-Za-z0-9._-]{2,}|[0-9]+(?:\.[0-9]+)?[A-Za-z%]+", text or "")
    out: set[str] = set()
    for t in toks:
        tl = t.lower().strip("._-")
        if len(tl) >= 3 and tl not in CROSS_GENERIC_STOPWORDS:
            out.add(tl)
            if "-" in tl:
                for sub in tl.split("-"):
                    if len(sub) >= 3 and sub not in CROSS_GENERIC_STOPWORDS:
                        out.add(sub)
    return out


def _extract_proper_tokens(text: str) -> set[str]:
    """提取英文原题中首字母大写/全大写的专有名词或产品代号（排除句首常见普通词与厂商泛词）。"""
    toks = re.findall(r"\b[A-Z][A-Za-z0-9._-]{2,}\b", text or "")
    out: set[str] = set()
    for t in toks:
        tl = t.lower().strip("._-")
        if len(tl) >= 3 and tl not in CROSS_GENERIC_STOPWORDS:
            out.add(tl)
    return out


def _extract_product_phrases(text: str) -> set[str]:
    """提取带版本号的产品短语（如 model 7, transcribe 1, homeview 27.3, gpt-6.3, flung 8b）。"""
    phrases: set[str] = set()
    for m in re.finditer(r"\b([A-Za-z]{3,20})[\s-]+(\d+(?:\.\d+)?[A-Za-z]?)\b", text or ""):
        word = m.group(1).lower()
        ver = m.group(2).lower()
        if word in ("more", "than", "over", "under", "about", "after", "since", "into", "from", "with", "for"):
            continue
        phrases.add(f"{word} {ver}")
    return phrases


def _extract_meaningful_numbers(text: str) -> set[str]:
    nums: set[str] = set()
    for raw in re.findall(r"\b\d+(?:,\d{3})*(?:\.\d+)?\b", text or ""):
        clean = raw.replace(",", "")
        if clean in ("2025", "2026", "2027", "2028", "1", "2", "3", "4", "5", "10"):
            continue
        if len(clean) >= 2:
            nums.add(clean)
    return nums


def cross_link_inbox_and_auto(
    inbox_items: list[dict[str, Any]],
    auto_items: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """将自动信源中与 Inbox 明显同一事件的条目合并为 Inbox 的跨源印证，减少 digest 重复并补全官方链接/配图。"""
    if not inbox_items or not auto_items:
        return inbox_items, auto_items, 0

    inbox_index: list[dict[str, Any]] = []
    for inb in inbox_items:
        inb.setdefault("also_seen_on", [])
        inb_urls = {canonicalize_url(u) for u in [inb.get("url") or "", *(inb.get("extra_urls") or [])] if u}
        inb_tids = {
            tid
            for u in [inb.get("url") or "", *(inb.get("extra_urls") or [])]
            for tid in (extract_tweet_status_id(u),)
            if tid
        }
        inb_title = inb.get("title") or ""
        inb_blob = f"{inb_title} {(inb.get('raw_markdown') or '')[:500]}"
        inbox_index.append({
            "item": inb,
            "urls": inb_urls,
            "tids": inb_tids,
            "title_low": inb_title.lower(),
            "blob_low": inb_blob.lower(),
            "vendors": _detect_vendors(inb_blob),
            "title_toks": _extract_distinctive_tokens(inb_title),
            "blob_toks": _extract_distinctive_tokens(inb_blob),
            "phrases": _extract_product_phrases(inb_blob),
            "nums": _extract_meaningful_numbers(inb_blob),
        })

    remaining_auto: list[dict[str, Any]] = []
    absorbed_count = 0

    for auto in auto_items:
        auto_urls = {
            canonicalize_url(u)
            for u in (auto.get("url") or "", auto.get("discussion_url") or "")
            if u
        }
        auto_tids = {
            tid
            for u in (auto.get("url") or "", auto.get("discussion_url") or "")
            for tid in (extract_tweet_status_id(u),)
            if tid
        }
        auto_title = (auto.get("title") or "").strip()
        auto_title_clean = re.sub(r"\s*\[[^\]]+\]\s*$", "", auto_title).strip()
        auto_title_low = auto_title_clean.lower()
        auto_vendors = _detect_vendors(f"{auto_title} {auto.get('source_name', '')}")
        auto_toks = _extract_distinctive_tokens(auto_title_clean)
        auto_proper = _extract_proper_tokens(auto_title_clean)
        auto_phrases = _extract_product_phrases(auto_title_clean)
        auto_nums = _extract_meaningful_numbers(auto_title_clean)

        best_entry: dict[str, Any] | None = None
        best_score = 0.0

        for entry in inbox_index:
            # 1. 精确 URL / Tweet ID 命中（100% 确定）
            if (auto_urls & entry["urls"]) or (auto_tids & entry["tids"]):
                best_entry = entry
                best_score = 100.0
                break

            # 厂商互斥直接跳过（避免跨厂误合并）
            if auto_vendors and entry["vendors"] and not (auto_vendors & entry["vendors"]):
                continue

            score = 0.0
            # 2. 短标题完整命中（如 "Qwen-SVG"、"Gemini Transcribe 1"、"AlphaFold Kinome"）
            if 6 <= len(auto_title_low) <= 36 and re.search(
                rf"(?<![a-z0-9]){re.escape(auto_title_low)}(?![a-z0-9])", entry["title_low"]
            ):
                score = 20.0
            else:
                shared_title_toks = auto_toks & entry["title_toks"]
                shared_blob_toks = auto_toks & entry["blob_toks"]
                shared_proper_title = auto_proper & entry["title_toks"]
                shared_proper_blob = auto_proper & entry["blob_toks"]
                shared_phrases = auto_phrases & entry["phrases"]
                shared_nums = auto_nums & entry["nums"]
                shared_vendors = auto_vendors & entry["vendors"]

                if len(shared_title_toks) >= 2:
                    score = 12.0 + len(shared_title_toks) * 2.0 + len(shared_vendors)
                elif shared_phrases and (shared_vendors or shared_proper_blob):
                    score = 11.0 + len(shared_phrases) * 2.0 + len(shared_proper_blob)
                elif shared_proper_title and shared_vendors:
                    score = 10.0 + len(shared_proper_title) * 2.0 + len(shared_nums)
                elif len(shared_title_toks) >= 1 and len(shared_blob_toks) >= 2 and shared_vendors:
                    score = 9.5 + len(shared_blob_toks) + len(shared_nums)
                elif len(shared_title_toks) >= 1 and shared_nums and shared_vendors:
                    score = 9.5 + len(shared_nums)
                elif len(shared_blob_toks) >= 2 and (shared_nums or shared_proper_blob) and (shared_vendors or not auto_vendors):
                    score = 8.5 + len(shared_blob_toks)

            if score > best_score:
                best_score = score
                best_entry = entry

        if best_entry is not None and best_score >= 8.5:
            inb = best_entry["item"]
            ref = {
                "source_name": auto["source_name"],
                "title": auto["title"],
                "url": auto["url"],
                "discussion_url": auto.get("discussion_url") or auto["url"],
                "score": auto.get("score"),
                "comments": auto.get("comments"),
                "category": auto.get("category", ""),
                "summary": (auto.get("summary") or "").strip(),
            }
            existing_ref_urls = {r.get("discussion_url") or r.get("url") for r in inb["also_seen_on"]}
            if ref["discussion_url"] not in existing_ref_urls:
                inb["also_seen_on"].append(ref)
            # 同步把自动信源的同日跨源讨论也挂过来
            for sub_ref in auto.get("also_seen_on") or []:
                sub_u = sub_ref.get("discussion_url") or sub_ref.get("url") or ""
                if sub_u and sub_u not in existing_ref_urls:
                    inb["also_seen_on"].append(sub_ref)
                    existing_ref_urls.add(sub_u)
            # 补齐非重复原文链接与候选图片供 fetch_media.py 使用（保留 Inbox 原图排在前面）
            extra_urls = list(inb.get("extra_urls") or [])
            if auto.get("url") and auto["url"] != inb.get("url") and auto["url"] not in extra_urls:
                extra_urls.append(auto["url"])
            inb["extra_urls"] = extra_urls
            if auto.get("image_urls"):
                inb["image_urls"] = dedupe_image_urls(
                    list(inb.get("image_urls") or []) + list(auto["image_urls"]),
                    limit=16,
                )
            absorbed_count += 1
        else:
            remaining_auto.append(auto)

    return inbox_items, remaining_auto, absorbed_count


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


def _match_inbox_for_edition(filename: str, edition_id: str) -> bool:
    """精确匹配指定期次的 inbox 文件，避免 YYYY-MM-DD 误吞 YYYY-MM-DD-2-x.md 等同日加更文件。"""
    low = filename.lower()
    ed = edition_id.lower()
    if low == "template.md":
        return False
    if low == f"{ed}.md" or low == f"{ed}-x.md":
        return True
    if not low.startswith(f"{ed}-") or not low.endswith(".md"):
        return False
    rest = low[len(ed) + 1 : -3]
    # 当 edition_id 为纯日期 YYYY-MM-DD 时，排除带同日加更后缀的文件（如 -2, -2-x, -pm, -extra）
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", ed):
        if re.match(r"^(?:\d+|pm|eve|extra|night)(?:-|$)", rest):
            return False
    return True


def parse_inbox_files(edition_id: str, inbox_dir: Path | None = None) -> list[dict[str, Any]]:
    base_dir = inbox_dir or INBOX_DIR
    if not base_dir.exists():
        return []
    files = sorted(
        p for p in base_dir.glob(f"{edition_id}*.md")
        if p.is_file() and _match_inbox_for_edition(p.name, edition_id)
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
    skipped_seen_inbox: int = 0,
    absorbed_into_inbox: int = 0,
    since_utc: str = "",
    until_utc: str = "",
) -> str:
    ok_count = sum(1 for r in reports if r["ok"])
    fail_reports = [r for r in reports if not r["ok"]]
    pending_rounds = pending_optimizations or []
    pending_total = sum(len(r["items"]) for r in pending_rounds)
    inbox_skip_hint = f"（已去重往期 X 旧帖 {skipped_seen_inbox} 条）" if skipped_seen_inbox else ""
    absorbed_hint = f"，另合并入 Inbox 同题印证 {absorbed_into_inbox} 条" if absorbed_into_inbox else ""
    if since_utc:
        s_bj = format_bj_time(since_utc, with_seconds=False)
        u_bj = format_bj_time(until_utc or utc_now(), with_seconds=False)
        window_line = f"- 时间范围：{s_bj} ~ {u_bj}（北京时间）"
    else:
        window_line = f"- 时间窗口：最近 {hours} 小时"

    lines: list[str] = [
        f"# AI Daily 原始素材简报 — {target_date}",
        "",
        f"- 生成时间：{dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        window_line,
        f"- X / 手动线索：**{len(inbox_items)}** 条{inbox_skip_hint}",
        f"- 自动抓取新增：**{len(items)}** 条（已自动过滤往期已定稿旧闻 {skipped_seen} 条{absorbed_hint}）",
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
                raw_md = (it.get("raw_markdown") or "").strip()
                has_src_line = bool(
                    re.search(r"(?im)^[ \t>*-]*\*{0,2}(?:来源|source)\*{0,2}[：:]", raw_md)
                )
                has_url_in_raw = bool(it.get("url") and it["url"] in raw_md)
                lines.append(f"### {idx}. {badge} {it['title']}")
                if not has_src_line:
                    lines.append(f"- **来源**：{it['source_name']}（文件：`{it['source_id']}`）")
                if it.get("url") and not has_url_in_raw:
                    lines.append(f"- **链接**：{it['url']}")
                if raw_md:
                    lines.append(raw_md)
                if it.get("also_seen_on"):
                    cross_parts: list[str] = []
                    extra_summaries: list[str] = []
                    for ref in it["also_seen_on"]:
                        stat = ""
                        if ref.get("score") is not None:
                            stat += f" 👍{ref['score']}"
                        if ref.get("comments") is not None:
                            stat += f" 💬{ref['comments']}"
                        label = f"{ref.get('source_name', '跨源')}{stat}"
                        target_u = ref.get("discussion_url") or ref.get("url") or ""
                        if target_u:
                            cross_parts.append(f"[{label}]({target_u})")
                        else:
                            cross_parts.append(label)
                        if ref.get("url") and ref["url"] != target_u:
                            cross_parts.append(f"[原文]({ref['url']})")
                        ref_sum = (ref.get("summary") or "").strip()
                        if ref_sum:
                            extra_summaries.append(f"  - *{ref.get('source_name', '跨源')} 补充*：{ref_sum}")
                    lines.append(f"- **跨源同题印证**：{' | '.join(cross_parts)}")
                    lines.extend(extra_summaries)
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
        wm_parts = [
            f"`{lst.get('id')}` → `{normalize_utc_iso(lst.get('latest_tweet_at'))}`"
            for lst in (xs.get("lists") or [])
            if isinstance(lst, dict) and lst.get("id") and normalize_utc_iso(lst.get("latest_tweet_at"))
        ]
        if wm_parts:
            lines.append(f"- **X 各 List 最新水位（供下期截断）**：{' ｜ '.join(wm_parts)}")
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
    parser = argparse.ArgumentParser(description="AI Daily 零依赖信源抓取与期次去重工具")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="信源配置文件路径")
    parser.add_argument("--watchlist", type=Path, default=DEFAULT_WATCHLIST, help="X 账号与优化日志配置文件路径")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="SQLite 去重库路径")
    parser.add_argument("--timing-log", type=Path, default=DEFAULT_TIMING_LOG, help="各信源耗时历史 JSONL 日志路径")
    parser.add_argument("--x-seconds", type=float, default=None, help="手动传入本次 X List 浏览器扫描耗时（秒）")
    parser.add_argument("--date", default=local_today_str(), help="目标日期 YYYY-MM-DD（默认今天）")
    parser.add_argument("--edition", default="", help="期次 ID（默认同 --date；同日加更可用 YYYY-MM-DD-2）")
    parser.add_argument("--since", default="", help="显式指定抓取起点（支持北京时间 '2026-12-13 00:00' 或 UTC ISO）")
    parser.add_argument("--hours", type=int, default=0, help="手动指定抓取最近多少小时（优先级低于 --since）")
    parser.add_argument("--proxy", default=None, help="HTTP/HTTPS 代理（优先级最高，传 none 显式直连）")
    parser.add_argument("--no-proxy", action="store_true", help="强制禁用代理直连")
    parser.add_argument("--no-cache", action="store_true", help="禁用 RSS HTTP ETag/Last-Modified 条件缓存")
    parser.add_argument("--timeout", type=int, default=0, help="单个请求超时秒数（默认读配置）")
    parser.add_argument("--only", default="", help="仅抓取指定 source id，逗号分隔")
    parser.add_argument("--check", action="store_true", help="体检所有启用信源的连通性，不写文件与去重库")
    parser.add_argument("--plan", action="store_true", help="抓前时间范围规划（零网络，自动给出期次、起止时间与各 X List 水位供确认）")
    parser.add_argument("--x-cutoff", action="store_true", help="（兼容别名，同 --plan）输出各 X List 本次扫描的精确时间截断水位")
    parser.add_argument("--commit", action="store_true", help="将指定期次（--edition / --date）标记为已定稿 committed")
    parser.add_argument("--uncommit", action="store_true", help="将指定期次撤回为草稿 draft（不参与往期去重与水位衔接）")
    parser.add_argument("--list-editions", action="store_true", help="列出近期期次状态（draft / committed）")
    parser.add_argument("--json", action="store_true", help="配合 --plan / --x-cutoff / --list-editions 输出 JSON")
    parser.add_argument("--init-inbox", action="store_true", help="创建本期 inbox/{edition_id}.md 模板")
    parser.add_argument("--only-inbox", action="store_true", help="跳过网络请求，仅合并已有 raw.json 与最新 inbox")
    parser.add_argument("--include-seen", action="store_true", help="包含往期已定稿看过的条目（临时关闭跨期过滤）")
    parser.add_argument("--dry-run", action="store_true", help="演习模式：执行抓取与统计，但不写入输出和去重库")
    args = parser.parse_args()

    edition_id = (args.edition or args.date).strip()

    if args.init_inbox:
        init_inbox_file(edition_id)
        return 0

    if args.list_editions:
        print_editions_list(list_editions(args.db), as_json=args.json)
        return 0

    if args.commit:
        info = commit_edition(args.db, edition_id)
        print(
            f"已定稿提交期次：{info['edition_id']}（状态：{info['status']}｜水位：{format_bj_time(info['auto_watermark_utc'])}"
            f"｜审阅去重 {info['seen_count']} 条｜X 水位 {info['x_watermark_count']} 个）"
        )
        return 0

    if args.uncommit:
        info = uncommit_edition(args.db, edition_id)
        if info["found"]:
            print(f"已撤回期次定稿状态：{info['edition_id']} → draft（不再参与往期去重与水位衔接）")
        else:
            print(f"未找到期次记录：{info['edition_id']}")
        return 0

    if not args.config.exists():
        print(f"错误：找不到配置文件 {args.config}", file=sys.stderr)
        return 1

    cfg = json.loads(args.config.read_text(encoding="utf-8"))
    settings = load_merged_settings(args.config)
    pending_opts = load_pending_optimizations(args.watchlist)

    if args.plan or args.x_cutoff:
        try:
            plan = build_fetch_plan(
                db_path=args.db,
                watchlist_path=args.watchlist,
                target_date=args.date,
                edition_id=args.edition,
                since_override=args.since,
                hours_override=args.hours,
            )
        except ValueError as exc:
            print(f"错误：{exc}", file=sys.stderr)
            return 1
        print_fetch_plan(plan, pending_opts=pending_opts if args.plan else None, as_json=args.json)
        return 0

    timeout = args.timeout or int(settings.get("timeout_seconds", 25))
    proxy = resolve_proxy(
        cli_proxy=args.proxy,
        settings=settings,
        config_path=args.config,
        no_proxy=args.no_proxy,
    )
    max_workers = int(settings.get("max_workers", 6))
    kw_match = compile_keyword_matcher(settings.get("ai_keywords", []))

    only_ids = {s.strip() for s in args.only.split(",") if s.strip()}
    sources = [
        s for s in cfg.get("sources", [])
        if s.get("enabled", True) and (not only_ids or s.get("id") in only_ids)
    ]

    out_dir = OUTPUT_DIR / edition_id
    raw_path = out_dir / "raw.json"
    digest_path = out_dir / "digest.md"

    # 防误覆写已定稿期次：若未显式传 --edition，且默认日期期次已经 committed，拒绝静默覆盖并给出建议加更 ID
    if not args.edition and not args.check and not args.dry_run and _get_edition_status(args.db, edition_id) == "committed":
        conn_chk = init_db(args.db)
        try:
            next_ed = _suggest_next_edition_id(conn_chk, extract_edition_date(edition_id))
        finally:
            conn_chk.close()
        extra_flag = " --only-inbox" if args.only_inbox else ""
        print(
            f"错误：期次 {edition_id} 已定稿（committed），为防覆写已发早报已中止执行。\n"
            f"  - 若需今日加更，请改用：python scripts/fetch.py --edition {next_ed}{extra_flag}\n"
            f"  - 若确需重跑并覆写 {edition_id}，请显式传入：--edition {edition_id}{extra_flag}",
            file=sys.stderr,
        )
        return 1

    if args.only_inbox:
        prev_items: list[dict[str, Any]] = []
        prev_reports: list[dict[str, Any]] = []
        prev_wall_ms: int | None = None
        skipped_seen = 0
        prev_hours = args.hours or int(settings.get("default_hours", 30))
        prev_since_utc = ""
        prev_until_utc = ""
        if raw_path.exists():
            prev = json.loads(raw_path.read_text(encoding="utf-8"))
            # 优先从 auto_items_all 恢复未吸收前的全量自动条目，保证重复跑 --only-inbox 幂等
            prev_items = prev.get("auto_items_all") or prev.get("items", [])
            prev_reports = prev.get("reports", [])
            prev_wall_ms = (prev.get("timings") or {}).get("auto_wall_ms")
            skipped_seen = int(prev.get("skipped_seen", 0))
            prev_hours = int(prev.get("hours") or prev_hours)
            prev_since_utc = str(prev.get("since_utc") or "")
            prev_until_utc = str(prev.get("until_utc") or "")
        raw_inbox_items = parse_inbox_files(edition_id)
        inbox_items, skipped_seen_inbox = filter_and_record_seen_inbox(
            raw_inbox_items,
            target_date=extract_edition_date(edition_id),
            db_path=args.db,
            include_seen=args.include_seen,
            dry_run=args.dry_run,
            edition_id=edition_id,
        )
        inbox_items, remaining_auto, absorbed_cnt = cross_link_inbox_and_auto(inbox_items, prev_items)
        x_timing = extract_x_timing(edition_id, args.x_seconds, inbox_items)
        timing_rec = build_timing_record(
            edition_id, "only_inbox", prev_hours, max_workers, proxy, prev_wall_ms, prev_reports, x_timing
        )
        digest_md = build_digest_markdown(
            edition_id,
            prev_hours,
            inbox_items,
            remaining_auto,
            prev_reports,
            skipped_seen,
            pending_opts,
            timing_rec,
            skipped_seen_inbox=skipped_seen_inbox,
            absorbed_into_inbox=absorbed_cnt,
            since_utc=prev_since_utc,
            until_utc=prev_until_utc,
        )
        if not args.dry_run:
            out_dir.mkdir(parents=True, exist_ok=True)
            raw_payload = {
                "date": extract_edition_date(edition_id),
                "edition_id": edition_id,
                "generated_at": dt.datetime.now().isoformat(),
                "hours": prev_hours,
                "since_utc": prev_since_utc,
                "until_utc": prev_until_utc,
                "skipped_seen": skipped_seen,
                "skipped_seen_inbox": skipped_seen_inbox,
                "absorbed_into_inbox": absorbed_cnt,
                "pending_optimizations": pending_opts,
                "timings": timing_rec,
                "inbox_items": inbox_items,
                "items": remaining_auto,
                "auto_items_all": prev_items,
                "reports": prev_reports,
            }
            raw_path.write_text(json.dumps(raw_payload, ensure_ascii=False, indent=2), encoding="utf-8")
            digest_path.write_text(digest_md, encoding="utf-8")
            append_timing_log(args.timing_log, timing_rec)
            saved_wm = save_x_watermarks(args.db, edition_id, x_timing.get("lists", []))
            wm_hint = f"｜已更新 X 水位：{len(saved_wm)} 个 List（待定稿生效）" if saved_wm else ""
            print(
                f"已更新合并简报：{digest_path}（期次：{edition_id}｜Inbox {len(inbox_items)} 条"
                + (f"，过滤往期 X 旧帖 {skipped_seen_inbox} 条" if skipped_seen_inbox else "")
                + f"；独立自动抓取 {len(remaining_auto)} 条"
                + (f"，另有 {absorbed_cnt} 条已归并入 Inbox 同题印证" if absorbed_cnt else "")
                + f"）\n耗时已记录至：{args.timing_log}（X：{format_duration(x_timing['elapsed_ms'])}{wm_hint}）"
            )
        else:
            print(
                f"[dry-run] 期次 {edition_id}：Inbox {len(inbox_items)} 条 + 独立自动抓取 {len(remaining_auto)} 条"
                f"（归并入 Inbox {absorbed_cnt} 条，跳过往期 X {skipped_seen_inbox} 条）"
            )
        print_optimization_reminder(pending_opts)
        return 0

    # 动态确定抓取起止时间（--since > --hours > --plan 自动计算）
    now_dt = utc_now()
    try:
        fetch_plan = build_fetch_plan(
            db_path=args.db,
            watchlist_path=args.watchlist,
            target_date=args.date,
            edition_id=edition_id,
            since_override=args.since,
            hours_override=args.hours,
            now_utc=now_dt,
        )
    except ValueError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1

    since_dt = parse_datetime(fetch_plan["auto_since_utc"]) or (now_dt - dt.timedelta(hours=30))
    since_utc_iso = since_dt.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    until_utc_iso = now_dt.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    hours = max(1, int(round((now_dt - since_dt).total_seconds() / 3600.0)))

    feed_cache = {} if (args.no_cache or args.check) else load_feed_cache(args.db)
    print(
        f"开始抓取 {len(sources)} 个信源（期次：{edition_id}｜范围：{format_bj_time(since_dt, with_seconds=False)}"
        f" ~ {format_bj_time(now_dt, with_seconds=False)}，约 {hours}h"
        + (f"，代理：{proxy}" if proxy else "")
        + "）..."
    )

    t_wall = time.monotonic()
    reports: list[dict[str, Any]] = []
    all_items: list[dict[str, Any]] = []
    cache_updates: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        future_map = {
            pool.submit(
                fetch_one_source,
                src,
                settings,
                proxy,
                timeout,
                since_dt,
                kw_match,
                feed_cache.get(src["id"]),
            ): src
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
            reports.append({k: v for k, v in res.items() if k not in ("items", "cache_update")})
            if res["ok"]:
                all_items.extend(res["items"])
                if res.get("cache_update"):
                    cache_updates.append(res["cache_update"])

    wall_ms = int((time.monotonic() - t_wall) * 1000)
    reports.sort(key=lambda r: (not r["ok"], r["source_id"]))

    if args.check:
        ok_n = sum(1 for r in reports if r["ok"])
        print(f"\n体检完成：{ok_n}/{len(reports)} 个信源可用（并发总耗时 {format_duration(wall_ms)}）。")
        if not args.dry_run:
            x_timing = extract_x_timing(edition_id, args.x_seconds, [])
            timing_rec = build_timing_record(
                edition_id, "check", hours, max_workers, proxy, wall_ms, reports, x_timing
            )
            append_timing_log(args.timing_log, timing_rec)
            print(f"耗时已记录至：{args.timing_log}")
        print_optimization_reminder(pending_opts)
        return 0 if ok_n > 0 else 2

    if not args.dry_run and not args.no_cache and cache_updates:
        save_feed_cache(args.db, cache_updates)

    if not args.dry_run:
        upsert_edition_draft(
            args.db,
            edition_id,
            since_utc=since_utc_iso,
            until_utc=until_utc_iso,
            auto_watermark_utc=until_utc_iso,
        )

    merged_items = merge_same_day_duplicates(all_items)
    fresh_items, skipped_seen = filter_and_record_seen(
        merged_items,
        target_date=extract_edition_date(edition_id),
        db_path=args.db,
        include_seen=args.include_seen,
        dry_run=args.dry_run,
        edition_id=edition_id,
    )
    raw_inbox_items = parse_inbox_files(edition_id)
    inbox_items, skipped_seen_inbox = filter_and_record_seen_inbox(
        raw_inbox_items,
        target_date=extract_edition_date(edition_id),
        db_path=args.db,
        include_seen=args.include_seen,
        dry_run=args.dry_run,
        edition_id=edition_id,
    )
    inbox_items, remaining_auto, absorbed_cnt = cross_link_inbox_and_auto(inbox_items, fresh_items)
    x_timing = extract_x_timing(edition_id, args.x_seconds, inbox_items)
    timing_rec = build_timing_record(
        edition_id, "fetch", hours, max_workers, proxy, wall_ms, reports, x_timing
    )
    digest_md = build_digest_markdown(
        edition_id,
        hours,
        inbox_items,
        remaining_auto,
        reports,
        skipped_seen,
        pending_opts,
        timing_rec,
        skipped_seen_inbox=skipped_seen_inbox,
        absorbed_into_inbox=absorbed_cnt,
        since_utc=since_utc_iso,
        until_utc=until_utc_iso,
    )

    print(
        f"\n汇总完成（期次：{edition_id} · draft）：原始 {len(all_items)} 条 → 同日聚合 {len(merged_items)} 条 "
        f"→ 过滤往期旧闻 {skipped_seen} 条 → 独立新增 {len(remaining_auto)} 条"
        + (f"（另有 {absorbed_cnt} 条归并入 Inbox 同题印证）" if absorbed_cnt else "")
        + f"；Inbox {len(inbox_items)} 条"
        + (f"（过滤往期 X 旧帖 {skipped_seen_inbox} 条）" if skipped_seen_inbox else "")
        + f"。\n耗时统计：自动信源并发 {format_duration(wall_ms)}（累计 {format_duration(timing_rec['auto_sum_ms'])}）"
        f"｜ X 独立源 {format_duration(x_timing['elapsed_ms'])}。"
    )

    if args.dry_run:
        print("[dry-run] 未写入文件与 SQLite 去重库。")
        print_optimization_reminder(pending_opts)
        return 0

    out_dir.mkdir(parents=True, exist_ok=True)
    raw_payload = {
        "date": extract_edition_date(edition_id),
        "edition_id": edition_id,
        "generated_at": dt.datetime.now().isoformat(),
        "hours": hours,
        "since_utc": since_utc_iso,
        "until_utc": until_utc_iso,
        "skipped_seen": skipped_seen,
        "skipped_seen_inbox": skipped_seen_inbox,
        "absorbed_into_inbox": absorbed_cnt,
        "pending_optimizations": pending_opts,
        "timings": timing_rec,
        "inbox_items": inbox_items,
        "items": remaining_auto,
        "auto_items_all": fresh_items,
        "reports": reports,
    }
    raw_path.write_text(json.dumps(raw_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    digest_path.write_text(digest_md, encoding="utf-8")
    append_timing_log(args.timing_log, timing_rec)
    saved_wm = save_x_watermarks(args.db, edition_id, x_timing.get("lists", []))
    wm_line = f"\n  - X 水位已暂存草稿（{len(saved_wm)} 个 List → {args.db}，渲染成稿后自动定稿生效）" if saved_wm else ""
    print(f"已写入：\n  - {digest_path}\n  - {raw_path}\n  - {args.timing_log}{wm_line}")
    print_optimization_reminder(pending_opts)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
