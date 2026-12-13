#!/usr/bin/env python3
"""
AI Daily 公共底层工具模块（纯 Python 3 标准库）。

统一维护跨脚本共享的：
  - Windows UTF-8 终端输出配置
  - SSL 上下文（开启证书校验，兼容 OpenSSL 3.0 代理 EOF）与 urllib Opener
  - 代理与网络配置解析（优先级：CLI --proxy > 环境变量 > config/local.json > config/sources.json）
  - URL 规范化、Tweet ID 提取与图片 URL 过滤/规范化
"""

from __future__ import annotations

import html
import json
import os
import re
import ssl
import sys
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = ROOT_DIR / "config" / "sources.json"
DEFAULT_LOCAL_CONFIG_PATH = ROOT_DIR / "config" / "local.json"

SKIP_IMAGE_RE = re.compile(
    r"(?:^data:|favicon|1x1|spacer|blank\.gif|pixel\.(?:gif|png|jpg)|gravatar\.com|"
    r"doubleclick\.net|feedburner\.com|stats\.wp\.com|/emoji/|twemoji|"
    r"abs\.twimg\.com|profile_images|profile_banners|img\.shields\.io|"
    r"\.(?:svg|ico|mp4|webm|mov|m3u8)(?:\?|$))",
    re.IGNORECASE,
)
IMAGE_EXT_RE = re.compile(r"\.(?:png|jpe?g|webp|gif|avif)(?:\?|$)", re.IGNORECASE)
IMAGE_FORMAT_QS_RE = re.compile(r"[?&]format=(?:png|jpe?g|webp|gif)(?:&|$)", re.IGNORECASE)

NO_PROXY_TOKENS = {"none", "off", "direct", "false"}


def configure_utf8_stdio() -> None:
    """Windows 终端（常见 cp936/GBK）输出 emoji 安全处理。"""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def load_merged_settings(config_path: Path | None = None) -> dict[str, Any]:
    """读取 config/sources.json 的 settings，并合并可选的 gitignored config/local.json 覆盖。"""
    cfg_path = config_path or DEFAULT_CONFIG_PATH
    settings: dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(data.get("settings"), dict):
                settings.update(data["settings"])
        except Exception:
            pass

    local_path = cfg_path.parent / "local.json"
    if local_path.is_file():
        try:
            local_data = json.loads(local_path.read_text(encoding="utf-8"))
            local_settings = local_data.get("settings") if isinstance(local_data.get("settings"), dict) else local_data
            if isinstance(local_settings, dict):
                for k, v in local_settings.items():
                    if k.startswith("_"):
                        continue
                    settings[k] = v
        except Exception:
            pass
    return settings


def resolve_proxy(
    cli_proxy: str | None = None,
    settings: dict[str, Any] | None = None,
    config_path: Path | None = None,
    no_proxy: bool = False,
) -> str:
    """按统一优先级解析 HTTP/HTTPS 代理：
    1. --no-proxy 或 --proxy none（显式直连）
    2. CLI --proxy
    3. 环境变量 AI_DAILY_PROXY / HTTPS_PROXY / HTTP_PROXY
    4. 本地覆盖 config/local.json（已并入 merged settings）
    5. 默认配置 config/sources.json
    """
    if no_proxy:
        return ""
    if cli_proxy is not None:
        val = cli_proxy.strip()
        if val:
            return "" if val.lower() in NO_PROXY_TOKENS else val

    for env_key in ("AI_DAILY_PROXY", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        env_val = (os.environ.get(env_key) or "").strip()
        if env_val:
            return "" if env_val.lower() in NO_PROXY_TOKENS else env_val

    merged = dict(settings or {})
    if config_path is not None:
        # 让 config/local.json 中的 proxy 能覆盖传入的 sources.json settings
        local_path = config_path.parent / "local.json"
        if local_path.is_file():
            try:
                ldata = json.loads(local_path.read_text(encoding="utf-8"))
                lset = ldata.get("settings") if isinstance(ldata.get("settings"), dict) else ldata
                if isinstance(lset, dict) and "proxy" in lset:
                    merged["proxy"] = lset["proxy"]
            except Exception:
                pass
    elif not merged:
        merged = load_merged_settings()

    cfg_val = str(merged.get("proxy") or "").strip()
    if cfg_val.lower() in NO_PROXY_TOKENS:
        return ""
    return cfg_val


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


def host_of(url: str) -> str:
    try:
        h = (urllib.parse.urlsplit(url).netloc or "").lower()
        return h[4:] if h.startswith("www.") else h
    except Exception:
        return ""


def extract_tweet_status_id(url: str) -> str:
    m = re.search(r"/status/(\d+)", url or "")
    return m.group(1) if m else ""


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


def dedupe_image_urls(urls: list[str], limit: int = 8) -> list[str]:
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
