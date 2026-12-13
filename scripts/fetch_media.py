#!/usr/bin/env python3
"""
AI Daily 配图与截图归档脚本（混合模式 · 按最终成稿顺序编号）。

设计思路：
  1. 抓取阶段零成本记录图片 URL（由 fetch.py 写入 raw.json / inbox/YYYY-MM-DD-x.md）。
  2. 选题确认并写出 article.md 后，按最终成稿 ### 条目顺序（01, 02, ...）生成
     output/YYYY-MM-DD/media_manifest.json。
  3. 批量并发下载原图（推文附图 pbs.twimg.com / RSS 配图 / 公开博客 og:image）到
     output/YYYY-MM-DD/images/，命名为 01-1.jpg、01-2.png ...
  4. 对重点条目（推文卡片 / Arena 榜单等），用内置浏览器截图后通过 --import-shot
     归档为 01-tweet.png、01-arena.png ...，并自动生成 images/INDEX.md 映射表。

合规与安全边界：
  - 遇到已知付费墙、需登录站点、HTTP 401/403/429/451 或反爬/验证码页直接跳过并标记，绝不绕过。
  - SSL 证书校验保持开启（兼容 OpenSSL 3.0 代理 EOF）。

常用命令：
  python scripts/fetch_media.py output/2026-12-09/article.md --init
  python scripts/fetch_media.py output/2026-12-09/article.md --download
  python scripts/fetch_media.py output/2026-12-09/article.md --download --only-highlights
  python scripts/fetch_media.py output/2026-12-09/article.md --download --items 1,2,4
  python scripts/fetch_media.py output/2026-12-09/article.md --import-shot 01 path/to/shot.png --tag tweet
  python scripts/fetch_media.py output/2026-12-09/article.md --rebuild-index
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import gzip
import hashlib
import html
import http.client
import io
import json
import os
import re
import shutil
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

# Optional Pillow for accurate dimensions & --crop support
try:
    from PIL import Image  # type: ignore
except Exception:
    Image = None

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from common import (  # noqa: E402
    ROOT_DIR,
    SKIP_IMAGE_RE,
    build_opener,
    build_ssl_context,
    configure_utf8_stdio,
    dedupe_image_urls as dedupe_urls,
    extract_tweet_status_id,
    host_of,
    load_merged_settings,
    normalize_image_url,
    resolve_proxy,
)

configure_utf8_stdio()

DEFAULT_CONFIG = ROOT_DIR / "config" / "sources.json"
OUTPUT_DIR = ROOT_DIR / "output"

MAX_OG_HTML_BYTES = 262_144       # 仅读取页面前 256 KB 解析 <head> 元标签
MAX_IMAGE_BYTES = 15 * 1024 * 1024  # 单图上限 15 MB
MIN_IMAGE_BYTES = 8 * 1024        # 跳过 < 8 KB 的极小图标/追踪像素
MIN_IMAGE_WIDTH = 200
MIN_IMAGE_HEIGHT = 120

PAYWALL_DOMAINS = {
    "wsj.com", "bloomberg.com", "washingtonpost.com", "nytimes.com",
    "ft.com", "economist.com", "theinformation.com", "reuters.com",
    "barrons.com", "businessinsider.com", "scmp.com", "nikkei.com",
    "wired.com", "newyorker.com",
}

SKIP_OG_DOMAINS = PAYWALL_DOMAINS | {
    "x.com", "twitter.com", "t.co",
    "news.ycombinator.com", "techmeme.com",
    "reddit.com", "old.reddit.com",
}

CHALLENGE_MARKERS = (
    "cf-browser-verification",
    "attention required! | cloudflare",
    "just a moment...",
    "verify you are human",
    "g-recaptcha",
    "hcaptcha",
    "cf-turnstile",
    "please enable js and disable any ad blocker",
    "access denied",
)

GENERIC_STOPWORDS = {
    "the", "and", "for", "with", "from", "that", "this", "into", "over", "after",
    "new", "now", "has", "have", "are", "was", "were", "will", "can", "its",
    "ai", "llm", "api", "app", "pro", "max", "mini", "nano", "model", "models",
    "release", "released", "launch", "launched", "update", "updated", "report",
    "official", "blog", "post", "google", "openai", "anthropic", "meta",
    "claude", "gemini", "chatgpt", "gpt", "com", "https", "http", "www",
    "status", "x", "github", "org", "net", "io",
}

THIRD_PARTY_MEDIA_DOMAINS = {
    "the-decoder.com", "techcrunch.com", "theverge.com", "9to5mac.com",
    "arstechnica.com", "venturebeat.com", "zdnet.com", "cnbc.com",
    "fortune.com", "forbes.com", "theguardian.com", "time.com",
    "engadget.com", "mashable.com", "axios.com", "semafor.com",
    "techmeme.com", "storage.ghost.io",
}

OFFICIAL_SOURCE_DOMAINS = {
    "pbs.twimg.com",
    "openai.com", "blog.google", "deepmind.google", "storage.googleapis.com",
    "lh3.googleusercontent.com", "anthropic.com", "claude.com", "huggingface.co",
    "cdn-uploads.huggingface.co", "github.com", "raw.githubusercontent.com",
    "user-images.githubusercontent.com", "ai.meta.com", "about.fb.com",
    "mistral.ai", "cohere.com", "bfl.ai", "blackforestlabs.ai", "ideogram.ai",
    "deepseek.com", "qwenlm.github.io", "minimax.io", "minimaxi.com",
    "moonshot.cn", "kimi.com", "z.ai", "manus.im", "canva.com", "ollama.com",
    "openrouter.ai", "lmarena.ai", "arena.ai", "x.ai", "apple.com",
    "microsoft.com", "nvidia.com", "midjourney.com",
}

TRACKER_DOMAINS = {
    "testingcatalog.com",
    "simonwillison.net",
}

# 中英实体/主题映射：弥补纯中文成稿标题与英文 RSS 条目之间的模糊匹配断层
BILINGUAL_ALIASES: dict[str, tuple[str, ...]] = {
    "阿里": ("alibaba", "qwen"),
    "通义": ("qwen", "alibaba"),
    "千问": ("qwen",),
    "谷歌": ("google",),
    "苹果": ("apple",),
    "微软": ("microsoft",),
    "英伟达": ("nvidia",),
    "黄仁勋": ("jensen", "huang", "nvidia"),
    "特斯拉": ("tesla",),
    "三星": ("samsung",),
    "腾讯": ("tencent", "hunyuan"),
    "快手": ("kuaishou", "kling"),
    "字节": ("bytedance",),
    "小米": ("xiaomi", "mimo"),
    "智谱": ("zhipu", "glm"),
    "英国": ("uk", "britain", "british"),
    "上诉法院": ("court", "appeal", "ruling", "rules"),
    "法院": ("court", "ruling", "rules"),
    "版权": ("copyright", "copyrighted", "infringing"),
    "侵权": ("infringing", "copyright"),
    "众议院": ("house", "bill", "bills", "congress"),
    "国会": ("congress", "house", "senate"),
    "法案": ("bill", "bills", "act"),
    "监管": ("oversight", "regulation"),
    "开源权重": ("open-weight", "weights"),
    "瑞士再保险": ("swiss",),
    "智能眼镜": ("glasses", "eyewear"),
    "机器人": ("robotics", "robot"),
    "大脑": ("brain",),
    "语音": ("voice", "speech", "transcribe", "audio"),
    "视频": ("video",),
    "扩散": ("diffusion",),
    "网络安全": ("cyber", "cybersecurity", "security"),
    "超级智能": ("superintelligence",),
    "风险报告": ("risk", "report"),
    "更新日志": ("changelog",),
}

ITEM_HINT_KEY_RE = re.compile(
    r"(?i)\b(src|url|page|tweet|x|img|images?|media|highlight)\s*:\s*"
)

DOT_PREFIX_RE = re.compile(r"^([🟢🟡🟠🟣💬])\s*(?:[^\s：:]+[：:]\s*)?")


def resolve_article_path(target: str) -> Path:
    p = Path(target)
    if p.is_file():
        return p.resolve()
    if p.is_dir():
        cand = p / "article.md"
        if cand.is_file():
            return cand.resolve()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:-[A-Za-z0-9_]+)?", target.strip()):
        cand = OUTPUT_DIR / target.strip() / "article.md"
        if cand.is_file():
            return cand.resolve()
    return p.resolve()


def infer_date_from_path(article_path: Path) -> str:
    for part in reversed(article_path.parts):
        m = re.search(r"(\d{4}-\d{2}-\d{2})", part)
        if m:
            return m.group(1)
    return dt.date.today().isoformat()


def load_network_settings(
    config_path: Path,
    cli_proxy: str | None,
    cli_timeout: int | None = None,
    cli_retries: int | None = None,
    no_proxy: bool = False,
) -> tuple[str, int, str, int]:
    timeout = 20
    ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    retries = 2
    st = load_merged_settings(config_path)
    if st.get("timeout_seconds"):
        try:
            timeout = max(5, int(st["timeout_seconds"]))
        except Exception:
            pass
    if st.get("retries") is not None:
        try:
            retries = max(0, int(st["retries"]))
        except Exception:
            pass
    if cli_timeout is not None and cli_timeout > 0:
        timeout = int(cli_timeout)
    if cli_retries is not None and cli_retries >= 0:
        retries = int(cli_retries)
    proxy = resolve_proxy(
        cli_proxy=cli_proxy,
        settings=st,
        config_path=config_path,
        no_proxy=no_proxy,
    )
    return proxy, timeout, ua, retries


def domain_in(host: str, domain_set: set[str]) -> bool:
    if not host:
        return False
    return any(host == d or host.endswith("." + d) for d in domain_set)


def strip_comment_blocks(md_text: str) -> str:
    text = re.sub(
        r"<!--\s*wechat-meta-start\s*-->.*?<!--\s*wechat-meta-end\s*-->",
        "",
        md_text,
        flags=re.DOTALL | re.IGNORECASE,
    )
    text = re.sub(
        r"<!--\s*wechat-post-start\s*-->.*?<!--\s*wechat-post-end\s*-->",
        "",
        text,
        flags=re.DOTALL | re.IGNORECASE,
    )
    return text


def extract_ascii_tokens(text: str) -> set[str]:
    toks = re.findall(r"[A-Za-z][A-Za-z0-9._-]{1,}|[0-9]+(?:\.[0-9]+)+", text or "")
    out: set[str] = set()
    for t in toks:
        tl = t.lower().strip("._-")
        if len(tl) >= 2 and tl not in GENERIC_STOPWORDS:
            out.add(tl)
    return out


def extract_cjk_ngrams(text: str, n: int = 2) -> set[str]:
    chunks = re.findall(r"[\u4e00-\u9fff]+", text or "")
    grams: set[str] = set()
    for ch in chunks:
        if len(ch) < n:
            continue
        for i in range(len(ch) - n + 1):
            grams.add(ch[i : i + n])
    return grams


def extract_handles(text: str) -> set[str]:
    return {h.lower() for h in re.findall(r"@[A-Za-z0-9_]{2,30}", text or "")}


def url_priority_tier(url: str) -> int:
    """按 SKILL.md 图片来源优先级分档：1 官方/一手推文图 > 2 追踪源/常规开放站点 > 3 第三方垂直媒体兜底 > 4 付费墙。"""
    h = host_of(url)
    if not h:
        return 4
    if h == "pbs.twimg.com" or domain_in(h, OFFICIAL_SOURCE_DOMAINS):
        return 1
    if domain_in(h, TRACKER_DOMAINS):
        return 2
    if domain_in(h, THIRD_PARTY_MEDIA_DOMAINS):
        return 3
    if domain_in(h, PAYWALL_DOMAINS):
        return 4
    return 2


def sort_urls_by_priority(urls: list[str], limit: int = 8) -> list[str]:
    deduped = dedupe_urls(urls, limit=max(limit * 2, 12))
    ordered = sorted(enumerate(deduped), key=lambda pair: (url_priority_tier(pair[1]), pair[0]))
    return [u for _, u in ordered][:limit]


def extract_bilingual_tokens(text: str) -> set[str]:
    out: set[str] = set()
    if not text:
        return out
    for cn_key, en_vals in BILINGUAL_ALIASES.items():
        if cn_key in text:
            out.update(en_vals)
    return out


def parse_item_comment_hints(comment_line: str) -> dict[str, Any]:
    """解析成稿 ### 下方的隐形 HTML 注释来源锚点，如：
    <!-- src: https://... | tweet: https://x.com/... | img: https://... | media: highlight -->
    """
    m_wrap = re.match(r"^<!--(.*)-->$", comment_line.strip(), flags=re.DOTALL)
    if not m_wrap:
        return {}
    inner = m_wrap.group(1).strip()
    matches = list(ITEM_HINT_KEY_RE.finditer(inner))
    if not matches:
        return {}

    page_urls: list[str] = []
    tweet_urls: list[str] = []
    image_urls: list[str] = []
    highlight: bool | None = None

    for idx, m in enumerate(matches):
        key = m.group(1).lower()
        val_start = m.end()
        val_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(inner)
        val = inner[val_start:val_end].strip().strip("|;").strip()
        if not val:
            continue

        if key in ("media", "highlight"):
            low = val.lower().split()[0]
            if low in ("highlight", "true", "yes", "1", "on", "star"):
                highlight = True
            elif low in ("skip", "false", "no", "0", "off", "none"):
                highlight = False
            continue

        urls = [u.rstrip(".,;:|") for u in re.findall(r"https?://[^\s,，、|;<>\"']+", val)]
        for u in urls:
            h = host_of(u)
            if key in ("img", "image", "images") or h == "pbs.twimg.com":
                image_urls.append(u)
            elif key in ("tweet", "x") or ((h in ("x.com", "twitter.com") or h.endswith(".x.com")) and "/status/" in u):
                if u not in tweet_urls:
                    tweet_urls.append(u)
            else:
                if u not in page_urls:
                    page_urls.append(u)

    return {
        "page_urls": page_urls,
        "tweet_urls": tweet_urls,
        "image_urls": dedupe_urls(image_urls, limit=8),
        "highlight": highlight,
    }


def clean_heading_title(raw: str) -> tuple[str, str]:
    s = raw.strip()
    dot = ""
    m = re.match(r"^([🟢🟡🟠🟣💬])\s*", s)
    if m:
        dot = m.group(1)
        s = s[m.end() :].strip()
    s = re.sub(r"`([^`]+)`", r"\1", s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"\1", s)
    return dot, s.strip()


def parse_article_items(md_text: str) -> tuple[list[str], list[dict[str, Any]]]:
    """按最终成稿顺序解析所有 ### 条目，同时提取 ## 重点速览 bullet 与隐形来源注释。"""
    cleaned = strip_comment_blocks(md_text).replace("\r\n", "\n").replace("\r", "\n")
    lines = cleaned.split("\n")

    highlights: list[str] = []
    items: list[dict[str, Any]] = []
    current_section = ""
    in_highlights = False
    in_code = False
    cur_item: dict[str, Any] | None = None

    def flush_item() -> None:
        nonlocal cur_item
        if cur_item is not None:
            cur_item["body"] = "\n".join(cur_item.pop("_lines")).strip()
            items.append(cur_item)
            cur_item = None

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        if stripped.startswith("<!--") and stripped.endswith("-->"):
            if cur_item is not None:
                hints = parse_item_comment_hints(stripped)
                if hints:
                    cur_item["hint_page_urls"].extend(hints.get("page_urls") or [])
                    cur_item["hint_tweet_urls"].extend(hints.get("tweet_urls") or [])
                    cur_item["hint_image_urls"].extend(hints.get("image_urls") or [])
                    if hints.get("highlight") is not None:
                        cur_item["hint_highlight"] = hints["highlight"]
            continue
        m2 = re.match(r"^##\s+(.+)$", stripped)
        if m2:
            flush_item()
            current_section = m2.group(1).strip()
            in_highlights = current_section in ("重点速览", "今日重点", "核心速览")
            continue
        if in_highlights:
            mb = re.match(r"^[-*+]\s+(.+)$", stripped)
            if mb:
                highlights.append(mb.group(1).strip())
            continue
        m3 = re.match(r"^###\s+(.+)$", stripped)
        if m3:
            flush_item()
            dot, title = clean_heading_title(m3.group(1))
            cur_item = {
                "section": current_section,
                "dot": dot,
                "title": title,
                "hint_page_urls": [],
                "hint_tweet_urls": [],
                "hint_image_urls": [],
                "hint_highlight": None,
                "_lines": [],
            }
            continue
        if cur_item is not None and stripped:
            cur_item["_lines"].append(stripped)

    flush_item()

    width = 3 if len(items) >= 100 else 2
    for idx, it in enumerate(items, 1):
        it["index"] = idx
        it["code"] = f"{idx:0{width}d}"
        it["highlight"] = False

    # 每条「重点速览」bullet 仅映射得分最高的那 1 条成稿，避免同厂商相近词误标星
    for hl in highlights:
        best_idx = -1
        best_score = 0.0
        for i, it in enumerate(items):
            sc = score_highlight_match(it, hl)
            if sc > best_score:
                best_score = sc
                best_idx = i
        if best_idx >= 0 and best_score >= 4.5:
            items[best_idx]["highlight"] = True

    # 若正文隐形注释显式指定了 media: highlight / skip，优先生效
    for it in items:
        if it.get("hint_highlight") is not None:
            it["highlight"] = bool(it["hint_highlight"])

    return highlights, items


def score_highlight_match(item: dict[str, Any], hl: str) -> float:
    it_text = f"{item['section']} {item['title']}"
    it_ascii = extract_ascii_tokens(it_text)
    it_cjk = extract_cjk_ngrams(it_text, 2)
    hl_plain = re.sub(r"\*\*([^*]+)\*\*", r"\1", hl)
    hl_ascii = extract_ascii_tokens(hl_plain)
    hl_cjk = extract_cjk_ngrams(hl_plain, 2)
    score = 0.0
    sec_low = item["section"].lower()
    if sec_low and sec_low in hl_plain.lower() and sec_low not in ("其它", "社区反馈", "跨厂焦点"):
        score += 2.0
    score += len(it_ascii & hl_ascii) * 3.2
    score += len(it_cjk & hl_cjk) * 1.1
    # 编号/数字匹配（如 3, 1.1, 5 小时, 8K）
    it_nums = set(re.findall(r"\b\d+(?:\.\d+)?\b", it_text))
    hl_nums = set(re.findall(r"\b\d+(?:\.\d+)?\b", hl_plain))
    score += len(it_nums & hl_nums) * 1.5
    return score


def load_raw_candidates(raw_path: Path) -> list[dict[str, Any]]:
    if not raw_path.is_file():
        return []
    try:
        data = json.loads(raw_path.read_text(encoding="utf-8"))
    except Exception:
        return []

    candidates: list[dict[str, Any]] = []
    # 自动抓取条目
    for it in data.get("items") or []:
        url = (it.get("url") or "").strip()
        extra = [r.get("discussion_url", "") for r in (it.get("also_seen_on") or []) if r.get("discussion_url")]
        candidates.append({
            "kind": "auto",
            "title": it.get("title") or "",
            "text": f"{it.get('title', '')} {it.get('summary', '')} {it.get('source_name', '')} {it.get('author', '')}",
            "urls": [u for u in [url, *extra] if u],
            "image_urls": list(it.get("image_urls") or []),
            "source_name": it.get("source_name") or "",
        })
    # Inbox / X List 条目（拆出子条目级别 URL 以防复合块串台）
    inbox_list = data.get("inbox_items") or data.get("inbox") or []
    for it in inbox_list:
        raw_md = it.get("raw_markdown") or ""
        urls = [u for u in [it.get("url") or "", *(it.get("extra_urls") or [])] if u]
        img_urls = list(it.get("image_urls") or [])
        candidates.append({
            "kind": "inbox",
            "title": it.get("title") or "",
            "text": f"{it.get('title', '')} {it.get('source_name', '')} {raw_md[:600]}",
            "urls": urls,
            "image_urls": img_urls,
            "source_name": it.get("source_name") or "",
            "raw_markdown": raw_md,
        })
    return candidates


def lookup_candidates_by_hint_urls(
    hint_page_urls: list[str],
    hint_tweet_urls: list[str],
    hint_image_urls: list[str],
    candidates: list[dict[str, Any]],
) -> dict[str, Any]:
    """根据成稿隐形注释里的精确 URL / 推文 ID 反查 raw.json，直接继承预提取的配图与来源名。"""
    norm_pages = {u.rstrip("/").lower() for u in hint_page_urls if u}
    tweet_ids = {tid for tid in (extract_tweet_status_id(u) for u in hint_tweet_urls) if tid}

    matched_imgs: list[str] = list(hint_image_urls)
    matched_names: list[str] = []
    extra_pages: list[str] = list(hint_page_urls)
    extra_tweets: list[str] = list(hint_tweet_urls)

    for cand in candidates:
        c_urls = cand.get("urls") or []
        hit = False
        for cu in c_urls:
            if cu.rstrip("/").lower() in norm_pages:
                hit = True
                break
            ctid = extract_tweet_status_id(cu)
            if ctid and ctid in tweet_ids:
                hit = True
                break
        if not hit:
            continue
        if cand.get("source_name") and cand["source_name"] not in matched_names:
            matched_names.append(cand["source_name"])
        matched_imgs.extend(cand.get("image_urls") or [])
        for cu in c_urls:
            h = host_of(cu)
            if (h in ("x.com", "twitter.com") or h.endswith(".x.com")) and "/status/" in cu:
                if cu not in extra_tweets:
                    extra_tweets.append(cu)
            elif h == "pbs.twimg.com":
                matched_imgs.append(cu)
            elif h and not domain_in(h, {"news.ycombinator.com", "techmeme.com", "t.co"}):
                if cu not in extra_pages:
                    extra_pages.append(cu)

    sorted_pages = sort_urls_by_priority(extra_pages, limit=4)
    return {
        "page_url": sorted_pages[0] if sorted_pages else "",
        "tweet_url": extra_tweets[0] if extra_tweets else "",
        "image_urls": sort_urls_by_priority(matched_imgs, limit=6),
        "matched_sources": matched_names[:4] or ["article-comment-anchor"],
    }


def match_candidate_sources(item: dict[str, Any], candidates: list[dict[str, Any]]) -> dict[str, Any]:
    """为单条成稿消息从 raw.json 中匹配最佳原文链接、推文链接与候选图片 URL。
    优先级：1. 成稿隐形 HTML 注释精确锚定 > 2. raw.json 中英双语增强匹配，且结果按来源档位排序。
    """
    hint_pages = list(item.get("hint_page_urls") or [])
    hint_tweets = list(item.get("hint_tweet_urls") or [])
    hint_imgs = list(item.get("hint_image_urls") or [])
    if hint_pages or hint_tweets or hint_imgs:
        return lookup_candidates_by_hint_urls(hint_pages, hint_tweets, hint_imgs, candidates)

    if not candidates:
        return {"page_url": "", "tweet_url": "", "image_urls": [], "matched_sources": []}

    title_text = f"{item['section']} {item['title']}"
    full_text = f"{title_text} {item.get('body', '')[:320]}"
    title_ascii = extract_ascii_tokens(title_text) | extract_bilingual_tokens(title_text)
    full_ascii = extract_ascii_tokens(full_text) | extract_bilingual_tokens(full_text)
    title_cjk = extract_cjk_ngrams(title_text, 2)

    # 提取数字特征（如 1800, 265, 500, 1.26, 11 等）
    nums = {n for n in re.findall(r"\b\d+(?:\.\d+)?\b", title_text) if len(n) >= 2}

    scored_auto: list[tuple[float, dict[str, Any]]] = []
    scored_inbox: list[tuple[float, dict[str, Any]]] = []
    for cand in candidates:
        ctext = cand["text"]
        c_ascii = extract_ascii_tokens(ctext)
        c_cjk = extract_cjk_ngrams(ctext, 2)

        score = 0.0
        score += len(title_ascii & c_ascii) * 4.0
        score += len((full_ascii - title_ascii) & c_ascii) * 1.5
        score += len(title_cjk & c_cjk) * 1.1

        c_nums = set(re.findall(r"\b\d+(?:\.\d+)?\b", ctext))
        score += len(nums & c_nums) * 1.5

        sec_low = item["section"].lower()
        if sec_low and sec_low not in ("其它", "社区反馈", "跨厂焦点") and sec_low in ctext.lower():
            score += 1.5

        if cand["kind"] == "auto":
            title_hits = len(title_ascii & c_ascii)
            # 防止仅靠单个共享词（如 "banana"）跨条目误沾同厂商另一篇英文报道
            if title_hits >= 2 and score >= 6.0:
                scored_auto.append((score, cand))
            elif title_hits == 1 and score >= 8.5:
                scored_auto.append((score, cand))
            elif title_hits == 0 and score >= 9.0:
                scored_auto.append((score, cand))
        else:
            if score >= 5.5:
                scored_inbox.append((score, cand))

    scored_auto.sort(key=lambda x: x[0], reverse=True)
    scored_inbox.sort(key=lambda x: x[0], reverse=True)

    # 优先收纳 inbox（一手 X 推文原图）再补充 auto（官博/媒体），避免第三方媒体自绘插画抢占官方推文图首位
    chosen: list[dict[str, Any]] = []
    if scored_inbox:
        best_i = scored_inbox[0][0]
        chosen.extend(c for s, c in scored_inbox[:2] if s >= max(5.5, best_i * 0.72))
    if scored_auto:
        best_a = scored_auto[0][0]
        chosen.extend(c for s, c in scored_auto[:2] if s >= max(5.0, best_a * 0.72))

    if not chosen:
        return {"page_url": "", "tweet_url": "", "image_urls": [], "matched_sources": []}

    page_urls_all: list[str] = []
    tweet_urls: list[str] = []
    img_urls: list[str] = []
    matched_names: list[str] = []

    for c in chosen:
        if c["source_name"] and c["source_name"] not in matched_names:
            matched_names.append(c["source_name"])
        img_urls.extend(c.get("image_urls") or [])
        for u in c.get("urls") or []:
            h = host_of(u)
            if not h:
                continue
            if h in ("x.com", "twitter.com") or h.endswith(".x.com"):
                if "/status/" in u and u not in tweet_urls:
                    tweet_urls.append(u)
            elif h == "pbs.twimg.com":
                img_urls.append(u)
            elif domain_in(h, {"news.ycombinator.com", "techmeme.com", "t.co"}):
                continue
            else:
                if u not in page_urls_all:
                    page_urls_all.append(u)

    sorted_pages = sort_urls_by_priority(page_urls_all, limit=4)
    page_url = sorted_pages[0] if sorted_pages else ""
    tweet_url = tweet_urls[0] if tweet_urls else ""
    return {
        "page_url": page_url,
        "tweet_url": tweet_url,
        "image_urls": sort_urls_by_priority(img_urls, limit=6),
        "matched_sources": matched_names[:4],
    }


def norm_title_key(title: str) -> str:
    s = re.sub(r"[^\w\u4e00-\u9fff]+", "", (title or "").lower())
    return s


def _rename_code_prefix(filename: str, old_code: str, new_code: str) -> str:
    m = re.match(rf"^{re.escape(old_code)}-(.+)$", filename)
    if m:
        return f"{new_code}-{m.group(1)}"
    return filename


def _apply_safe_reindex_renames(images_dir: Path, rename_ops: list[tuple[str, str]]) -> int:
    """两阶段安全重命名：先统一挪到临时名，再落到目标编号，彻底避免 04↔05 或 05→04 连锁覆盖。"""
    valid_ops = [
        (old_name, new_name)
        for old_name, new_name in rename_ops
        if old_name != new_name and (images_dir / old_name).is_file()
    ]
    if not valid_ops:
        return 0

    staged: list[tuple[Path, Path]] = []
    for idx, (old_name, new_name) in enumerate(valid_ops):
        src = images_dir / old_name
        tmp = images_dir / f".__reindex_{idx}_{old_name}"
        src.rename(tmp)
        staged.append((tmp, images_dir / new_name))

    for tmp, dst in staged:
        if dst.exists():
            dst.unlink()
        tmp.rename(dst)
    return len(staged)


def init_manifest(article_path: Path, force: bool = False) -> Path:
    day_dir = article_path.parent
    manifest_path = day_dir / "media_manifest.json"
    raw_path = day_dir / "raw.json"
    images_dir = day_dir / "images"
    date_str = infer_date_from_path(article_path)

    existing_by_title: dict[str, dict[str, Any]] = {}
    existing_by_tweet: dict[str, dict[str, Any]] = {}
    existing_by_page: dict[str, dict[str, Any]] = {}
    if manifest_path.is_file() and not force:
        try:
            old = json.loads(manifest_path.read_text(encoding="utf-8"))
            for old_it in old.get("items") or []:
                key = norm_title_key(old_it.get("title") or "")
                if key:
                    existing_by_title[key] = old_it
                tid = extract_tweet_status_id(old_it.get("tweet_url") or "")
                if tid:
                    existing_by_tweet[tid] = old_it
                pu = (old_it.get("page_url") or "").rstrip("/").lower()
                if pu:
                    existing_by_page[pu] = old_it
        except Exception:
            pass

    md_text = article_path.read_text(encoding="utf-8")
    highlights, parsed_items = parse_article_items(md_text)
    candidates = load_raw_candidates(raw_path)

    manifest_items: list[dict[str, Any]] = []
    rename_ops: list[tuple[str, str]] = []
    used_prev_ids: set[int] = set()

    for it in parsed_items:
        matched = match_candidate_sources(it, candidates)
        key = norm_title_key(it["title"])
        prev = existing_by_title.get(key)
        if prev is None:
            tid = extract_tweet_status_id(matched.get("tweet_url") or "")
            if tid and tid in existing_by_tweet:
                prev = existing_by_tweet[tid]
        if prev is None:
            pu = (matched.get("page_url") or "").rstrip("/").lower()
            if pu and pu in existing_by_page:
                prev = existing_by_page[pu]
        if prev is not None and id(prev) in used_prev_ids:
            prev = None
        if prev is not None:
            used_prev_ids.add(id(prev))

        has_explicit_hint = bool(it.get("hint_page_urls") or it.get("hint_tweet_urls") or it.get("hint_image_urls"))
        if prev:
            old_code = str(prev.get("code") or "")
            new_code = it["code"]
            page_url = (matched["page_url"] or prev.get("page_url") or "") if has_explicit_hint else (prev.get("page_url") or matched["page_url"])
            tweet_url = (matched["tweet_url"] or prev.get("tweet_url") or "") if has_explicit_hint else (prev.get("tweet_url") or matched["tweet_url"])
            image_urls = sort_urls_by_priority(
                (matched["image_urls"] + list(prev.get("image_urls") or []))
                if has_explicit_hint
                else (list(prev.get("image_urls") or []) + matched["image_urls"]),
                limit=6,
            )
            highlight = (
                bool(it["hint_highlight"])
                if it.get("hint_highlight") is not None
                else bool(prev.get("highlight", it["highlight"]))
            )
            screenshot_target = prev.get("screenshot_target") or (
                (tweet_url or page_url) if highlight else ""
            )
            downloaded = [dict(d) for d in (prev.get("downloaded") or [])]
            screenshots = [dict(s) for s in (prev.get("screenshots") or [])]

            # 当文章增删/重排导致编号改变时，同步规划本地文件重命名与清单路径更新，防止图文错位
            if old_code and old_code != new_code:
                for entry in downloaded + screenshots:
                    old_fn = str(entry.get("file") or "")
                    if not old_fn:
                        continue
                    new_fn = _rename_code_prefix(old_fn, old_code, new_code)
                    if new_fn != old_fn:
                        rename_ops.append((old_fn, new_fn))
                        entry["file"] = new_fn

            status = prev.get("status") or "pending"
            note = prev.get("note") or ""
        else:
            page_url = matched["page_url"]
            tweet_url = matched["tweet_url"]
            image_urls = matched["image_urls"]
            highlight = it["highlight"]
            screenshot_target = (tweet_url or page_url) if highlight else ""
            downloaded = []
            screenshots = []
            status = "pending"
            note = ""

        manifest_items.append({
            "index": it["index"],
            "code": it["code"],
            "section": it["section"],
            "dot": it["dot"],
            "title": it["title"],
            "highlight": highlight,
            "page_url": page_url,
            "tweet_url": tweet_url,
            "image_urls": image_urls,
            "screenshot_target": screenshot_target,
            "matched_sources": matched["matched_sources"],
            "downloaded": downloaded,
            "screenshots": screenshots,
            "status": status,
            "note": note,
        })

    reindexed_files = 0
    if rename_ops and images_dir.is_dir():
        reindexed_files = _apply_safe_reindex_renames(images_dir, rename_ops)

    # 若 images/ 已存在，顺手清理已删除的失效文件记录
    if images_dir.is_dir():
        for mi in manifest_items:
            mi["downloaded"] = [
                d for d in mi["downloaded"] if d.get("file") and (images_dir / d["file"]).is_file()
            ]
            mi["screenshots"] = [
                s for s in mi["screenshots"] if s.get("file") and (images_dir / s["file"]).is_file()
            ]

    payload = {
        "date": date_str,
        "article": article_path.name,
        "updated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "naming_convention": "最终成稿顺序编号（原图: NN-1.jpg, NN-2.png；浏览器截图: NN-tweet.png, NN-arena.png）",
        "highlight_count": sum(1 for x in manifest_items if x["highlight"]),
        "total_items": len(manifest_items),
        "highlights_raw": highlights,
        "items": manifest_items,
    }
    manifest_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if reindexed_files > 0:
        write_index_markdown(manifest_path, images_dir)
        print(f"检测到成稿编号变动，已安全重命名 {reindexed_files} 个本地配图/截图并同步更新 INDEX.md。", flush=True)
    return manifest_path


def http_fetch_limited(
    opener: urllib.request.OpenerDirector,
    url: str,
    timeout: int,
    user_agent: str,
    accept: str,
    max_bytes: int,
    retries: int = 1,
    referer: str = "",
) -> tuple[int, dict[str, str], bytes]:
    last_err: Exception | None = None
    headers = {
        "User-Agent": user_agent,
        "Accept": accept,
        "Accept-Encoding": "gzip",
        "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8",
        "Connection": "close",
    }
    if referer:
        headers["Referer"] = referer

    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers=headers)
        try:
            with opener.open(req, timeout=timeout) as resp:
                status = int(getattr(resp, "status", 200))
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                cl = resp_headers.get("content-length")
                if cl and cl.isdigit() and int(cl) > max_bytes:
                    raise ValueError(f"文件过大 ({int(cl) // 1024} KB > {max_bytes // 1024} KB)")
                buf = resp.read(max_bytes + 1)
                if len(buf) > max_bytes:
                    # 对 HTML 截断前 max_bytes 足够解析 <head>；对图片则报错
                    if "html" in resp_headers.get("content-type", "").lower():
                        buf = buf[:max_bytes]
                    else:
                        raise ValueError(f"图片超过上限 ({max_bytes // (1024 * 1024)} MB)")
                if "gzip" in resp_headers.get("content-encoding", "").lower() and buf[:2] == b"\x1f\x8b":
                    try:
                        buf = gzip.decompress(buf)
                    except EOFError:
                        # 截断后的 gzip 流退回 zlib 增量解压
                        import zlib
                        dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
                        buf = dec.decompress(buf)
                return status, resp_headers, buf
        except urllib.error.HTTPError as exc:
            last_err = exc
            # 仅重试 5xx；401/403/404/429/451 绝不重试
            if exc.code >= 500 and attempt < retries:
                time.sleep(1.0 * (attempt + 1))
                continue
            raise
        except (urllib.error.URLError, ssl.SSLError, TimeoutError, http.client.HTTPException, OSError) as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(1.0 * (attempt + 1))
                continue
            raise
    assert last_err is not None
    raise last_err


def extract_og_images(
    opener: urllib.request.OpenerDirector,
    page_url: str,
    timeout: int,
    user_agent: str,
) -> tuple[list[str], str]:
    """从公开文章 HTML 头部提取 og:image / twitter:image，遇到付费墙/封禁立即跳过。"""
    h = host_of(page_url)
    if domain_in(h, PAYWALL_DOMAINS):
        return [], "skipped_paywall"
    if h in ("x.com", "twitter.com") or h.endswith(".x.com"):
        return [], "skipped_x"
    if domain_in(h, SKIP_OG_DOMAINS):
        return [], "skipped_domain"

    try:
        _, headers, raw = http_fetch_limited(
            opener,
            page_url,
            timeout=timeout,
            user_agent=user_agent,
            accept="text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
            max_bytes=MAX_OG_HTML_BYTES,
            retries=1,
        )
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 402, 403, 429, 451):
            return [], f"skipped_blocked (HTTP {exc.code})"
        return [], f"error (HTTP {exc.code})"
    except Exception as exc:
        return [], f"error ({type(exc).__name__})"

    ctype = (headers.get("content-type") or "").lower()
    if ctype.startswith("image/"):
        norm = normalize_image_url(page_url)
        return ([norm] if norm else []), "direct_image"
    if ctype and "html" not in ctype and "xml" not in ctype:
        return [], "no_html"

    text = raw.decode("utf-8", errors="replace")
    low = text[:8000].lower()
    if any(marker in low for marker in CHALLENGE_MARKERS):
        return [], "skipped_blocked (challenge)"

    # 只看 </head> 之前（若无 </head> 则看全文）
    head_end = text.lower().find("</head>")
    head = text[:head_end] if head_end > 0 else text[:60000]

    candidates: list[str] = []
    for meta_m in re.finditer(r"(?is)<meta\b[^>]*>", head):
        tag = meta_m.group(0)
        pm = re.search(r"""\b(?:property|name)\s*=\s*["']([^"']+)["']""", tag, re.IGNORECASE)
        if not pm:
            continue
        prop = pm.group(1).strip().lower()
        if prop not in ("og:image", "og:image:secure_url", "twitter:image", "twitter:image:src"):
            continue
        cm = re.search(r"""\bcontent\s*=\s*["']([^"']+)["']""", tag, re.IGNORECASE)
        if not cm:
            continue
        norm = normalize_image_url(cm.group(1), base_url=page_url)
        if norm:
            candidates.append(norm)

    imgs = dedupe_urls(candidates, limit=3)
    return imgs, ("ok" if imgs else "no_og_image")


def detect_image_ext(data: bytes, content_type: str, url: str) -> str:
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if len(data) >= 12 and data[4:8] == b"ftyp" and data[8:12] in (b"avif", b"avis"):
        return ".avif"

    # 若头部像 HTML/JSON/XML，判定非图片
    sample = data[:64].lstrip().lower()
    if sample.startswith((b"<!doctype", b"<html", b"<svg", b"<?xml", b"{", b"[")):
        return ""

    ct = (content_type or "").split(";", 1)[0].strip().lower()
    ct_map = {
        "image/jpeg": ".jpg",
        "image/jpg": ".jpg",
        "image/png": ".png",
        "image/webp": ".webp",
        "image/gif": ".gif",
        "image/avif": ".avif",
    }
    if ct in ct_map:
        return ct_map[ct]
    return ""


def probe_image_size(data: bytes) -> tuple[int | None, int | None]:
    if Image is None:
        return None, None
    try:
        with Image.open(io.BytesIO(data)) as im:
            return int(im.width), int(im.height)
    except Exception:
        return None, None


def _download_candidate_batch(
    opener: urllib.request.OpenerDirector,
    urls: list[str],
    item: dict[str, Any],
    images_dir: Path,
    timeout: int,
    user_agent: str,
    retries: int,
    max_per_item: int,
    source_kind: str,
    include_media_fallback: bool = False,
) -> tuple[list[dict[str, Any]], list[str]]:
    """按来源档位依次下载候选原图；已成功拿到官方/一手图（tier <= 2）时不再混入第三方媒体插画（tier >= 3）。"""
    code = item["code"]
    saved: list[dict[str, Any]] = []
    seen_hashes: set[str] = set()
    errors: list[str] = []
    seq = 1
    got_tier1 = False

    for img_url in urls:
        if len(saved) >= max_per_item:
            break
        tier = url_priority_tier(img_url)
        if got_tier1 and tier >= 2 and not include_media_fallback:
            continue
        referer = item.get("page_url") or ""
        if host_of(img_url) == "pbs.twimg.com":
            referer = "https://x.com/"
        try:
            _, headers, data = http_fetch_limited(
                opener,
                img_url,
                timeout=timeout,
                user_agent=user_agent,
                accept="image/avif,image/webp,image/png,image/jpeg,image/*;q=0.8,*/*;q=0.5",
                max_bytes=MAX_IMAGE_BYTES,
                retries=retries,
                referer=referer,
            )
        except urllib.error.HTTPError as exc:
            errors.append(f"HTTP {exc.code}")
            continue
        except Exception as exc:
            errors.append(type(exc).__name__)
            continue

        if len(data) < MIN_IMAGE_BYTES:
            errors.append(f"too_small({len(data)}B)")
            continue

        ext = detect_image_ext(data, headers.get("content-type", ""), img_url)
        if not ext:
            errors.append("not_image")
            continue

        w, h = probe_image_size(data)
        if w is not None and h is not None and (w < MIN_IMAGE_WIDTH or h < MIN_IMAGE_HEIGHT):
            errors.append(f"too_small({w}x{h})")
            continue

        digest = hashlib.sha256(data).hexdigest()[:16]
        if digest in seen_hashes:
            continue
        seen_hashes.add(digest)

        fname = f"{code}-{seq}{ext}"
        out_file = images_dir / fname
        out_file.write_bytes(data)
        saved.append({
            "file": fname,
            "url": img_url,
            "kind": source_kind,
            "tier": tier,
            "bytes": len(data),
            "width": w,
            "height": h,
            "sha256": digest,
        })
        if tier == 1:
            got_tier1 = True
        seq += 1

    return saved, errors


def download_item_images(
    item: dict[str, Any],
    images_dir: Path,
    proxy: str,
    timeout: int,
    user_agent: str,
    retries: int,
    max_per_item: int,
    fetch_og: bool,
    force: bool,
    include_media_fallback: bool = False,
) -> dict[str, Any]:
    opener = build_opener(proxy)
    code = item["code"]

    # 若非 force 且已有本地原图文件存在，跳过重复下载
    existing_valid = [
        d for d in (item.get("downloaded") or [])
        if d.get("file") and (images_dir / d["file"]).is_file()
    ]
    if existing_valid and not force:
        item["downloaded"] = existing_valid
        item["status"] = "ok"
        return item

    # 清理旧的同编号原图（仅 force 时）
    if force:
        for old_p in images_dir.glob(f"{code}-[0-9]*.*"):
            try:
                old_p.unlink()
            except OSError:
                pass

    urls_to_try = sort_urls_by_priority(list(item.get("image_urls") or []), limit=max_per_item * 2)
    saved: list[dict[str, Any]] = []
    errors: list[str] = []
    source_kind = "direct"
    og_note = ""

    if urls_to_try:
        saved, errors = _download_candidate_batch(
            opener=opener,
            urls=urls_to_try,
            item=item,
            images_dir=images_dir,
            timeout=timeout,
            user_agent=user_agent,
            retries=retries,
            max_per_item=max_per_item,
            source_kind="direct",
            include_media_fallback=include_media_fallback,
        )

    # 若原图候选为空，或原图全部下载失败/过小，自动回退尝试公开网页 og:image 兜底
    if not saved and fetch_og and item.get("page_url"):
        og_imgs, og_status = extract_og_images(opener, item["page_url"], timeout, user_agent)
        if og_imgs:
            og_saved, og_errors = _download_candidate_batch(
                opener=opener,
                urls=sort_urls_by_priority(og_imgs, limit=max_per_item),
                item=item,
                images_dir=images_dir,
                timeout=timeout,
                user_agent=user_agent,
                retries=retries,
                max_per_item=max_per_item,
                source_kind="og:image",
                include_media_fallback=True,
            )
            if og_saved:
                saved = og_saved
                source_kind = "og:image"
                errors.extend(og_errors)
            else:
                errors.extend(og_errors)
                og_note = og_status
        else:
            og_note = og_status

    item["downloaded"] = saved
    if saved:
        item["status"] = "ok"
        item["note"] = f"{source_kind}" + (f"（另有 {len(errors)} 张跳过）" if errors else "")
        return item

    if item.get("screenshots"):
        item["status"] = "ok_shot_only"
        item["note"] = f"原图跳过（{', '.join(errors[:2])}）" if errors else "仅截图"
    elif not urls_to_try and og_note.startswith("skipped_paywall"):
        item["status"] = "skipped_paywall"
        item["note"] = "付费墙媒体已跳过"
    elif not urls_to_try and og_note.startswith("skipped_blocked"):
        item["status"] = "skipped_blocked"
        item["note"] = f"页面访问受限已跳过（{og_note}）"
    elif not urls_to_try and item.get("tweet_url") and not item.get("page_url"):
        item["status"] = "need_browser"
        item["note"] = "纯 X 推文无记录附图，如需配图可用内置浏览器截图"
    elif not urls_to_try and not item.get("page_url") and not item.get("tweet_url"):
        item["status"] = "no_source_url"
        item["note"] = "未匹配到原文链接，可在 article.md 加隐形来源注释或手动补充 media_manifest.json"
    elif errors:
        item["status"] = "skipped_too_small" if all(e.startswith("too_small") for e in errors) else "download_failed"
        item["note"] = ", ".join(errors[:3])
    else:
        item["status"] = "no_media"
        item["note"] = og_note or "未发现可用配图"
    return item


def flag_duplicate_site_banners(items: list[dict[str, Any]]) -> list[str]:
    """检测多个不同条目是否拉到了完全相同的站点默认 og:image 占位图（仅提示不静默删除）。"""
    by_hash: dict[str, list[str]] = {}
    for it in items:
        for d in it.get("downloaded") or []:
            h = d.get("sha256")
            if h and d.get("kind") == "og:image":
                by_hash.setdefault(h, []).append(d["file"])
    warnings: list[str] = []
    for h, files in by_hash.items():
        if len(files) >= 3:
            warnings.append(f"以下文件哈希相同（可能是站点通用默认封面图）：{', '.join(files)}")
    return warnings


def import_screenshot(
    manifest_path: Path,
    images_dir: Path,
    code_raw: str,
    src_path: Path,
    tag: str = "tweet",
    crop: str | None = None,
    force: bool = False,
) -> Path:
    if not src_path.is_file():
        raise FileNotFoundError(f"找不到截图源文件：{src_path}")

    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    items = data.get("items") or []
    target_num = int(code_raw.strip().lstrip("0") or "0")
    target_item = next(
        (it for it in items if int(it["index"]) == target_num or it["code"] == code_raw.strip()),
        None,
    )
    if target_item is None:
        raise ValueError(f"在 {manifest_path.name} 中找不到编号 {code_raw}")

    safe_tag = re.sub(r"[^a-zA-Z0-9_-]+", "", (tag or "tweet").strip().lower()) or "shot"
    code = target_item["code"]
    images_dir.mkdir(parents=True, exist_ok=True)

    src_ext = src_path.suffix.lower()
    out_ext = ".png" if crop else (src_ext if src_ext in (".png", ".jpg", ".jpeg", ".webp") else ".png")
    if out_ext == ".jpeg":
        out_ext = ".jpg"

    fname = f"{code}-{safe_tag}{out_ext}"
    out_file = images_dir / fname
    if out_file.exists() and not force:
        n = 2
        while (images_dir / f"{code}-{safe_tag}-{n}{out_ext}").exists():
            n += 1
        fname = f"{code}-{safe_tag}-{n}{out_ext}"
        out_file = images_dir / fname

    w: int | None = None
    h: int | None = None
    if crop:
        if Image is None:
            raise RuntimeError("使用 --crop 需要安装 Pillow")
        parts = [int(x.strip()) for x in crop.split(",")]
        if len(parts) != 4:
            raise ValueError("--crop 格式应为 x1,y1,x2,y2")
        with Image.open(src_path) as im:
            cropped = im.crop(tuple(parts))
            cropped.save(out_file, format="PNG")
            w, h = int(cropped.width), int(cropped.height)
    else:
        shutil.copy2(src_path, out_file)
        if Image is not None:
            try:
                with Image.open(out_file) as im:
                    w, h = int(im.width), int(im.height)
            except Exception:
                pass

    shots = [s for s in (target_item.get("screenshots") or []) if s.get("file") != fname]
    shots.append({
        "file": fname,
        "tag": safe_tag,
        "source": str(src_path),
        "bytes": out_file.stat().st_size,
        "width": w,
        "height": h,
        "imported_at": dt.datetime.now().isoformat(timespec="seconds"),
    })
    target_item["screenshots"] = shots
    if target_item.get("status") not in ("ok",):
        target_item["status"] = "ok_shot_only"

    data["updated_at"] = dt.datetime.now().isoformat(timespec="seconds")
    manifest_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return out_file


def write_index_markdown(manifest_path: Path, images_dir: Path, dup_warnings: list[str] | None = None) -> Path:
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    items = data.get("items") or []
    date_str = data.get("date") or ""
    images_dir.mkdir(parents=True, exist_ok=True)

    total_orig = sum(
        sum(1 for d in (it.get("downloaded") or []) if (images_dir / d["file"]).is_file())
        for it in items
    )
    total_shots = sum(
        sum(1 for s in (it.get("screenshots") or []) if (images_dir / s["file"]).is_file())
        for it in items
    )

    lines: list[str] = [
        f"# 配图与截图索引 — {date_str}",
        "",
        f"- 命名规则：**最终成稿顺序编号**（原图 `NN-1.jpg`、`NN-2.png`；浏览器截图 `NN-tweet.png`、`NN-arena.png`）",
        f"- 统计：共 **{len(items)}** 条成稿消息 · 已落盘原图 **{total_orig}** 张 · 真实截图 **{total_shots}** 张",
        "- 提示：微信公众号后台拦截本地 `file://` 图片，请直接从此目录按编号拖入正文或微信贴图区。",
        "",
    ]

    if dup_warnings:
        lines.append("> **⚠️ 重复封面提示**")
        for w in dup_warnings:
            lines.append(f"> - {w}")
        lines.append("")

    lines.append("| 编号 | 重点 | 板块 | 标题 | 本地文件 | 图片来源 | 尺寸 | 状态/备注 |")
    lines.append("| :---: | :---: | :--- | :--- | :--- | :--- | :--- | :--- |")

    status_map = {
        "ok": "✅ 原图",
        "ok_shot_only": "✅ 截图",
        "pending": "⚪ 未选配图",
        "skipped_low_weight": "⚪ 非重点略过",
        "skipped_paywall": "⏭️ 付费墙",
        "skipped_blocked": "⏭️ 受限跳过",
        "skipped_too_small": "⚪ 图过小",
        "need_browser": "🌐 待补截",
        "no_media": "⚪ 无附图",
        "no_source_url": "⚪ 无链接",
        "download_failed": "❌ 下载失败",
    }

    for it in items:
        code = it["code"]
        star = "★" if it.get("highlight") else ""
        sec = (it.get("section") or "").replace("|", "/")
        title = (it.get("title") or "").replace("|", "/")
        valid_dl = [d for d in (it.get("downloaded") or []) if (images_dir / d["file"]).is_file()]
        valid_sh = [s for s in (it.get("screenshots") or []) if (images_dir / s["file"]).is_file()]
        files_all = valid_dl + valid_sh
        file_col = "<br>".join(f"`{f['file']}`" for f in files_all) if files_all else "-"
        src_parts: list[str] = []
        for f in valid_dl:
            h = host_of(str(f.get("url") or "")) or "-"
            k = str(f.get("kind") or "原图")
            src_parts.append(f"{h}（{k}）")
        for f in valid_sh:
            src_parts.append(f"浏览器截图（{f.get('tag', 'shot')}）")
        src_col = "<br>".join(src_parts) if src_parts else "-"
        size_col = "<br>".join(
            f"{f['width']}×{f['height']}" if (f.get("width") and f.get("height")) else f"{(f.get('bytes', 0) // 1024)}KB"
            for f in files_all
        ) if files_all else "-"

        if valid_dl and valid_sh:
            st_str = f"✅ {len(valid_dl)}原图+{len(valid_sh)}截图"
        elif valid_dl:
            st_str = f"✅ {len(valid_dl)}原图"
        elif valid_sh:
            st_str = f"✅ {len(valid_sh)}截图"
        elif not it.get("highlight") and it.get("status") in ("pending", "skipped_low_weight"):
            st_str = "⚪ 非重点略过"
        else:
            st_str = status_map.get(it.get("status", "pending"), it.get("status", ""))
        note = (it.get("note") or "").replace("|", "/")
        if note and not (valid_dl or valid_sh) and st_str != "⚪ 非重点略过":
            st_str = f"{st_str}（{note}）"
        lines.append(f"| `{code}` | {star} | {sec} | {title} | {file_col} | {src_col} | {size_col} | {st_str} |")

    lines.extend([
        "",
        "## 重点条目补截命令参考",
        "",
        "```powershell",
        f"python scripts/fetch_media.py output/{date_str}/article.md --import-shot 01 <截图路径.png> --tag tweet",
        "```",
        "",
    ])

    index_path = images_dir / "INDEX.md"
    index_path.write_text("\n".join(lines), encoding="utf-8")
    return index_path


def parse_item_filter(raw: str | None) -> set[int] | None:
    if not raw:
        return None
    out: set[int] = set()
    for part in re.split(r"[,，\s]+", raw.strip()):
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            if a.isdigit() and b.isdigit():
                out.update(range(int(a), int(b) + 1))
        elif part.isdigit():
            out.add(int(part))
    return out or None


def main() -> int:
    parser = argparse.ArgumentParser(
        description="按最终成稿顺序编号下载配图原图、归档浏览器截图并生成 images/INDEX.md"
    )
    parser.add_argument("target", help="article.md 路径、日期目录或 YYYY-MM-DD")
    parser.add_argument("--init", action="store_true", help="解析 article.md + raw.json 生成/更新 media_manifest.json")
    parser.add_argument("--download", action="store_true", help="并发下载原图到 images/（默认仅下载 highlight=true 的高权重条目）")
    parser.add_argument("--all", action="store_true", help="下载全部条目（覆盖默认仅下载高权重重点条目的策略）")
    parser.add_argument("--only-highlights", action="store_true", help="（兼容参数，现已默认开启）仅下载 highlight=true 的重点条目")
    parser.add_argument("--items", default=None, help="仅下载指定编号，如 1,2,4-6（自动忽略 highlight 限制）")
    parser.add_argument("--max-per-item", type=int, default=3, help="单条最多下载原图张数（默认 3）")
    parser.add_argument("--no-og", action="store_true", help="关闭公开网页 og:image 自动补抓")
    parser.add_argument("--include-media-fallback", action="store_true", help="已拿到官方/一手图时仍同时下载第三方媒体配图")
    parser.add_argument("--workers", type=int, default=4, help="并发下载线程数（默认 4）")
    parser.add_argument("--timeout", type=int, default=None, help="单次请求超时秒数（默认读取 config/sources.json）")
    parser.add_argument("--retries", type=int, default=None, help="网络失败重试次数（默认读取 config/sources.json）")
    parser.add_argument("--proxy", default=None, help="覆盖代理地址（优先级最高，传 none 显式直连）")
    parser.add_argument("--no-proxy", action="store_true", help="强制禁用代理直连")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="sources.json 路径")
    parser.add_argument("--force", action="store_true", help="强制覆盖已有清单映射/已下载图片/同名截图")
    parser.add_argument(
        "--import-shot",
        nargs=2,
        metavar=("CODE", "SRC_PATH"),
        help="导入一张浏览器截图并按成稿编号重命名，例如 --import-shot 01 shot.png",
    )
    parser.add_argument("--tag", default="tweet", help="配合 --import-shot 使用的后缀标签（默认 tweet，如 arena/chart/page）")
    parser.add_argument("--crop", default=None, help="配合 --import-shot 裁切区域 x1,y1,x2,y2（需 Pillow）")
    parser.add_argument("--rebuild-index", action="store_true", help="仅重建 images/INDEX.md")
    args = parser.parse_args()

    article_path = resolve_article_path(args.target)
    if not article_path.is_file():
        print(f"错误：找不到文章文件 {article_path}", file=sys.stderr)
        return 1

    day_dir = article_path.parent
    manifest_path = day_dir / "media_manifest.json"
    images_dir = day_dir / "images"

    explicit_action = args.init or args.download or bool(args.import_shot) or args.rebuild_index

    if args.init or (not manifest_path.is_file() and (args.download or not explicit_action)):
        mp = init_manifest(article_path, force=args.force)
        mdata = json.loads(mp.read_text(encoding="utf-8"))
        matched_cnt = sum(1 for x in mdata["items"] if x.get("page_url") or x.get("tweet_url") or x.get("image_urls"))
        print(
            f"已生成配图清单：{mp}（共 {mdata['total_items']} 条，"
            f"标星重点 {mdata['highlight_count']} 条，自动匹配来源 {matched_cnt} 条）",
            flush=True,
        )

    if args.import_shot:
        if not manifest_path.is_file():
            init_manifest(article_path, force=False)
        code_raw, src_str = args.import_shot
        out_file = import_screenshot(
            manifest_path=manifest_path,
            images_dir=images_dir,
            code_raw=code_raw,
            src_path=Path(src_str),
            tag=args.tag,
            crop=args.crop,
            force=args.force,
        )
        idx_path = write_index_markdown(manifest_path, images_dir)
        print(f"已归档截图：{out_file}（已更新 {idx_path.name}）")

    if args.download or not explicit_action:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        items = data.get("items") or []
        images_dir.mkdir(parents=True, exist_ok=True)
        proxy, timeout, ua, retries = load_network_settings(
            args.config, args.proxy, args.timeout, args.retries, no_proxy=args.no_proxy
        )
        item_filter = parse_item_filter(args.items)

        only_hl = (not args.all) and (item_filter is None)
        if only_hl:
            for it in items:
                if not it.get("highlight") and not it.get("downloaded") and not it.get("screenshots"):
                    it["status"] = "skipped_low_weight"
                    it["note"] = ""
        selected = [
            it for it in items
            if (not only_hl or it.get("highlight"))
            and (item_filter is None or int(it["index"]) in item_filter)
        ]

        t0 = time.monotonic()
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            futs = [
                pool.submit(
                    download_item_images,
                    it,
                    images_dir,
                    proxy,
                    timeout,
                    ua,
                    retries,
                    max(1, args.max_per_item),
                    not args.no_og,
                    args.force,
                    args.include_media_fallback,
                )
                for it in selected
            ]
            for fut in concurrent.futures.as_completed(futs):
                fut.result()

        elapsed = time.monotonic() - t0
        dup_warnings = flag_duplicate_site_banners(items)
        data["updated_at"] = dt.datetime.now().isoformat(timespec="seconds")
        manifest_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        idx_path = write_index_markdown(manifest_path, images_dir, dup_warnings=dup_warnings)

        ok_items = sum(1 for it in selected if it.get("downloaded"))
        total_files = sum(len(it.get("downloaded") or []) for it in selected)
        need_browser = [it["code"] for it in selected if it.get("status") == "need_browser"]
        skipped_pw = [it["code"] for it in selected if it.get("status") == "skipped_paywall"]
        skipped_blk = [it["code"] for it in selected if it.get("status") == "skipped_blocked"]

        scope_label = "全量" if args.all else ("指定编号" if item_filter is not None else "高权重重点")
        print(
            f"原图下载完成（{elapsed:.1f}s · 范围：{scope_label}）：处理 {len(selected)}/{len(items)} 条，"
            f"成功 {ok_items} 条（共 {total_files} 张） → {images_dir}",
            flush=True,
        )
        if need_browser:
            print(f"  - 纯推文待按需补截：{', '.join(need_browser)}")
        if skipped_pw:
            print(f"  - 付费墙已跳过：{', '.join(skipped_pw)}")
        if skipped_blk:
            print(f"  - 访问受限已跳过：{', '.join(skipped_blk)}")
        for w in dup_warnings:
            print(f"  - ⚠️ {w}")
        print(f"索引表已生成：{idx_path}")
    elif args.rebuild_index:
        if not manifest_path.is_file():
            print(f"错误：未找到 {manifest_path}，请先运行 --init", file=sys.stderr)
            return 1
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        dup_warnings = flag_duplicate_site_banners(data.get("items") or [])
        idx_path = write_index_markdown(manifest_path, images_dir, dup_warnings=dup_warnings)
        print(f"已重建索引表：{idx_path}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
