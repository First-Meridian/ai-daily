#!/usr/bin/env python3
"""
AI Daily 公众号 Markdown -> 内联样式 HTML 排版脚本（纯 Python 3 标准库）。

特点：
  - 正文全部使用内联 CSS，适配微信公众号后台（微信会剥离 <style> 与脚本）。
  - 外链脚注默认关闭（保持早报版面简洁），需要时可传 --footnotes 开启。
  - 自动美化可信度圆点：🟢 / 🟡 / 🟠 / 🟣（并对历史残留 💬 自动兜底为紫色圆点）。
  - 自动集成规范质检（scripts/lint_article.py），渲染前打印违规与提醒（--strict-lint 可遇错阻断）。
  - 自动分离顶部 wechat-meta（支持备选标题与摘要逐条一键复制）、wechat-post（≤1000 字贴图文案）
    以及 cover.png / cover-1x1.png / images/ 预览卡，一键复制正文时自动跳过所有非正文区域。

用法：
  python scripts/render_wechat.py output/2026-12-11/article.md
  python scripts/render_wechat.py output/2026-12-11/article.md --theme warm
  python scripts/render_wechat.py output/2026-12-11/article.md --strict-lint
  python scripts/render_wechat.py output/2026-12-11/article.md --footnotes
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import re
import subprocess
import sys
import urllib.parse
from pathlib import Path

for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

THEMES = {
    "clean": {
        "accent": "#1d4ed8",
        "accent_soft": "#eff6ff",
        "accent_border": "#93c5fd",
        "text": "#3f3f3f",
        "muted": "#6b7280",
        "heading": "#1f2937",
        "quote_bg": "#f8fafc",
        "quote_border": "#cbd5e1",
        "code_bg": "#f3f4f6",
        "code_text": "#374151",
        "divider": "#e5e7eb",
        "table_head": "#f1f5f9",
    },
    "warm": {
        "accent": "#b45309",
        "accent_soft": "#fffbeb",
        "accent_border": "#fcd34d",
        "text": "#3f3a36",
        "muted": "#78716c",
        "heading": "#262320",
        "quote_bg": "#fafaf9",
        "quote_border": "#d6d3d1",
        "code_bg": "#f5f5f4",
        "code_text": "#44403c",
        "divider": "#e7e5e4",
        "table_head": "#f5f5f4",
    },
}

FONT_STACK = (
    "-apple-system, BlinkMacSystemFont, 'PingFang SC', 'Hiragino Sans GB', "
    "'Microsoft YaHei', 'Helvetica Neue', Arial, sans-serif"
)

BADGE_RULES = [
    (
        r"🟢\s*",
        "●",
        "color:#16a34a;font-size:12px;margin-right:7px;vertical-align:1px;line-height:1;",
    ),
    (
        r"🟡\s*",
        "●",
        "color:#eab308;font-size:12px;margin-right:7px;vertical-align:1px;line-height:1;",
    ),
    (
        r"🟠\s*",
        "●",
        "color:#ea580c;font-size:12px;margin-right:7px;vertical-align:1px;line-height:1;",
    ),
    (
        r"🟣\s*",
        "●",
        "color:#7c3aed;font-size:12px;margin-right:7px;vertical-align:1px;line-height:1;",
    ),
    (
        r"🔵\s*",
        "●",
        "color:#2563eb;font-size:12px;margin-right:7px;vertical-align:1px;line-height:1;",
    ),
    (
        r"💬\s*",
        "●",
        "color:#7c3aed;font-size:12px;margin-right:7px;vertical-align:1px;line-height:1;",
    ),
]


class FootnoteCollector:
    def __init__(self, enabled: bool = False) -> None:
        self.enabled = enabled
        self.items: list[tuple[str, str]] = []
        self._url_to_idx: dict[str, int] = {}

    def add(self, label: str, url: str) -> int:
        if url in self._url_to_idx:
            return self._url_to_idx[url]
        idx = len(self.items) + 1
        self.items.append((label, url))
        self._url_to_idx[url] = idx
        return idx


def render_inline(text: str, theme: dict[str, str], footnotes: FootnoteCollector) -> str:
    # 1. 先提取行内代码，防止内部字符被二次解析
    tokens: dict[str, str] = {}

    def stash(html_frag: str) -> str:
        key = f"\x00TOK{len(tokens)}\x00"
        tokens[key] = html_frag
        return key

    def replace_code(m: re.Match[str]) -> str:
        code = html.escape(m.group(1))
        frag = (
            f'<span style="font-family:Consolas,Menlo,monospace;font-size:14px;'
            f'background-color:{theme["code_bg"]};color:{theme["code_text"]};'
            f'padding:1px 5px;border-radius:3px;letter-spacing:0;">{code}</span>'
        )
        return stash(frag)

    s = re.sub(r"`([^`]+)`", replace_code, text)

    # 2. 提取图片 ![alt](url)
    def replace_img(m: re.Match[str]) -> str:
        alt = html.escape(m.group(1).strip())
        url = html.escape(m.group(2).strip(), quote=True)
        caption = (
            f'<span style="display:block;font-size:12px;color:{theme["muted"]};margin-top:6px;">{alt}</span>'
            if alt else ""
        )
        frag = (
            f'<span style="display:block;text-align:center;margin:16px 0;">'
            f'<img src="{url}" alt="{alt}" style="max-width:100%;height:auto;border-radius:6px;" />'
            f"{caption}</span>"
        )
        return stash(frag)

    s = re.sub(r"!\[([^\]]*)\]\((https?://[^)\s]+)\)", replace_img, s)

    # 3. 提取链接 [label](url)
    def replace_link(m: re.Match[str]) -> str:
        raw_label = m.group(1).strip()
        raw_url = m.group(2).strip()
        esc_label = html.escape(raw_label)
        esc_url = html.escape(raw_url, quote=True)
        if footnotes.enabled:
            idx = footnotes.add(raw_label, raw_url)
            frag = (
                f'<span style="color:{theme["accent"]};border-bottom:1px dashed {theme["accent_border"]};">'
                f'{esc_label}</span>'
                f'<sup style="font-size:11px;color:{theme["accent"]};margin-left:1px;">[{idx}]</sup>'
            )
        else:
            frag = esc_label
        return stash(frag)

    s = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", replace_link, s)

    # 4. 转义剩余 HTML 特殊字符
    s = html.escape(s)

    # 5. 美化可信度标签徽章
    for pattern, label, style in BADGE_RULES:
        s = re.sub(
            pattern,
            lambda m, _label=label, _style=style: stash(f'<span style="{_style}">{_label}</span>'),
            s,
        )

    # 6. 粗体、斜体、删除线
    s = re.sub(
        r"\*\*(.+?)\*\*",
        rf'<strong style="font-weight:700;color:{theme["heading"]};">\1</strong>',
        s,
    )
    s = re.sub(r"~~(.+?)~~", r'<del style="color:#9ca3af;">\1</del>', s)
    s = re.sub(r"(?<!\*)\*([^*]+?)\*(?!\*)", r'<em style="font-style:italic;">\1</em>', s)

    # 7. 还原占位符
    for key, val in tokens.items():
        s = s.replace(key, val)
    return s


def is_table_sep(line: str) -> bool:
    stripped = line.strip().strip("|")
    if not stripped:
        return False
    cells = [c.strip() for c in stripped.split("|")]
    return all(bool(re.fullmatch(r":?-{3,}:?", c)) for c in cells)


def split_table_row(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def extract_meta_block(md_text: str) -> tuple[str, str]:
    pattern = re.compile(
        r"<!--\s*wechat-meta-start\s*-->(.*?)<!--\s*wechat-meta-end\s*-->",
        re.DOTALL | re.IGNORECASE,
    )
    m = pattern.search(md_text)
    if not m:
        return "", md_text
    meta = m.group(1).strip()
    before = md_text[: m.start()].rstrip()
    after = md_text[m.end() :].lstrip()
    body = f"{before}\n\n{after}" if (before and after) else (after or before)
    return meta, body


def extract_post_block(md_text: str) -> tuple[str, str]:
    pattern = re.compile(
        r"<!--\s*wechat-post-start\s*-->(.*?)<!--\s*wechat-post-end\s*-->",
        re.DOTALL | re.IGNORECASE,
    )
    m = pattern.search(md_text)
    if not m:
        return "", md_text
    post = m.group(1).replace("\r\n", "\n").replace("\r", "\n").strip()
    before = md_text[: m.start()].rstrip()
    after = md_text[m.end() :].lstrip()
    body = f"{before}\n\n{after}" if (before and after) else (after or before)
    return post, body


def split_post_paragraphs(post_text: str) -> list[str]:
    normalized = post_text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return []
    blocks = re.split(r"\n\s*\n+", normalized)
    paragraphs: list[str] = []
    for blk in blocks:
        lines = [ln.strip() for ln in blk.split("\n") if ln.strip()]
        if lines:
            paragraphs.append("\n".join(lines))
    return paragraphs


def render_inline_media_strip(media_list: list[dict[str, object]]) -> str:
    """在对应新闻条目下方渲染仅用于预览参考的配图区（复制正文时自动剔除，支持单图/多图）。"""
    if not media_list:
        return ""
    is_single = len(media_list) == 1
    grid_cls = "inline-media-grid inline-media-grid-single" if is_single else "inline-media-grid"
    cards: list[str] = []
    for mi in media_list:
        fname = html.escape(str(mi["file"]))
        href = html.escape(str(mi["href"]))
        src_txt = html.escape(str(mi.get("source") or ""))
        badge = html.escape(str(mi["badge"]))
        badge_cls = "media-badge media-badge-shot" if mi.get("is_shot") else "media-badge"
        cards.append(
            '<div class="inline-media-card">'
            f'<a class="inline-media-thumb-link" href="{href}" target="_blank" title="点击新窗口查看大图：{fname}">'
            f'<img class="inline-media-thumb" src="{href}" alt="{fname}" loading="lazy" />'
            "</a>"
            '<div class="inline-media-meta">'
            f'<span class="inline-media-fname">{fname}</span>'
            f'<span class="{badge_cls}">{badge}</span>'
            "</div>"
            f'<div class="inline-media-src" title="{src_txt}">来源：{src_txt}</div>'
            "</div>"
        )
    count_label = f"{len(media_list)} 张" if len(media_list) > 1 else "1 张"
    return (
        '<div class="inline-media-strip" data-no-copy="1">'
        f'<div class="inline-media-head">📷 可选配图（{count_label} · 仅预览定位，复制正文时自动跳过）</div>'
        f'<div class="{grid_cls}">{"".join(cards)}</div>'
        "</div>"
    )


def markdown_to_wechat_html(
    md_text: str,
    theme: dict[str, str],
    use_footnotes: bool,
    media_by_index: dict[int, list[dict[str, object]]] | None = None,
) -> str:
    footnotes = FootnoteCollector(enabled=use_footnotes)
    lines = md_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    open_card = False
    card_type: str | None = None
    section_item_count = 0
    article_item_index = 0
    active_item_index: int | None = None
    media_lookup = media_by_index or {}

    def flush_item_media() -> None:
        nonlocal active_item_index
        if active_item_index is not None:
            imgs = media_lookup.get(active_item_index)
            if imgs:
                out.append(render_inline_media_strip(imgs))
            active_item_index = None

    def close_card() -> None:
        nonlocal open_card, card_type
        flush_item_media()
        if open_card:
            out.append("</section>")
            open_card = False
            card_type = None

    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        stripped = line.strip()

        if not stripped:
            i += 1
            continue

        # HTML 注释跳过
        if stripped.startswith("<!--") and stripped.endswith("-->"):
            i += 1
            continue

        # 围栏代码块
        if stripped.startswith("```"):
            code_lines: list[str] = []
            i += 1
            while i < n and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1
            code_esc = html.escape("\n".join(code_lines))
            out.append(
                f'<pre style="margin:14px 0;padding:12px 14px;border-radius:6px;'
                f'background-color:{theme["code_bg"]};color:{theme["code_text"]};'
                f'font-family:Consolas,Menlo,monospace;font-size:13px;line-height:1.6;'
                f'overflow-x:auto;white-space:pre-wrap;word-break:break-word;box-sizing:border-box;">'
                f"<code>{code_esc}</code></pre>"
            )
            continue

        # 分隔线
        if re.fullmatch(r"(?:-{3,}|\*{3,}|_{3,})", stripped):
            out.append(
                f'<section style="margin:22px 0;border-top:1px solid {theme["divider"]};height:1px;"></section>'
            )
            i += 1
            continue

        # 标题
        hm = re.match(r"^(#{1,4})\s+(.+)$", stripped)
        if hm:
            level = len(hm.group(1))
            raw_title = hm.group(2).strip()
            content = render_inline(raw_title, theme, footnotes)
            if level == 1:
                close_card()
                section_item_count = 0
                out.append(
                    f'<section style="margin:8px 0 20px;font-size:24px;font-weight:700;'
                    f'line-height:1.4;color:{theme["heading"]};letter-spacing:0.4px;">'
                    f"{content}</section>"
                )
            elif level == 2:
                close_card()
                section_item_count = 0
                if raw_title in ("重点速览", "今日重点"):
                    out.append(
                        '<section style="margin:20px 0 30px;padding:18px 18px 12px;'
                        'background-color:#fef2f2;border:1px solid #fecaca;'
                        'border-top:4px solid #dc2626;border-radius:8px;box-sizing:border-box;">'
                    )
                    out.append(
                        f'<section style="margin:0 0 10px;padding-bottom:9px;'
                        f'border-bottom:1px dashed #fca5a5;'
                        f'font-size:18px;font-weight:700;line-height:1.4;'
                        f'color:#b91c1c;letter-spacing:0.6px;">◆ {content}</section>'
                    )
                    open_card = True
                    card_type = "highlight"
                elif raw_title in ("其它", "其他"):
                    out.append(
                        '<section style="margin:34px 0 20px;padding:18px 18px 8px;'
                        'background-color:#f8fafc;border:1px solid #e2e8f0;'
                        'border-top:3px solid #64748b;border-radius:8px;box-sizing:border-box;">'
                    )
                    out.append(
                        f'<section style="margin:0 0 12px;padding-bottom:9px;'
                        f'border-bottom:1px solid #e2e8f0;font-size:18px;font-weight:700;'
                        f'line-height:1.4;color:#475569;letter-spacing:0.6px;">{content}'
                        '<span style="font-size:12px;font-weight:500;color:#64748b;'
                        'background-color:#e2e8f0;padding:1px 7px;border-radius:3px;'
                        'margin-left:8px;vertical-align:2px;letter-spacing:0.2px;">行业延伸</span></section>'
                    )
                    open_card = True
                    card_type = "other"
                elif raw_title == "社区反馈":
                    out.append(
                        '<section style="margin:22px 0 18px;padding:18px 18px 8px;'
                        'background-color:#f5f3ff;border:1px solid #ddd6fe;'
                        'border-top:3px solid #7c3aed;border-radius:8px;box-sizing:border-box;">'
                    )
                    out.append(
                        f'<section style="margin:0 0 12px;padding-bottom:9px;'
                        f'border-bottom:1px solid #ddd6fe;font-size:18px;font-weight:700;'
                        f'line-height:1.4;color:#5b21b6;letter-spacing:0.6px;">{content}'
                        '<span style="font-size:12px;font-weight:500;color:#6d28d9;'
                        'background-color:#ede9fe;padding:1px 7px;border-radius:3px;'
                        'margin-left:8px;vertical-align:2px;letter-spacing:0.2px;">跨模型观察</span></section>'
                    )
                    open_card = True
                    card_type = "community"
                else:
                    out.append(
                        f'<section style="margin:32px 0 14px;padding:1px 0 7px 11px;'
                        f'border-left:4px solid {theme["accent"]};'
                        f'border-bottom:1px solid {theme["divider"]};'
                        f'font-size:18px;font-weight:700;line-height:1.4;'
                        f'color:{theme["heading"]};letter-spacing:0.4px;box-sizing:border-box;">{content}</section>'
                    )
            elif level == 3:
                flush_item_media()
                section_item_count += 1
                article_item_index += 1
                active_item_index = article_item_index
                if section_item_count > 1:
                    sep_color = (
                        "#dde3ec" if card_type == "other"
                        else "#e4dcfe" if card_type == "community"
                        else theme["divider"]
                    )
                    spacing_css = f"margin:20px 0 6px;padding-top:16px;border-top:1px dashed {sep_color};"
                else:
                    spacing_css = "margin:12px 0 6px;"
                out.append(
                    f'<section id="item-{article_item_index:02d}" style="{spacing_css}font-size:17px;font-weight:700;'
                    f'line-height:1.5;letter-spacing:0.3px;color:{theme["heading"]};'
                    f'text-align:left;word-break:break-word;overflow-wrap:break-word;">{content}</section>'
                )
            else:
                out.append(
                    f'<section style="margin:14px 0 6px;font-size:15px;font-weight:700;'
                    f'line-height:1.5;letter-spacing:0.3px;color:{theme["muted"]};">{content}</section>'
                )
            i += 1
            continue

        # 引用块（顶部圆点图例栏/旧版日期+图例渲染为无灰条极简头栏；以 ⚠️ 开头渲染为浅琥珀色警示条）
        if stripped.startswith(">"):
            q_lines: list[str] = []
            while i < n and lines[i].strip().startswith(">"):
                q_lines.append(re.sub(r"^>\s?", "", lines[i].strip()))
                i += 1
            non_empty_q = [ql.strip() for ql in q_lines if ql.strip()]
            first_q = non_empty_q[0] if non_empty_q else ""
            is_date_header = bool(re.fullmatch(r"\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日", first_q))
            is_legend_only = (
                len(non_empty_q) == 1
                and len(re.findall(r"[🟢🟡🟠🟣🔵]", first_q)) >= 2
                and len(first_q) <= 60
            )
            if is_date_header:
                date_html = (
                    f'<p style="margin:0 0 8px;font-size:16px;font-weight:700;'
                    f'line-height:1.4;color:{theme["heading"]};letter-spacing:0.5px;">'
                    f"{html.escape(first_q)}</p>"
                )
                rest_html = "".join(
                    f'<p style="margin:0;font-size:13px;line-height:1.6;letter-spacing:0.4px;color:{theme["muted"]};">'
                    f"{render_inline(ql, theme, footnotes)}</p>"
                    for ql in non_empty_q[1:]
                )
                out.append(
                    f'<section style="margin:0 0 18px;padding:2px 0 12px;'
                    f'border-bottom:1px solid {theme["divider"]};">{date_html}{rest_html}</section>'
                )
                continue
            if is_legend_only:
                legend_html = (
                    f'<p style="margin:0;font-size:13px;line-height:1.6;letter-spacing:0.4px;color:{theme["muted"]};">'
                    f"{render_inline(first_q, theme, footnotes)}</p>"
                )
                out.append(
                    f'<section style="margin:0 0 18px;padding:2px 0 10px;'
                    f'border-bottom:1px solid {theme["divider"]};">{legend_html}</section>'
                )
                continue
            is_warn = first_q.startswith(("⚠️", "⚠"))
            q_bg = "#fffbeb" if is_warn else theme["quote_bg"]
            q_border = "#f59e0b" if is_warn else theme["quote_border"]
            q_color = "#92400e" if is_warn else theme["muted"]
            q_font = "14px" if is_warn else "15px"
            q_paras = [
                f'<p style="margin:4px 0;font-size:{q_font};line-height:1.75;letter-spacing:0.4px;color:{q_color};">'
                f"{render_inline(ql, theme, footnotes)}</p>"
                for ql in non_empty_q
            ]
            out.append(
                f'<blockquote style="margin:12px 0 16px;padding:10px 14px;'
                f'background-color:{q_bg};border-left:3px solid {q_border};'
                f'border-radius:0 6px 6px 0;box-sizing:border-box;">{"".join(q_paras)}</blockquote>'
            )
            continue

        # 表格
        if "|" in stripped and i + 1 < n and is_table_sep(lines[i + 1]):
            headers = split_table_row(lines[i])
            i += 2
            rows: list[list[str]] = []
            while i < n and "|" in lines[i] and lines[i].strip():
                rows.append(split_table_row(lines[i]))
                i += 1
            th_html = "".join(
                f'<th style="padding:8px 10px;border:1px solid {theme["divider"]};'
                f'background-color:{theme["table_head"]};font-size:14px;font-weight:700;'
                f'text-align:left;color:{theme["heading"]};">'
                f"{render_inline(h, theme, footnotes)}</th>"
                for h in headers
            )
            tr_html_list = []
            for row in rows:
                padded = row + [""] * max(0, len(headers) - len(row))
                tds = "".join(
                    f'<td style="padding:8px 10px;border:1px solid {theme["divider"]};'
                    f'font-size:14px;line-height:1.65;color:{theme["text"]};">'
                    f"{render_inline(c, theme, footnotes)}</td>"
                    for c in padded[: len(headers)]
                )
                tr_html_list.append(f"<tr>{tds}</tr>")
            out.append(
                f'<table style="width:100%;border-collapse:collapse;margin:16px 0;">'
                f'<thead><tr>{th_html}</tr></thead>'
                f'<tbody>{"".join(tr_html_list)}</tbody></table>'
            )
            continue

        # 无序列表（在重点速览卡片内渲染为深红关键词高亮 + 细分隔线）
        if re.match(r"^[-*+]\s+", stripped):
            raw_items: list[str] = []
            while i < n and re.match(r"^[-*+]\s+", lines[i].strip()):
                raw_items.append(re.sub(r"^[-*+]\s+", "", lines[i].strip()))
                i += 1
            if card_type == "highlight":
                hl_theme = {**theme, "heading": "#b91c1c"}
                rows_html: list[str] = []
                total_hl = len(raw_items)
                for idx, item_text in enumerate(raw_items, 1):
                    body_html = render_inline(item_text, hl_theme, footnotes)
                    border_css = "border-bottom:1px solid #fee2e2;" if idx < total_hl else ""
                    rows_html.append(
                        f'<p style="margin:0;padding:10px 0;{border_css}'
                        f'font-size:15px;font-weight:500;line-height:1.78;'
                        f'letter-spacing:0.5px;color:{theme["text"]};'
                        f'text-align:left;word-break:break-word;overflow-wrap:break-word;">'
                        f"{body_html}</p>"
                    )
                out.append(f'<section style="margin:2px 0 4px;">{"".join(rows_html)}</section>')
            else:
                items_html = [
                    f'<li style="margin:7px 0;font-size:16px;line-height:1.8;'
                    f'letter-spacing:0.6px;color:{theme["text"]};text-align:left;'
                    f'word-break:break-word;overflow-wrap:break-word;">'
                    f"{render_inline(it, theme, footnotes)}</li>"
                    for it in raw_items
                ]
                out.append(f'<ul style="margin:10px 0 16px;padding-left:22px;">{"".join(items_html)}</ul>')
            continue

        # 有序列表
        if re.match(r"^\d+\.\s+", stripped):
            items_html = []
            while i < n and re.match(r"^\d+\.\s+", lines[i].strip()):
                item_text = re.sub(r"^\d+\.\s+", "", lines[i].strip())
                items_html.append(
                    f'<li style="margin:7px 0;font-size:16px;line-height:1.8;'
                    f'letter-spacing:0.6px;color:{theme["text"]};text-align:left;'
                    f'word-break:break-word;overflow-wrap:break-word;">'
                    f"{render_inline(item_text, theme, footnotes)}</li>"
                )
                i += 1
            out.append(f'<ol style="margin:10px 0 16px;padding-left:22px;">{"".join(items_html)}</ol>')
            continue

        # 单条新闻信息源元信息行（如 `**信息源**：[来源](url)` 或 `📌 **信息源**：...`）
        if re.match(r"^(?:📌\s*)?(?:\*\*)?信息源(?:\*\*)?[：:]", stripped):
            out.append(
                f'<p style="margin:-2px 0 10px;padding:4px 10px;'
                f'background-color:{theme["quote_bg"]};border-radius:4px;'
                f'font-size:13px;line-height:1.6;color:{theme["muted"]};">'
                f"{render_inline(stripped, theme, footnotes)}</p>"
            )
            i += 1
            continue

        # 普通段落
        p_lines = [stripped]
        i += 1
        while i < n:
            nxt = lines[i].strip()
            if (
                not nxt
                or nxt.startswith(("#", ">", "```", "<!--"))
                or re.match(r"^(?:📌\s*)?(?:\*\*)?信息源(?:\*\*)?[：:]", nxt)
                or re.match(r"^[-*+]\s+", nxt)
                or re.match(r"^\d+\.\s+", nxt)
                or re.fullmatch(r"(?:-{3,}|\*{3,}|_{3,})", nxt)
            ):
                break
            p_lines.append(nxt)
            i += 1
        para_html = "<br />".join(render_inline(pl, theme, footnotes) for pl in p_lines)
        out.append(
            f'<p style="margin:0 0 14px;font-size:16px;line-height:1.8;'
            f'letter-spacing:0.6px;color:{theme["text"]};text-align:left;'
            f'word-break:break-word;overflow-wrap:break-word;">'
            f"{para_html}</p>"
        )

    close_card()

    # 文末自动生成参考信源脚注
    if footnotes.enabled and footnotes.items:
        fn_rows = []
        for idx, (label, url) in enumerate(footnotes.items, 1):
            fn_rows.append(
                f'<p style="margin:3px 0;font-size:12px;line-height:1.6;'
                f'color:{theme["muted"]};word-break:break-all;">'
                f'[{idx}] {html.escape(label)}：{html.escape(url)}</p>'
            )
        out.append(
            f'<section style="margin:28px 0 8px;padding:12px 14px;'
            f'background-color:{theme["quote_bg"]};border-radius:6px;'
            f'border-top:2px solid {theme["divider"]};box-sizing:border-box;">'
            f'<p style="margin:0 0 8px;font-size:13px;font-weight:700;color:{theme["heading"]};">'
            f"参考信源（可复制链接在浏览器查看）</p>"
            f'{"".join(fn_rows)}</section>'
        )

    return (
        f'<section id="wechat-content" style="font-family:{FONT_STACK};'
        f'color:{theme["text"]};font-size:16px;line-height:1.8;'
        f'letter-spacing:0.6px;padding:4px 2px;box-sizing:border-box;">'
        f'{"".join(out)}</section>'
    )


def count_chars(text: str) -> int:
    plain = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
    plain = re.sub(r"<!--.*?-->", "", plain, flags=re.DOTALL)
    plain = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", plain)
    cjk = len(re.findall(r"[\u4e00-\u9fff]", plain))
    words = len(re.findall(r"[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*", plain))
    return cjk + words


def collect_media_gallery(day_dir: Path) -> list[dict[str, object]]:
    """扫描同目录 images/ 下按成稿编号归档的原图与截图，仅用于预览页折叠展示，不进入正文。"""
    images_dir = day_dir / "images"
    if not images_dir.is_dir():
        return []
    manifest_map: dict[str, dict[str, object]] = {}
    file_source_map: dict[str, str] = {}
    manifest_path = day_dir / "media_manifest.json"
    if manifest_path.is_file():
        try:
            mdata = json.loads(manifest_path.read_text(encoding="utf-8"))
            for it in mdata.get("items") or []:
                code = str(it.get("code") or "").strip()
                if code:
                    manifest_map[code] = {
                        "section": str(it.get("section") or ""),
                        "title": str(it.get("title") or ""),
                        "highlight": bool(it.get("highlight")),
                    }
                for d in it.get("downloaded") or []:
                    fn = str(d.get("file") or "")
                    u = str(d.get("url") or "")
                    if fn and u:
                        h = (urllib.parse.urlsplit(u).netloc or "").lower()
                        h = h[4:] if h.startswith("www.") else h
                        kind = str(d.get("kind") or "原图")
                        file_source_map[fn] = f"{h} · {kind}" if h else kind
                for s in it.get("screenshots") or []:
                    fn = str(s.get("file") or "")
                    if fn:
                        file_source_map[fn] = f"浏览器截图 · {s.get('tag', 'shot')}"
        except Exception:
            pass

    exts = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".avif"}
    files = [p for p in images_dir.iterdir() if p.is_file() and p.suffix.lower() in exts]

    def sort_key(p: Path) -> tuple[int, int, str]:
        m = re.match(r"^(\d+)-(\d+)$", p.stem)
        if m:
            return (int(m.group(1)), 0, f"{int(m.group(2)):04d}")
        m2 = re.match(r"^(\d+)-(.+)$", p.stem)
        if m2:
            return (int(m2.group(1)), 1, m2.group(2).lower())
        return (99999, 2, p.name.lower())

    files.sort(key=sort_key)
    items: list[dict[str, object]] = []
    for p in files:
        m = re.match(r"^(\d+)-(.+)$", p.stem)
        code = m.group(1) if m else ""
        suffix = m.group(2) if m else ""
        is_shot = bool(suffix and not suffix.isdigit())
        meta = manifest_map.get(code) or {}
        sec = str(meta.get("section") or "")
        ttl = str(meta.get("title") or "")
        caption = f"{sec} · {ttl}" if (sec and ttl) else (ttl or p.stem)
        items.append({
            "file": p.name,
            "href": "images/" + urllib.parse.quote(p.name),
            "code": code,
            "index": int(code) if code.isdigit() else 0,
            "is_shot": is_shot,
            "badge": "截图" if is_shot else "原图",
            "caption": caption,
            "source": file_source_map.get(p.name, "浏览器截图" if is_shot else "本地图片"),
            "highlight": bool(meta.get("highlight")),
        })
    return items


def group_media_by_index(media_items: list[dict[str, object]]) -> dict[int, list[dict[str, object]]]:
    grouped: dict[int, list[dict[str, object]]] = {}
    for mi in media_items:
        idx = int(mi.get("index") or 0)
        if idx > 0:
            grouped.setdefault(idx, []).append(mi)
    return grouped


def collect_cover_previews(day_dir: Path) -> list[dict[str, object]]:
    """收集同目录下的 cover.png（2.35:1 头图）与 cover-1x1.png（1:1 小图）供预览页展示。"""
    specs = [
        ("cover.png", "首条大图 · 2.35:1", "cover-wide"),
        ("cover-1x1.png", "分享小图 · 1:1", "cover-square"),
    ]
    previews: list[dict[str, object]] = []
    for fname, label, cls in specs:
        p = day_dir / fname
        if not p.is_file():
            continue
        size_kb = max(1, round(p.stat().st_size / 1024))
        dim_str = ""
        try:
            from PIL import Image  # type: ignore
            with Image.open(p) as im:
                dim_str = f"{im.width}×{im.height}"
        except Exception:
            pass
        previews.append({
            "file": fname,
            "href": urllib.parse.quote(fname),
            "label": label,
            "cls": cls,
            "meta": f"{dim_str} · {size_kb} KB" if dim_str else f"{size_kb} KB",
        })
    return previews


def parse_meta_sections(meta_md: str) -> dict[str, object]:
    """解析 wechat-meta 中的备选标题列表、公众号摘要与其余辅助说明。"""
    titles: list[dict[str, str]] = []
    summary_lines: list[str] = []
    other_lines: list[str] = []

    section = "other"
    for raw_line in meta_md.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        s = raw_line.strip()
        if s.startswith("【备选标题"):
            section = "titles"
            continue
        if s.startswith("【公众号摘要"):
            section = "summary"
            continue
        if s.startswith("【"):
            section = "other"
            other_lines.append(raw_line)
            continue

        if section == "titles":
            if not s:
                continue
            m = re.match(r"^(?:\d+[.、]|[-*+])\s*(?:[（(]([^）)]{1,12})[）)]\s*)?(.+)$", s)
            if m:
                titles.append({
                    "tag": (m.group(1) or "").strip(),
                    "text": m.group(2).strip(),
                })
            else:
                titles.append({"tag": "", "text": s})
        elif section == "summary":
            if s:
                summary_lines.append(s)
        else:
            other_lines.append(raw_line)

    summary = " ".join(summary_lines).strip()
    other_text = "\n".join(other_lines).strip()
    return {
        "titles": titles,
        "summary": summary,
        "other": other_text,
    }


def render_meta_card(meta_md: str) -> str:
    if not meta_md:
        return ""
    parsed = parse_meta_sections(meta_md)
    titles: list[dict[str, str]] = parsed["titles"]  # type: ignore[assignment]
    summary: str = str(parsed["summary"] or "")
    other: str = str(parsed["other"] or "")

    # 若不是标准结构（无备选标题也无摘要），退回原始 <pre>
    if not titles and not summary:
        meta_esc = html.escape(meta_md)
        return (
            '<div class="meta-card">'
            '<div class="meta-title">📝 发布辅助信息（不会被一键复制进正文）</div>'
            f'<pre class="meta-body">{meta_esc}</pre>'
            "</div>"
        )

    parts: list[str] = ['<div class="meta-card">', '<div class="meta-title">📝 发布辅助信息（点右侧按钮直接复制，不会混入正文）</div>']

    if titles:
        rows: list[str] = []
        for idx, t in enumerate(titles, 1):
            t_text = t["text"]
            t_tag = t["tag"]
            t_len = len(t_text)
            len_cls = "meta-len meta-len-over" if t_len > 64 else "meta-len"
            tag_html = f'<span class="meta-tag">{html.escape(t_tag)}</span>' if t_tag else ""
            rows.append(
                '<div class="meta-title-row">'
                '<div class="meta-title-main">'
                f'<span class="meta-idx">{idx}.</span>'
                f"{tag_html}"
                f'<span class="meta-title-text">{html.escape(t_text)}</span>'
                f'<span class="{len_cls}" title="微信标题上限 64 字">{t_len}字</span>'
                "</div>"
                f'<button class="meta-copy-btn" type="button" data-copy-text="{html.escape(t_text, quote=True)}">复制标题</button>'
                "</div>"
            )
        parts.append('<div class="meta-group-label">备选标题</div>')
        parts.append(f'<div class="meta-title-list">{"".join(rows)}</div>')

    if summary:
        s_len = len(summary)
        s_cls = "meta-len meta-len-over" if s_len > 120 else "meta-len"
        parts.append('<div class="meta-group-label">公众号摘要</div>')
        parts.append(
            '<div class="meta-summary-box">'
            f'<div class="meta-summary-text">{html.escape(summary)} <span class="{s_cls}" title="微信摘要上限 120 字">{s_len}字</span></div>'
            f'<button class="meta-copy-btn" type="button" data-copy-text="{html.escape(summary, quote=True)}">复制摘要</button>'
            "</div>"
        )

    if other:
        parts.append(
            '<details class="meta-notes">'
            "<summary>查看封面与选题备注</summary>"
            f'<pre class="meta-body">{html.escape(other)}</pre>'
            "</details>"
        )

    parts.append("</div>")
    return "".join(parts)


def render_lint_banner(lint_result: object | None) -> str:
    """仅当规范质检发现硬违规 ERROR 时，在预览页顶部展示醒目提示（绝不混入正文复制）。"""
    if lint_result is None:
        return ""
    err_cnt = int(getattr(lint_result, "error_count", 0))
    if err_cnt <= 0:
        return ""
    issues = [iss for iss in getattr(lint_result, "issues", []) if getattr(iss, "severity", "") == "ERROR"]
    scope_map = {"meta": "meta", "post": "贴图", "body": "正文"}
    rows: list[str] = []
    for iss in issues[:12]:
        sc = scope_map.get(getattr(iss, "scope", ""), getattr(iss, "scope", ""))
        ln = int(getattr(iss, "line", 0))
        loc = f"L{ln}" if ln > 0 else "全局"
        msg = html.escape(str(getattr(iss, "message", "")))
        rows.append(f"<li><strong>[{html.escape(sc)} {loc}]</strong> {msg}</li>")
    more = f"<li>……另有 {len(issues) - 12} 条请查看终端质检报告</li>" if len(issues) > 12 else ""
    return (
        '<div class="lint-card">'
        f'<div class="lint-title">⚠️ 规范质检发现 {err_cnt} 处硬违规（请修正 article.md 后重跑渲染，本提示不会混入正文）</div>'
        f'<ul class="lint-list">{"".join(rows)}{more}</ul>'
        "</div>"
    )


def render_cover_card(cover_previews: list[dict[str, object]] | None) -> str:
    if not cover_previews:
        return ""
    cards: list[str] = []
    for cv in cover_previews:
        fname = html.escape(str(cv["file"]))
        href = html.escape(str(cv["href"]))
        label = html.escape(str(cv["label"]))
        meta = html.escape(str(cv["meta"]))
        cls = html.escape(str(cv["cls"]))
        cards.append(
            f'<div class="cover-item {cls}">'
            f'<a class="cover-thumb-link" href="{href}" target="_blank" title="点击新窗口查看高清封面：{fname}">'
            f'<img class="cover-thumb" src="{href}" alt="{fname}" loading="lazy" />'
            "</a>"
            '<div class="cover-meta">'
            f'<span class="cover-fname">{fname}</span>'
            f'<span class="cover-badge">{label}</span>'
            "</div>"
            f'<div class="cover-sub">{meta}</div>'
            "</div>"
        )
    return (
        '<details class="cover-card">'
        f'<summary class="cover-summary">🎨 当日公众号封面预览（已就绪 {len(cover_previews)} 张 · 点击展开核对日期与排版）</summary>'
        '<div class="cover-tip">提示：首条大图上传 <code>cover.png</code>；分享小图/次条可直接用 <code>cover-1x1.png</code>（或在微信 1:1 裁切框中将 <code>cover.png</code> 左移居中）。</div>'
        f'<div class="cover-grid">{"".join(cards)}</div>'
        "</details>"
    )


def wrap_preview_page(
    title: str,
    meta_md: str,
    content_html: str,
    char_count: int,
    post_md: str = "",
    media_items: list[dict[str, object]] | None = None,
    cover_previews: list[dict[str, object]] | None = None,
    lint_result: object | None = None,
) -> str:
    read_min = max(1, round(char_count / 400))
    lint_section = render_lint_banner(lint_result)
    meta_section = render_meta_card(meta_md)
    cover_section = render_cover_card(cover_previews)

    post_section = ""
    post_paragraphs = split_post_paragraphs(post_md)
    if post_paragraphs:
        post_plain = "\n\n".join(post_paragraphs)
        post_len = len(post_plain)
        is_over = post_len > 1000
        count_cls = "post-count post-count-over" if is_over else "post-count"
        warn_badge = (
            f'<span class="post-warn">超出 {post_len - 1000} 字</span>'
            if is_over
            else ""
        )
        para_tags = "".join(
            "<p>" + "<br />".join(html.escape(ln) for ln in p.split("\n")) + "</p>"
            for p in post_paragraphs
        )
        post_section = (
            '<div class="post-card">'
            '<div class="post-header">'
            '<div class="post-title-wrap">'
            '<span class="post-title">🖼️ 公众号贴图文案（口语版）</span>'
            f'<span class="{count_cls}">{post_len} / 1000 字</span>'
            f"{warn_badge}"
            "</div>"
            '<div class="post-actions">'
            '<button class="post-copy-btn" id="copyPostBtn" type="button">一键复制贴图文案</button>'
            '<button class="post-sub-btn" id="copyPostPlainBtn" type="button">复制纯文本</button>'
            '<button class="post-sub-btn" id="selectPostBtn" type="button">全选</button>'
            "</div>"
            "</div>"
            f'<div class="post-body" id="wechat-post-content">{para_tags}</div>'
            '<div class="post-tip">提示：本区块不会随正文一起复制；字数统计含标点、空格与段间空行。默认写入带空行段落的富文本，若微信贴图框粘贴后空行翻倍或丢失，改点「复制纯文本」。</div>'
            "</div>"
        )

    media_section = ""
    if media_items:
        cards: list[str] = []
        for mi in media_items:
            fname = html.escape(str(mi["file"]))
            href = html.escape(str(mi["href"]))
            cap = html.escape(str(mi["caption"]))
            src_txt = html.escape(str(mi.get("source") or ""))
            badge = html.escape(str(mi["badge"]))
            badge_cls = "media-badge media-badge-shot" if mi.get("is_shot") else "media-badge"
            star = '<span class="media-star" title="重点条目">★</span>' if mi.get("highlight") else ""
            idx_num = int(mi.get("index") or 0)
            jump_link = (
                f'<a class="media-jump" href="#item-{idx_num:02d}" title="跳到正文对应新闻">定位</a>'
                if idx_num > 0
                else ""
            )
            cards.append(
                '<div class="media-item">'
                f'<a class="media-thumb-link" href="{href}" target="_blank" title="点击查看大图：{fname}">'
                f'<img class="media-thumb" src="{href}" alt="{fname}" loading="lazy" />'
                "</a>"
                '<div class="media-meta">'
                f'<span class="media-fname">{star}{fname}</span>'
                f'<span class="media-meta-right">{jump_link}<span class="{badge_cls}">{badge}</span></span>'
                "</div>"
                f'<div class="media-cap" title="{cap}">{cap}</div>'
                f'<div class="media-src" title="{src_txt}">来源：{src_txt}</div>'
                "</div>"
            )
        shot_cnt = sum(1 for mi in media_items if mi.get("is_shot"))
        orig_cnt = len(media_items) - shot_cnt
        stat_str = f"原图 {orig_cnt} 张" + (f" · 截图 {shot_cnt} 张" if shot_cnt else "")
        media_section = (
            '<details class="media-card">'
            f'<summary class="media-summary">📷 当日配图与截图总览（共 {len(media_items)} 张 · {stat_str}，已直接排在对应新闻下方，点击展开快速索引）</summary>'
            '<div class="media-tip">提示：所有配图均已内联显示在正文对应新闻下方，且<strong>复制正文时自动跳过</strong>。确认要用的图片请从 <code>images/</code> 目录按文件名拖入公众号对应位置（完整映射见 <code>images/INDEX.md</code>）。</div>'
            f'<div class="media-grid">{"".join(cards)}</div>'
            "</details>"
        )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{html.escape(title)} — 公众号排版预览</title>
  <style>
    body {{
      margin: 0;
      padding: 24px 16px 64px;
      background: #f3f4f6;
      font-family: {FONT_STACK};
      color: #1f2937;
    }}
    .toolbar {{
      max-width: 677px;
      margin: 0 auto 16px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      flex-wrap: wrap;
      background: #ffffff;
      padding: 12px 16px;
      border-radius: 10px;
      box-shadow: 0 1px 3px rgba(0,0,0,0.08);
      position: sticky;
      top: 12px;
      z-index: 10;
    }}
    .stats {{ font-size: 13px; color: #6b7280; }}
    .btn-group {{ display: flex; gap: 8px; flex-wrap: wrap; }}
    .copy-btn {{
      border: none;
      background: #07c160;
      color: #ffffff;
      font-size: 14px;
      font-weight: 600;
      padding: 9px 16px;
      border-radius: 7px;
      cursor: pointer;
    }}
    .copy-btn:hover {{ background: #06ad56; }}
    .select-btn {{
      border: 1px solid #d1d5db;
      background: #f9fafb;
      color: #374151;
      font-size: 13px;
      font-weight: 500;
      padding: 9px 12px;
      border-radius: 7px;
      cursor: pointer;
    }}
    .select-btn:hover {{ background: #f3f4f6; }}
    .copy-tip {{
      width: 100%;
      font-size: 12px;
      color: #6b7280;
      margin-top: -2px;
    }}
    .lint-card {{
      max-width: 677px;
      margin: 0 auto 16px;
      background: #fef2f2;
      border: 1px solid #fecaca;
      border-left: 4px solid #dc2626;
      border-radius: 10px;
      padding: 12px 16px;
      box-sizing: border-box;
    }}
    .lint-title {{ font-size: 13px; font-weight: 700; color: #991b1b; margin-bottom: 6px; }}
    .lint-list {{ margin: 0; padding-left: 18px; font-size: 12px; line-height: 1.65; color: #7f1d1d; }}
    .meta-card {{
      max-width: 677px;
      margin: 0 auto 16px;
      background: #fffbeb;
      border: 1px solid #fde68a;
      border-radius: 10px;
      padding: 14px 18px;
      box-sizing: border-box;
    }}
    .meta-title {{ font-size: 13px; font-weight: 700; color: #92400e; margin-bottom: 10px; }}
    .meta-group-label {{
      font-size: 12px;
      font-weight: 700;
      color: #b45309;
      margin: 10px 0 6px;
    }}
    .meta-title-list {{ display: flex; flex-direction: column; gap: 6px; }}
    .meta-title-row, .meta-summary-box {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      background: #ffffff;
      border: 1px solid #fde68a;
      border-radius: 7px;
      padding: 7px 10px;
    }}
    .meta-title-main {{
      display: flex;
      align-items: baseline;
      flex-wrap: wrap;
      gap: 6px;
      font-size: 13px;
      line-height: 1.55;
      color: #451a03;
      min-width: 0;
    }}
    .meta-idx {{ font-weight: 700; color: #b45309; }}
    .meta-tag {{
      font-size: 11px;
      font-weight: 600;
      color: #92400e;
      background: #fef3c7;
      padding: 1px 6px;
      border-radius: 4px;
      flex-shrink: 0;
    }}
    .meta-title-text {{ word-break: break-word; }}
    .meta-summary-text {{
      font-size: 13px;
      line-height: 1.6;
      color: #451a03;
      word-break: break-word;
    }}
    .meta-len {{
      font-size: 11px;
      font-weight: 600;
      color: #78716c;
      background: #f5f5f4;
      padding: 1px 6px;
      border-radius: 999px;
      white-space: nowrap;
      flex-shrink: 0;
    }}
    .meta-len-over {{ color: #b91c1c; background: #fee2e2; }}
    .meta-copy-btn {{
      border: 1px solid #f59e0b;
      background: #fffbeb;
      color: #92400e;
      font-size: 12px;
      font-weight: 600;
      padding: 5px 10px;
      border-radius: 6px;
      cursor: pointer;
      white-space: nowrap;
      flex-shrink: 0;
    }}
    .meta-copy-btn:hover {{ background: #fef3c7; }}
    .meta-notes {{
      margin-top: 10px;
      font-size: 12px;
      color: #92400e;
    }}
    .meta-notes summary {{ cursor: pointer; font-weight: 600; user-select: none; }}
    .meta-body {{
      margin: 6px 0 0;
      white-space: pre-wrap;
      font-family: inherit;
      font-size: 12px;
      line-height: 1.6;
      color: #451a03;
    }}
    .cover-card {{
      max-width: 677px;
      margin: 0 auto 16px;
      background: #faf5ff;
      border: 1px solid #e9d5ff;
      border-radius: 10px;
      padding: 12px 18px;
      box-sizing: border-box;
    }}
    .cover-summary {{
      font-size: 13px;
      font-weight: 700;
      color: #6b21a8;
      cursor: pointer;
      user-select: none;
    }}
    .cover-tip {{
      margin: 8px 0 10px;
      font-size: 12px;
      line-height: 1.5;
      color: #7e22ce;
    }}
    .cover-tip code {{
      font-family: Consolas, Menlo, monospace;
      background: #f3e8ff;
      padding: 1px 4px;
      border-radius: 3px;
    }}
    .cover-grid {{
      display: grid;
      grid-template-columns: 2fr 1fr;
      gap: 12px;
      align-items: start;
    }}
    @media (max-width: 560px) {{
      .cover-grid {{ grid-template-columns: 1fr; }}
    }}
    .cover-item {{
      background: #ffffff;
      border: 1px solid #e9d5ff;
      border-radius: 8px;
      overflow: hidden;
    }}
    .cover-thumb-link {{
      display: flex;
      align-items: center;
      justify-content: center;
      background: #f8fafc;
      height: 168px;
      overflow: hidden;
      border-bottom: 1px solid #f3e8ff;
    }}
    .cover-thumb {{
      max-width: 100%;
      max-height: 100%;
      width: auto;
      height: auto;
      object-fit: contain;
      display: block;
    }}
    .cover-meta {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
      padding: 6px 9px 2px;
    }}
    .cover-fname {{
      font-family: Consolas, Menlo, monospace;
      font-size: 12px;
      font-weight: 700;
      color: #1f2937;
    }}
    .cover-badge {{
      font-size: 10px;
      font-weight: 600;
      color: #6b21a8;
      background: #f3e8ff;
      padding: 1px 6px;
      border-radius: 999px;
      white-space: nowrap;
    }}
    .cover-sub {{
      padding: 0 9px 7px;
      font-size: 11px;
      color: #6b7280;
    }}
    .post-card {{
      max-width: 677px;
      margin: 0 auto 16px;
      background: #f0f9ff;
      border: 1px solid #bae6fd;
      border-radius: 10px;
      padding: 14px 18px;
      box-sizing: border-box;
    }}
    .post-header {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      flex-wrap: wrap;
      margin-bottom: 10px;
    }}
    .post-title-wrap {{
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }}
    .post-title {{ font-size: 13px; font-weight: 700; color: #0c4a6e; }}
    .post-count {{
      font-size: 12px;
      font-weight: 600;
      color: #0369a1;
      background: #e0f2fe;
      padding: 2px 8px;
      border-radius: 999px;
    }}
    .post-count-over {{
      color: #b91c1c;
      background: #fee2e2;
    }}
    .post-warn {{
      font-size: 12px;
      font-weight: 700;
      color: #ffffff;
      background: #dc2626;
      padding: 2px 8px;
      border-radius: 999px;
    }}
    .post-actions {{ display: flex; gap: 6px; flex-wrap: wrap; }}
    .post-copy-btn {{
      border: none;
      background: #0284c7;
      color: #ffffff;
      font-size: 13px;
      font-weight: 600;
      padding: 6px 12px;
      border-radius: 6px;
      cursor: pointer;
    }}
    .post-copy-btn:hover {{ background: #0369a1; }}
    .post-sub-btn {{
      border: 1px solid #7dd3fc;
      background: #ffffff;
      color: #0369a1;
      font-size: 12px;
      font-weight: 500;
      padding: 6px 10px;
      border-radius: 6px;
      cursor: pointer;
    }}
    .post-sub-btn:hover {{ background: #e0f2fe; }}
    .post-body {{
      background: #ffffff;
      border: 1px solid #e0f2fe;
      border-radius: 8px;
      padding: 12px 14px;
      font-size: 14px;
      line-height: 1.75;
      color: #1e293b;
      word-break: break-word;
      overflow-wrap: break-word;
    }}
    .post-body p {{ margin: 0 0 12px; }}
    .post-body p:last-child {{ margin-bottom: 0; }}
    .post-tip {{
      margin-top: 8px;
      font-size: 12px;
      line-height: 1.5;
      color: #0369a1;
    }}
    .media-card {{
      max-width: 677px;
      margin: 0 auto 16px;
      background: #f0fdf4;
      border: 1px solid #bbf7d0;
      border-radius: 10px;
      padding: 12px 18px;
      box-sizing: border-box;
    }}
    .media-summary {{
      font-size: 13px;
      font-weight: 700;
      color: #166534;
      cursor: pointer;
      user-select: none;
    }}
    .media-tip {{
      margin: 8px 0 10px;
      font-size: 12px;
      line-height: 1.5;
      color: #15803d;
    }}
    .media-tip code {{
      font-family: Consolas, Menlo, monospace;
      background: #dcfce7;
      padding: 1px 4px;
      border-radius: 3px;
    }}
    .media-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(185px, 1fr));
      gap: 10px;
    }}
    .media-item {{
      background: #ffffff;
      border: 1px solid #dcfce7;
      border-radius: 8px;
      overflow: hidden;
      display: flex;
      flex-direction: column;
    }}
    .media-thumb-link {{
      display: block;
      height: 112px;
      background: #f3f4f6;
      overflow: hidden;
    }}
    .media-thumb {{
      width: 100%;
      height: 100%;
      object-fit: cover;
      display: block;
    }}
    .media-meta {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
      padding: 6px 8px 2px;
    }}
    .media-fname {{
      font-family: Consolas, Menlo, monospace;
      font-size: 12px;
      font-weight: 700;
      color: #1f2937;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }}
    .media-star {{ color: #d97706; margin-right: 3px; }}
    .media-badge {{
      font-size: 10px;
      font-weight: 600;
      color: #166534;
      background: #dcfce7;
      padding: 1px 6px;
      border-radius: 999px;
      flex-shrink: 0;
    }}
    .media-badge-shot {{
      color: #1d4ed8;
      background: #dbeafe;
    }}
    .media-cap {{
      padding: 0 8px 2px;
      font-size: 11px;
      line-height: 1.4;
      color: #4b5563;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }}
    .media-src {{
      padding: 0 8px 7px;
      font-size: 10px;
      line-height: 1.3;
      color: #6b7280;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }}
    .media-meta-right {{
      display: inline-flex;
      align-items: center;
      gap: 5px;
      flex-shrink: 0;
    }}
    .media-jump {{
      font-size: 10px;
      font-weight: 600;
      color: #15803d;
      text-decoration: none;
      padding: 1px 5px;
      border-radius: 4px;
      background: #ecfdf5;
      border: 1px solid #bbf7d0;
    }}
    .media-jump:hover {{ background: #dcfce7; }}
    .inline-media-strip {{
      margin: 2px 0 14px;
      padding: 10px 12px 12px;
      background: #f0fdf4;
      border: 1px dashed #86efac;
      border-radius: 8px;
      box-sizing: border-box;
      user-select: none;
      -webkit-user-select: none;
    }}
    .inline-media-head {{
      font-size: 12px;
      font-weight: 600;
      line-height: 1.4;
      letter-spacing: 0.2px;
      color: #166534;
      margin-bottom: 8px;
    }}
    .inline-media-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
      gap: 10px;
    }}
    .inline-media-grid-single {{
      grid-template-columns: minmax(0, 440px);
    }}
    .inline-media-card {{
      background: #ffffff;
      border: 1px solid #dcfce7;
      border-radius: 7px;
      overflow: hidden;
      display: flex;
      flex-direction: column;
    }}
    .inline-media-thumb-link {{
      display: flex;
      align-items: center;
      justify-content: center;
      background: #f8fafc;
      min-height: 120px;
      max-height: 240px;
      overflow: hidden;
      border-bottom: 1px solid #f1f5f9;
    }}
    .inline-media-grid-single .inline-media-thumb-link {{
      max-height: 280px;
    }}
    .inline-media-thumb {{
      max-width: 100%;
      max-height: 240px;
      width: auto;
      height: auto;
      object-fit: contain;
      display: block;
    }}
    .inline-media-grid-single .inline-media-thumb {{
      max-height: 280px;
    }}
    .inline-media-meta {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
      padding: 6px 9px 2px;
    }}
    .inline-media-fname {{
      font-family: Consolas, Menlo, monospace;
      font-size: 12px;
      font-weight: 700;
      letter-spacing: 0;
      color: #1f2937;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }}
    .inline-media-src {{
      padding: 0 9px 7px;
      font-size: 11px;
      line-height: 1.35;
      letter-spacing: 0.1px;
      color: #6b7280;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }}
    [id^="item-"] {{
      scroll-margin-top: 96px;
    }}
    .paper {{
      max-width: 677px;
      margin: 0 auto;
      background: #ffffff;
      padding: 28px 26px 36px;
      border-radius: 10px;
      box-shadow: 0 2px 8px rgba(0,0,0,0.06);
      box-sizing: border-box;
    }}
  </style>
</head>
<body>
  <div class="toolbar">
    <div class="stats">约 <strong>{char_count}</strong> 字 · 预计阅读 <strong>{read_min}</strong> 分钟</div>
    <div class="btn-group">
      <button class="copy-btn" id="copyBtn" type="button">一键复制正文到公众号</button>
      <button class="select-btn" id="selectBtn" type="button">全选正文（手动 Ctrl+C）</button>
    </div>
    <div class="copy-tip">提示：请用 Chrome / Edge 打开本页，在公众号后台「<strong>写新文章</strong>」（非图片/小绿书）正文区按 <strong>Ctrl+V</strong> 粘贴。</div>
  </div>
  {lint_section}
  {meta_section}
  {cover_section}
  {post_section}
  {media_section}
  <main class="paper">
    {content_html}
  </main>
  <script>
    const btn = document.getElementById('copyBtn');
    const selectBtn = document.getElementById('selectBtn');
    const el = document.getElementById('wechat-content');

    let internalCopying = false;

    function stripPreviewNodes(root) {{
      root.querySelectorAll('[data-no-copy="1"]').forEach((node) => node.remove());
      root.querySelectorAll('[id]').forEach((node) => node.removeAttribute('id'));
      return root;
    }}

    function extractCleanPlainText(node) {{
      const host = document.createElement('div');
      host.style.cssText = 'position:fixed;left:-99999px;top:0;opacity:0;pointer-events:none;';
      host.appendChild(node.cloneNode(true));
      document.body.appendChild(host);
      try {{
        return host.innerText.trim();
      }} finally {{
        document.body.removeChild(host);
      }}
    }}

    function buildCleanWechatPayload() {{
      // 剔除所有文内配图预览块与锚点 id，确保写入剪贴板的富文本与纯文本均不含预览图片
      const clone = el.cloneNode(true);
      clone.removeAttribute('id');
      stripPreviewNodes(clone);
      return {{
        html: clone.outerHTML,
        plain: extractCleanPlainText(clone),
        clone,
      }};
    }}

    function copyViaCopyEvent(htmlStr, plainStr) {{
      let wrote = false;
      const onCopy = (e) => {{
        if (!e.clipboardData) return;
        e.preventDefault();
        if (htmlStr !== null && htmlStr !== undefined) {{
          e.clipboardData.setData('text/html', htmlStr);
        }}
        e.clipboardData.setData('text/plain', plainStr);
        wrote = true;
      }};
      internalCopying = true;
      document.addEventListener('copy', onCopy, true);
      const ta = document.createElement('textarea');
      ta.value = plainStr;
      ta.setAttribute('readonly', '');
      ta.style.cssText = 'position:fixed;left:-9999px;top:0;opacity:0;';
      document.body.appendChild(ta);
      ta.focus();
      ta.select();
      try {{
        document.execCommand('copy');
      }} finally {{
        document.body.removeChild(ta);
        document.removeEventListener('copy', onCopy, true);
        internalCopying = false;
      }}
      return wrote;
    }}

    function selectArticleNode() {{
      const range = document.createRange();
      range.selectNode(el);
      const sel = window.getSelection();
      sel.removeAllRanges();
      sel.addRange(range);
    }}

    // 拦截手动 Ctrl+C（含点击「全选正文」后的复制），同样自动剥离文内配图预览块
    document.addEventListener('copy', (e) => {{
      if (internalCopying || !e.clipboardData) return;
      const sel = window.getSelection();
      if (!sel || sel.isCollapsed || sel.rangeCount === 0) return;
      const range = sel.getRangeAt(0);
      const common = range.commonAncestorContainer;
      const touchesArticle =
        el.contains(common) ||
        (common.nodeType === 1 && common.contains(el)) ||
        (typeof sel.containsNode === 'function' && sel.containsNode(el, true));
      if (!touchesArticle) return;

      const frag = range.cloneContents();
      const wholeArticle = frag.querySelector && frag.querySelector('#wechat-content');
      if (wholeArticle) {{
        const payload = buildCleanWechatPayload();
        e.preventDefault();
        e.clipboardData.setData('text/html', payload.html);
        e.clipboardData.setData('text/plain', payload.plain);
        return;
      }}

      const wrapper = document.createElement('section');
      const baseStyle = el.getAttribute('style');
      if (baseStyle) wrapper.setAttribute('style', baseStyle);
      wrapper.appendChild(frag);
      stripPreviewNodes(wrapper);
      e.preventDefault();
      e.clipboardData.setData('text/html', wrapper.outerHTML);
      e.clipboardData.setData('text/plain', extractCleanPlainText(wrapper));
    }});

    btn.addEventListener('click', async () => {{
      const payload = buildCleanWechatPayload();
      const htmlStr = payload.html;
      const plainStr = payload.plain;
      let ok = false;

      // 1. 优先在安全上下文使用标准 ClipboardItem API 写入原始 text/html
      if (window.isSecureContext && navigator.clipboard && window.ClipboardItem) {{
        try {{
          const htmlBlob = new Blob([htmlStr], {{ type: 'text/html' }});
          const textBlob = new Blob([plainStr], {{ type: 'text/plain' }});
          await navigator.clipboard.write([new ClipboardItem({{ 'text/html': htmlBlob, 'text/plain': textBlob }})]);
          ok = true;
        }} catch (_) {{
          ok = false;
        }}
      }}

      // 2. 本地 file:// 页面走 copy 事件直接写入原始 text/html（同 mdnice / doocs-md 方案）
      if (!ok) {{
        try {{
          ok = copyViaCopyEvent(htmlStr, plainStr);
        }} catch (_) {{
          ok = false;
        }}
      }}

      // 3. 兜底：离屏挂载剔除配图后的干净节点并执行选区复制
      if (!ok) {{
        const host = document.createElement('div');
        host.style.cssText = 'position:fixed;left:-99999px;top:0;opacity:0;';
        host.appendChild(payload.clone);
        document.body.appendChild(host);
        try {{
          internalCopying = true;
          const range = document.createRange();
          range.selectNode(payload.clone);
          const sel = window.getSelection();
          sel.removeAllRanges();
          sel.addRange(range);
          ok = document.execCommand('copy');
          sel.removeAllRanges();
        }} catch (_) {{
          ok = false;
        }} finally {{
          internalCopying = false;
          document.body.removeChild(host);
        }}
      }}

      if (ok) {{
        btn.textContent = '已复制正文（不含预览图）！去公众号 Ctrl+V';
        setTimeout(() => {{ btn.textContent = '一键复制正文到公众号'; }}, 2800);
      }} else {{
        selectArticleNode();
        alert('浏览器拦截了自动复制，已帮你全选正文，直接按 Ctrl+C（也会自动跳过预览图）再去公众号 Ctrl+V 即可。');
      }}
    }});

    selectBtn.addEventListener('click', () => {{
      selectArticleNode();
      selectBtn.textContent = '已全选，请按 Ctrl+C';
      setTimeout(() => {{ selectBtn.textContent = '全选正文（手动 Ctrl+C）'; }}, 2600);
    }});

    const postEl = document.getElementById('wechat-post-content');
    const copyPostBtn = document.getElementById('copyPostBtn');
    const copyPostPlainBtn = document.getElementById('copyPostPlainBtn');
    const selectPostBtn = document.getElementById('selectPostBtn');

    if (postEl && copyPostBtn && copyPostPlainBtn && selectPostBtn) {{
      function getPostParagraphs() {{
        return Array.from(postEl.querySelectorAll('p'))
          .map((p) => ({{
            html: p.innerHTML.trim(),
            text: p.innerText.replace(/\\r\\n/g, '\\n').replace(/\\r/g, '\\n').trim(),
          }}))
          .filter((item) => item.text.length > 0);
      }}

      function selectPostNode() {{
        const range = document.createRange();
        range.selectNodeContents(postEl);
        const sel = window.getSelection();
        sel.removeAllRanges();
        sel.addRange(range);
      }}

      copyPostBtn.addEventListener('click', async () => {{
        const items = getPostParagraphs();
        const postHtml = items.map((it) => '<p>' + it.html + '</p>').join('<p><br></p>');
        const postPlain = items.map((it) => it.text.replace(/\\n/g, '\\r\\n')).join('\\r\\n\\r\\n');
        let ok = false;

        if (window.isSecureContext && navigator.clipboard && window.ClipboardItem) {{
          try {{
            const htmlBlob = new Blob([postHtml], {{ type: 'text/html' }});
            const textBlob = new Blob([postPlain], {{ type: 'text/plain' }});
            await navigator.clipboard.write([new ClipboardItem({{ 'text/html': htmlBlob, 'text/plain': textBlob }})]);
            ok = true;
          }} catch (_) {{
            ok = false;
          }}
        }}

        if (!ok) {{
          try {{
            ok = copyViaCopyEvent(postHtml, postPlain);
          }} catch (_) {{
            ok = false;
          }}
        }}

        if (!ok) {{
          try {{
            selectPostNode();
            ok = document.execCommand('copy');
            window.getSelection().removeAllRanges();
          }} catch (_) {{
            ok = false;
          }}
        }}

        if (ok) {{
          copyPostBtn.textContent = '已复制贴图文案！去 Ctrl+V';
          setTimeout(() => {{ copyPostBtn.textContent = '一键复制贴图文案'; }}, 2600);
        }} else {{
          selectPostNode();
          alert('浏览器拦截了自动复制，已帮你全选贴图文案，直接按 Ctrl+C 即可。');
        }}
      }});

      copyPostPlainBtn.addEventListener('click', async () => {{
        const items = getPostParagraphs();
        const postPlain = items.map((it) => it.text.replace(/\\n/g, '\\r\\n')).join('\\r\\n\\r\\n');
        let ok = false;

        if (window.isSecureContext && navigator.clipboard && navigator.clipboard.writeText) {{
          try {{
            await navigator.clipboard.writeText(postPlain);
            ok = true;
          }} catch (_) {{
            ok = false;
          }}
        }}

        if (!ok) {{
          try {{
            ok = copyViaCopyEvent(null, postPlain);
          }} catch (_) {{
            ok = false;
          }}
        }}

        if (ok) {{
          copyPostPlainBtn.textContent = '已复制纯文本';
          setTimeout(() => {{ copyPostPlainBtn.textContent = '复制纯文本'; }}, 2400);
        }} else {{
          selectPostNode();
          alert('浏览器拦截了自动复制，已帮你全选贴图文案，直接按 Ctrl+C 即可。');
        }}
      }});

      selectPostBtn.addEventListener('click', () => {{
        selectPostNode();
        selectPostBtn.textContent = '已全选';
        setTimeout(() => {{ selectPostBtn.textContent = '全选'; }}, 2200);
      }});
    }}

    document.querySelectorAll('.meta-copy-btn[data-copy-text]').forEach((copyBtn) => {{
      const origLabel = copyBtn.textContent;
      copyBtn.addEventListener('click', async () => {{
        const txt = copyBtn.getAttribute('data-copy-text') || '';
        let ok = false;
        if (window.isSecureContext && navigator.clipboard && navigator.clipboard.writeText) {{
          try {{
            await navigator.clipboard.writeText(txt);
            ok = true;
          }} catch (_) {{
            ok = false;
          }}
        }}
        if (!ok) {{
          try {{
            ok = copyViaCopyEvent(null, txt);
          }} catch (_) {{
            ok = false;
          }}
        }}
        if (ok) {{
          copyBtn.textContent = '已复制 ✓';
          setTimeout(() => {{ copyBtn.textContent = origLabel; }}, 2000);
        }} else {{
          alert('自动复制被拦截，请手动选中复制。');
        }}
      }});
    }});
  </script>
</body>
</html>
"""


def infer_article_date(input_path: Path, body_md: str) -> str:
    """优先从路径中的 YYYY-MM-DD 推断日期，其次从正文顶部中文日期提取，最后回退今天。"""
    for part in reversed(input_path.resolve().parts):
        m = re.search(r"(\d{4}-\d{2}-\d{2})", part)
        if m:
            try:
                return dt.date.fromisoformat(m.group(1)).isoformat()
            except ValueError:
                pass
    m_cn = re.search(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", body_md[:400])
    if m_cn:
        try:
            return dt.date(int(m_cn.group(1)), int(m_cn.group(2)), int(m_cn.group(3))).isoformat()
        except ValueError:
            pass
    return dt.date.today().isoformat()


def maybe_generate_cover(
    date_str: str,
    cover_out: Path,
    title: str = "AI 早报",
    square: bool = True,
) -> None:
    """调用同目录 generate_cover.py 自动生成当日 1800×766（2.35:1）头图与 900×900（1:1）小图；缺少 Pillow 时仅提示不中断 HTML 输出。"""
    cover_script = Path(__file__).resolve().parent / "generate_cover.py"
    if not cover_script.is_file():
        print(f"提示：未找到封面脚本 {cover_script}，跳过封面生成。", file=sys.stderr)
        return
    cmd = [
        sys.executable,
        str(cover_script),
        "--date",
        date_str,
        "--title",
        title,
        "--out",
        str(cover_out),
    ]
    if not square:
        cmd.append("--no-square")
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if res.stdout.strip():
        print(res.stdout.strip())
    if res.returncode != 0:
        err = res.stderr.strip() or f"退出码 {res.returncode}"
        print(f"提示：封面自动生成未完成（不影响 article.html）：{err}", file=sys.stderr)


def build_numbered_markdown(body_md: str) -> tuple[str, int]:
    """按最终成稿 ### 顺序生成带编号终稿 Markdown（编号 [01]..[NN] 与 images/NN-* 严格一一对应，并剔除隐形 HTML 注释）。"""
    lines = body_md.replace("\r\n", "\n").replace("\r", "\n").strip().split("\n")

    in_code = False
    total_items = 0
    for ln in lines:
        s = ln.strip()
        if s.startswith("```"):
            in_code = not in_code
            continue
        if not in_code and re.match(r"^###\s+.+$", s):
            total_items += 1

    width = 3 if total_items >= 100 else 2
    in_code = False
    in_comment = False
    idx = 0
    out_lines: list[str] = []
    for ln in lines:
        s = ln.strip()
        if s.startswith("```"):
            in_code = not in_code
            out_lines.append(ln)
            continue
        if not in_code:
            if in_comment:
                if "-->" in s:
                    in_comment = False
                continue
            if s.startswith("<!--"):
                if "-->" not in s:
                    in_comment = True
                continue
            m = re.match(r"^(###\s+)(?:\[\d+\]\s*)?(.+)$", ln)
            if m:
                idx += 1
                code = f"{idx:0{width}d}"
                out_lines.append(f"{m.group(1)}[{code}] {m.group(2).strip()}")
                continue
        if not s and out_lines and not out_lines[-1].strip():
            continue
        out_lines.append(ln)

    return "\n".join(out_lines).strip() + "\n", idx


def run_optional_lint(article_path: Path, show_times: bool = False) -> object | None:
    """调用同目录 lint_article.py 执行确定性规范质检。"""
    script_dir = str(Path(__file__).resolve().parent)
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    try:
        import lint_article  # type: ignore
    except Exception as exc:
        print(f"提示：未加载规范质检模块 lint_article.py（{exc}），跳过自动质检。", file=sys.stderr)
        return None
    res = lint_article.lint_file(article_path)
    print(lint_article.format_report(res, show_times=show_times))
    return res


def maybe_commit_edition(out_path: Path, db_path: Path | None = None) -> None:
    """渲染 output/<edition_id>/article.html 成功后自动提交该期为 committed，推进去重基准线与 X 水位。
    仅在输出路径位于项目 output/<YYYY-MM-DD[-suffix]>/ 下时触发，避免渲染 examples/ 或测试文件污染正式库。
    """
    resolved_out = out_path.resolve()
    root_dir = Path(__file__).resolve().parent.parent
    output_root = (root_dir / "output").resolve()
    edition_dir = resolved_out.parent
    edition_id = edition_dir.name
    if edition_dir.parent != output_root:
        return
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:-[A-Za-z0-9_]+)?", edition_id):
        return

    script_dir = str(Path(__file__).resolve().parent)
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    try:
        import fetch as fetch_mod  # type: ignore
    except Exception as exc:
        print(f"提示：未加载 fetch.py（{exc}），跳过自动定稿提交。", file=sys.stderr)
        return

    target_db = db_path or fetch_mod.DEFAULT_DB
    info = fetch_mod.commit_edition(target_db, edition_id)
    print(
        f"已定稿提交期次：{info['edition_id']}（状态：committed｜审阅去重 {info['seen_count']} 条｜"
        f"X 水位 {info['x_watermark_count']} 个；如暂不发布可执行 python scripts/fetch.py --uncommit --edition {info['edition_id']}）"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="将 Markdown 渲染为可直接粘贴进公众号的 HTML，并自动执行质检、生成带编号终稿与当日封面")
    parser.add_argument("input", type=Path, help="输入 Markdown 文件路径")
    parser.add_argument("-o", "--output", type=Path, default=None, help="输出 HTML 路径（默认同名 .html）")
    parser.add_argument("--theme", choices=list(THEMES.keys()), default="clean", help="配色主题")
    parser.add_argument("--footnotes", action="store_true", help="开启文末网址脚注（默认关闭，保持版面简洁）")
    parser.add_argument("--no-footnotes", action="store_true", help="（兼容旧参数）关闭文末网址脚注")
    parser.add_argument("--no-lint", action="store_true", help="跳过渲染前自动规范质检")
    parser.add_argument("--strict-lint", action="store_true", help="规范质检存在 ERROR 时中止渲染并返回非零退出码")
    parser.add_argument("--show-times", action="store_true", help="质检报告中同时列出全文相对时间词便于复查")
    parser.add_argument("--no-numbered", action="store_true", help="跳过自动生成带编号终稿 article-numbered.md（默认开启）")
    parser.add_argument("--no-cover", action="store_true", help="跳过自动生成同目录 cover.png 与 cover-1x1.png（默认开启）")
    parser.add_argument("--cover-square", action="store_true", help="（兼容参数）生成 900×900 的 cover-1x1.png（现已默认开启）")
    parser.add_argument("--no-cover-square", action="store_true", help="跳过生成 900×900 的 cover-1x1.png")
    parser.add_argument("--cover-title", default="AI 早报", help="封面卡片主标题（默认：AI 早报）")
    parser.add_argument("--no-commit", action="store_true", help="跳过自动将本期标记为 committed（演习/回放渲染时使用）")
    parser.add_argument("--db", type=Path, default=None, help="指定 SQLite 去重库路径（默认 data/seen.db）")
    args = parser.parse_args()

    if not args.input.exists():
        print(f"错误：找不到输入文件 {args.input}", file=sys.stderr)
        return 1

    lint_result = None
    if not args.no_lint:
        lint_result = run_optional_lint(args.input, show_times=args.show_times)
        if args.strict_lint and lint_result is not None and getattr(lint_result, "error_count", 0) > 0:
            print("错误：--strict-lint 已开启且存在规范硬违规，已中止 HTML 渲染。", file=sys.stderr)
            return 1

    md_raw = args.input.read_text(encoding="utf-8")
    meta_md, body_md = extract_meta_block(md_raw)
    post_md, body_md = extract_post_block(body_md)
    theme = THEMES[args.theme]
    use_footnotes = bool(args.footnotes) and not bool(args.no_footnotes)
    out_path = args.output or args.input.with_suffix(".html")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    # 先生成封面，确保随后的 article.html 能直接内嵌最新封面预览卡
    if not args.no_cover:
        date_str = infer_article_date(args.input, body_md)
        maybe_generate_cover(
            date_str=date_str,
            cover_out=out_path.parent / "cover.png",
            title=args.cover_title,
            square=not bool(args.no_cover_square),
        )

    cover_previews = collect_cover_previews(out_path.parent)
    media_items = collect_media_gallery(out_path.parent)
    media_by_index = group_media_by_index(media_items)
    content_html = markdown_to_wechat_html(
        body_md,
        theme,
        use_footnotes=use_footnotes,
        media_by_index=media_by_index,
    )
    char_count = count_chars(body_md)
    page_html = wrap_preview_page(
        args.input.stem,
        meta_md,
        content_html,
        char_count,
        post_md=post_md,
        media_items=media_items,
        cover_previews=cover_previews,
        lint_result=lint_result,
    )
    out_path.write_text(page_html, encoding="utf-8")

    numbered_info = ""
    if not args.no_numbered:
        numbered_md, numbered_count = build_numbered_markdown(body_md)
        numbered_path = out_path.with_name(f"{args.input.stem}-numbered.md")
        numbered_path.write_text(numbered_md, encoding="utf-8")
        numbered_info = f"；带编号终稿：{numbered_path.name}（{numbered_count} 条）"

    post_info = ""
    if post_md:
        post_len = len("\n\n".join(split_post_paragraphs(post_md)))
        post_info = f"；贴图文案 {post_len} / 1000 字"
        if post_len > 1000:
            print(
                f"警告：贴图文案超出 1000 字限制（当前 {post_len} 字，超出 {post_len - 1000} 字）！",
                file=sys.stderr,
            )
    media_info = f"；配图预览 {len(media_items)} 张" if media_items else ""
    cover_info = f"；封面预览 {len(cover_previews)} 张" if cover_previews else ""
    print(f"已生成公众号排版预览：{out_path}（约 {char_count} 字{post_info}{media_info}{cover_info}{numbered_info}）")
    if not args.no_commit:
        maybe_commit_edition(out_path, db_path=args.db)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
