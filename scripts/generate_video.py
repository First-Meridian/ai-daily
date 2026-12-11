#!/usr/bin/env python3
"""
AI Daily 自动短视频生成脚本（浅色瑞士网格 + 小鲸鱼女仆动效 + 双比例 16:9 / 9:16）。

特点：
  - 零按次 API 费用：edge-tts 免费中文神经配音（含逐词时间戳）+ Pillow/NumPy 30fps 帧渲染 + FFmpeg 硬编 MP4。
  - 一套口播音频与分镜（video_script.json）同时输出：
      * 横屏 16:9（1920×1080，主版：抖音横屏长视频 / B 站 / 公众号视频）
      * 竖屏 9:16（1080×1920，备用：视频号 / 抖音竖屏 / 小红书，自动避让底部与右侧交互区）
  - 视觉延续封面底图基因：浅色瑞士网格 + 蓝红边角块 + 偏移阴影白卡片 + 小鲸鱼女仆实时口型同步/眨眼/浮动 + 配图 Ken Burns 推拉 + 无图条目自动生成高冲击力数据大字卡 + 精准同步字幕 + 柔和无版权轻 BGM。

依赖：
  - Pillow, numpy, edge-tts, ffmpeg（PATH 中可用）

常用命令：
  # 1. 从 article.md 的口语版贴图文案与 images/ 自动生成可编辑分镜脚本
  python scripts/generate_video.py output/2026-12-09/article.md --init

  # 2. 渲染横屏 16:9（默认）
  python scripts/generate_video.py output/2026-12-09/article.md

  # 3. 一次同时输出横屏 16:9 + 竖屏 9:16（复用同一份 TTS 配音）
  python scripts/generate_video.py output/2026-12-09/article.md --ratio both

  # 4. 自定义配音音色、语速或外置 BGM
  python scripts/generate_video.py output/2026-12-09/article.md --voice zh-CN-XiaoyiNeural --rate +8%
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import wave
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont

# Windows 终端 UTF-8 安全输出
for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

ROOT_DIR = Path(__file__).resolve().parent.parent
ASSETS_DIR = ROOT_DIR / "assets"
DEFAULT_CONFIG = ROOT_DIR / "config" / "sources.json"
OUTPUT_DIR = ROOT_DIR / "output"

FONT_CN_CANDIDATES = [
    Path(r"C:\Windows\Fonts\NotoSansSC-VF.ttf"),
    Path(r"C:\Windows\Fonts\msyhbd.ttc"),
    Path(r"C:\Windows\Fonts\msyh.ttc"),
    Path(r"C:\Windows\Fonts\simhei.ttf"),
]
FONT_NUM_CANDIDATES = [
    Path(r"C:\Windows\Fonts\bahnschrift.ttf"),
    Path(r"C:\Windows\Fonts\arialbd.ttf"),
    Path(r"C:\Windows\Fonts\segoeui.ttf"),
]

# 品牌配色（与 cover_template_mascot.png 严格统一）
BG_BASE = (244, 248, 253)
GRID_LINE = (221, 232, 244)
NAVY_DARK = (17, 29, 58)
NAVY_TEXT = (30, 41, 59)
SLATE_MUTED = (95, 111, 134)
SHADOW_COL = (69, 90, 118)
BRAND_RED = (220, 46, 38)
BRAND_BLUE = (30, 96, 226)
WHITE = (255, 255, 255)
DOT_COLORS = [
    (22, 163, 74),    # 绿
    (234, 179, 8),    # 黄
    (234, 88, 12),    # 橙
    (124, 58, 237),   # 紫
]

ACCENT_PALETTE = [
    (220, 46, 38),    # 品牌红
    (30, 96, 226),    # 品牌蓝
    (5, 150, 105),    # 翠绿
    (124, 58, 237),   # 紫
    (217, 119, 6),    # 琥珀橙
    (15, 118, 110),   # 青绿
]

DEFAULT_VOICE = "zh-CN-XiaoyiNeural"
DEFAULT_RATE = "+8%"
DEFAULT_FPS = 30
AUDIO_SR = 24000


def resolve_article_path(target: str) -> Path:
    p = Path(target)
    if p.is_file():
        return p.resolve()
    if p.is_dir():
        cand = p / "article.md"
        if cand.is_file():
            return cand.resolve()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", target.strip()):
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


def load_proxy_from_config(config_path: Path) -> str:
    if config_path.is_file():
        try:
            cfg = json.loads(config_path.read_text(encoding="utf-8"))
            p = str((cfg.get("settings") or {}).get("proxy") or "").strip()
            if p:
                return p
        except Exception:
            pass
    return (os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY") or "").strip()


def find_font(candidates: list[Path]) -> Path:
    for p in candidates:
        if p.is_file():
            return p
    raise FileNotFoundError(f"未找到可用系统字体：{candidates}")


def load_cn_font(size: int, weight: int = 700) -> ImageFont.FreeTypeFont:
    fp = find_font(FONT_CN_CANDIDATES)
    font = ImageFont.truetype(str(fp), size=size)
    try:
        axes = font.get_variation_axes()
        if axes:
            vals = [max(a["minimum"], min(a["maximum"], weight)) if a["name"].decode("utf-8", "ignore").lower() == "weight" else a["default"] for a in axes]
            font.set_variation_by_axes(vals)
    except Exception:
        pass
    return font


def load_num_font(size: int, weight: int = 700, width: int = 88) -> ImageFont.FreeTypeFont:
    fp = find_font(FONT_NUM_CANDIDATES)
    font = ImageFont.truetype(str(fp), size=size)
    try:
        axes = font.get_variation_axes()
        if axes:
            vals = []
            for a in axes:
                name = a["name"].decode("utf-8", "ignore").lower()
                if name == "weight":
                    vals.append(max(a["minimum"], min(a["maximum"], weight)))
                elif name == "width":
                    vals.append(max(a["minimum"], min(a["maximum"], width)))
                else:
                    vals.append(a["default"])
            font.set_variation_by_axes(vals)
    except Exception:
        pass
    return font


def parse_hex_color(hex_str: str, fallback: tuple[int, int, int]) -> tuple[int, int, int]:
    s = (hex_str or "").strip().lstrip("#")
    if len(s) == 6:
        try:
            return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
        except ValueError:
            pass
    return fallback


def rgb_to_hex(rgb: tuple[int, int, int]) -> str:
    return f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}"


def extract_post_paragraphs(article_md: str) -> list[str]:
    m = re.search(
        r"<!--\s*wechat-post-start\s*-->(.*?)<!--\s*wechat-post-end\s*-->",
        article_md,
        flags=re.DOTALL | re.IGNORECASE,
    )
    if not m:
        return []
    raw = m.group(1).replace("\r\n", "\n").replace("\r", "\n").strip()
    if not raw:
        return []
    blocks = re.split(r"\n\s*\n+", raw)
    return [" ".join(ln.strip() for ln in b.split("\n") if ln.strip()) for b in blocks if b.strip()]


def split_sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[。！？；])", text.strip())
    return [p.strip() for p in parts if p.strip()]


def guess_tag_and_headline(para: str, idx: int) -> tuple[str, str, str, str]:
    """从口语段落启发式提炼标签、短标题、核心数据大字与副说明（供 --init 预填，人工或 Agent 可随时精修）。"""
    tag = f"焦点 {idx}"
    for kw, label in [
        ("Google", "Google"),
        ("Nano Banana", "Google"),
        ("Meta", "开源 & 限免"),
        ("Anthropic", "Anthropic"),
        ("Claude", "Anthropic"),
        ("OpenAI", "OpenAI"),
        ("ChatGPT", "OpenAI"),
        ("Kimi", "行业信号"),
        ("OpenRouter", "行业信号"),
        ("阿里", "开源 & 限免"),
        ("沃顿", "社区观察"),
        ("观察", "社区观察"),
    ]:
        if kw.lower() in para.lower():
            tag = label
            break

    # 找第一个醒目的数字指标作 KPI 大字
    kpi = ""
    kpi_sub = ""
    m_num = re.search(
        r"(最高\s*\d+K|\d+(?:,\d+)*\s*(?:万次|小时|个月|天|MB|GB|亿美元|英镑|层)|成本约?减半|免费一周|限免)",
        para,
    )
    if m_num:
        kpi = m_num.group(1).replace(" ", "")

    # 取第一句（去掉口语过渡前缀）作默认标题
    sents = split_sentences(para)
    first = sents[0] if sents else para
    first_clean = re.sub(
        r"^(?:先说最值得上手的|免费和开源这边也有不少看点|行业里还有几个信号|最后是个挺扎心的观察)[：:]\s*",
        "",
        first,
    )
    # 截成简洁标题
    headline = re.split(r"[，,（(]", first_clean)[0].strip("。！？； ")
    if len(headline) > 20:
        headline = headline[:19].rstrip("，、 ") + "…"
    kpi_sub = headline
    return tag, headline or f"AI 动态 #{idx}", kpi, kpi_sub


def auto_bullets_from_para(para: str, max_bullets: int = 3) -> list[str]:
    clean = re.sub(
        r"^(?:先说最值得上手的|免费和开源这边也有不少看点|行业里还有几个信号|最后是个挺扎心的观察)[：:]\s*",
        "",
        para.strip(),
    )
    clauses = [c.strip("。！？；， ") for c in re.split(r"[。；！]", clean) if c.strip("。！？；， ")]
    bullets: list[str] = []
    for cl in clauses:
        if len(cl) > 34:
            # 按逗号取前半段精炼要点
            sub = re.split(r"[，,]", cl)
            acc = sub[0]
            for s in sub[1:]:
                if len(acc) + len(s) + 1 <= 30:
                    acc += "，" + s
                else:
                    break
            cl = acc
        if cl and cl not in bullets:
            bullets.append(cl)
        if len(bullets) >= max_bullets:
            break
    return bullets


def match_images_for_para(para: str, day_dir: Path) -> list[str]:
    """根据 media_manifest.json 自动把已下载的高清原图/截图关联到对应视频段落。"""
    manifest_path = day_dir / "media_manifest.json"
    images_dir = day_dir / "images"
    if not manifest_path.is_file() or not images_dir.is_dir():
        return []
    try:
        mdata = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        return []

    para_low = para.lower()
    matched: list[str] = []
    for it in mdata.get("items") or []:
        files = [
            f["file"]
            for f in (list(it.get("downloaded") or []) + list(it.get("screenshots") or []))
            if f.get("file") and (images_dir / f["file"]).is_file()
        ]
        if not files:
            continue
        # 提取该条目标题与板块里的关键识别词
        sec = (it.get("section") or "").lower()
        title = it.get("title") or ""
        ascii_terms = [t.lower() for t in re.findall(r"[A-Za-z][A-Za-z0-9.-]{2,}", title) if t.lower() not in ("the", "and", "for", "with", "pro", "app", "api")]
        cjk_chunks = re.findall(r"[\u4e00-\u9fff]{2,}", title)
        score = 0
        if sec and sec not in ("其它", "社区反馈") and sec in para_low:
            score += 2
        for t in ascii_terms:
            if t in para_low:
                score += 3
        for ck in cjk_chunks:
            if ck in para:
                score += 2
        if score >= 4:
            for fn in files:
                rel = f"images/{fn}"
                if rel not in matched:
                    matched.append(rel)
    return matched[:2]


def init_video_script(article_path: Path, voice: str, rate: str, force: bool = False) -> Path:
    day_dir = article_path.parent
    script_path = day_dir / "video_script.json"
    if script_path.is_file() and not force:
        return script_path

    date_str = infer_date_from_path(article_path)
    md_text = article_path.read_text(encoding="utf-8")
    paras = extract_post_paragraphs(md_text)
    if not paras:
        raise RuntimeError(f"{article_path} 中未找到 <!-- wechat-post-start --> 口语版贴图文案，请先补全。")

    scenes: list[dict[str, Any]] = []
    # 第 1 段作为开场 Hook（叠加在瑞士网格封面动效上，前 3 秒无冷场！）
    hook_para = paras[0]
    scenes.append({
        "id": "intro",
        "kind": "intro",
        "tag": "AI 早报",
        "accent": rgb_to_hex(BRAND_RED),
        "headline": "今日 AI 重点速览",
        "kpi": date_str[5:].replace("-", "."),
        "kpi_sub": date_str.replace("-", "."),
        "bullets": [],
        "narration": hook_para,
        "images": [],
    })

    for idx, para in enumerate(paras[1:], 1):
        tag, headline, kpi, kpi_sub = guess_tag_and_headline(para, idx)
        accent = rgb_to_hex(ACCENT_PALETTE[(idx - 1) % len(ACCENT_PALETTE)])
        bullets = auto_bullets_from_para(para, max_bullets=3)
        imgs = match_images_for_para(para, day_dir)
        scenes.append({
            "id": f"scene-{idx:02d}",
            "kind": "story",
            "tag": tag,
            "accent": accent,
            "headline": headline,
            "kpi": kpi,
            "kpi_sub": kpi_sub,
            "bullets": bullets,
            "narration": para,
            "images": imgs,
        })

    payload = {
        "date": date_str,
        "title": "AI 早报",
        "voice": voice,
        "rate": rate,
        "fps": DEFAULT_FPS,
        "scenes": scenes,
    }
    script_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return script_path


# ---------------------------------------------------------------------------
# TTS 合成（edge-tts）+ 逐词时间戳 + 字幕切分 + 音频混合
# ---------------------------------------------------------------------------

async def synth_one_scene_tts(
    text: str,
    voice: str,
    rate: str,
    out_mp3: Path,
    proxy: str = "",
) -> list[dict[str, Any]]:
    import edge_tts

    # 优先直连（国内对 Microsoft Edge TTS 通常直连最快），失败再回退代理
    proxies_to_try = [None]
    if proxy:
        proxies_to_try.append(proxy)

    last_err: Exception | None = None
    for prx in proxies_to_try:
        try:
            comm = edge_tts.Communicate(
                text=text,
                voice=voice,
                rate=rate,
                proxy=prx,
                boundary="WordBoundary",
            )
            audio_chunks: list[bytes] = []
            boundaries: list[dict[str, Any]] = []
            async for chunk in comm.stream():
                ctype = chunk.get("type")
                if ctype == "audio":
                    audio_chunks.append(chunk["data"])
                elif ctype in ("WordBoundary", "SentenceBoundary"):
                    boundaries.append({
                        "text": str(chunk.get("text") or ""),
                        "start": float(chunk.get("offset", 0)) / 1e7,
                        "duration": float(chunk.get("duration", 0)) / 1e7,
                    })
            if not audio_chunks:
                raise RuntimeError("edge-tts 返回空音频")
            out_mp3.write_bytes(b"".join(audio_chunks))
            return boundaries
        except Exception as exc:
            last_err = exc
    assert last_err is not None
    raise last_err


def decode_audio_to_float_mono(ffmpeg_bin: str, audio_path: Path, sr: int = AUDIO_SR) -> np.ndarray:
    cmd = [
        ffmpeg_bin,
        "-v", "error",
        "-i", str(audio_path),
        "-ac", "1",
        "-ar", str(sr),
        "-f", "s16le",
        "pipe:1",
    ]
    res = subprocess.run(cmd, capture_output=True, check=True)
    pcm = np.frombuffer(res.stdout, dtype=np.int16).astype(np.float32) / 32768.0
    return pcm


def trim_silence(pcm: np.ndarray, sr: int = AUDIO_SR, pad_head: float = 0.08, pad_tail: float = 0.14) -> tuple[np.ndarray, float]:
    """修剪首尾多余静音并返回裁掉的开头秒数（用于精确校正时间戳）。"""
    if pcm.size == 0:
        return pcm, 0.0
    nz = np.where(np.abs(pcm) > 0.008)[0]
    if nz.size == 0:
        return pcm, 0.0
    s0 = max(0, int(nz[0]) - int(pad_head * sr))
    s1 = min(pcm.size, int(nz[-1]) + int(pad_tail * sr))
    return pcm[s0:s1], s0 / float(sr)


def visual_len(s: str) -> float:
    """估算中英混排视觉字宽（中文 1.0，ASCII 字符 0.55），防止英文模型名被提前截断。"""
    return sum(0.55 if ord(ch) < 128 else 1.0 for ch in s)


def split_phrase_no_word_break(text: str, max_visual: float) -> list[str]:
    """按视觉宽度拆分长句，绝不把英文单词/型号/数字/域名拦腰截断。"""
    tokens = re.findall(r"[A-Za-z0-9._@~/%+-]+|\s+|.", text)
    chunks: list[str] = []
    cur = ""
    for tok in tokens:
        if not cur and tok.isspace():
            continue
        cand = cur + tok
        if cur and visual_len(cand.strip()) > max_visual:
            chunks.append(cur.strip())
            cur = "" if tok.isspace() else tok
        else:
            cur = cand
    if cur.strip():
        chunks.append(cur.strip())
    return chunks


def build_subtitle_cues(
    narration: str,
    boundaries: list[dict[str, Any]],
    scene_start: float,
    scene_dur: float,
    trim_offset: float,
    max_chars: int = 20,
) -> list[dict[str, Any]]:
    """把原句按标点切分成自然短字幕（视觉宽 ≤ max_chars，绝不截断英文单词），优先按 WordBoundary 精确对齐时间。"""
    # 1. 先按标点切成短句（保留括号作为自然停顿参考）
    raw_segs = re.split(r"([，。！？；：、])", narration.strip())
    phrases: list[str] = []
    buf = ""
    for part in raw_segs:
        if not part:
            continue
        if part in "，。！？；：、":
            if buf:
                if part in "！？":
                    buf += part
                phrases.append(buf.strip())
                buf = ""
        else:
            part = part.strip()
            if not part:
                continue
            cand = (buf + " " + part).strip() if (buf and buf[-1].isascii() and part[0].isascii()) else (buf + part)
            if buf and visual_len(cand) <= max_chars:
                buf = cand
            else:
                if buf:
                    phrases.append(buf.strip())
                if visual_len(part) > max_chars + 2:
                    phrases.extend(split_phrase_no_word_break(part, float(max_chars)))
                    buf = ""
                else:
                    buf = part
    if buf.strip():
        phrases.append(buf.strip())

    # 合并过短碎片（视觉宽 <= 4 且合并后 <= max_chars + 2）
    merged: list[str] = []
    for p in phrases:
        if merged and visual_len(p) <= 4.0 and visual_len(merged[-1]) + visual_len(p) + 1 <= max_chars + 2:
            merged[-1] = merged[-1] + "，" + p
        elif merged and visual_len(merged[-1]) <= 4.0 and visual_len(merged[-1]) + visual_len(p) + 1 <= max_chars + 2:
            merged[-1] = merged[-1] + "，" + p
        else:
            merged.append(p)
    phrases = [p for p in merged if p]
    if not phrases:
        return []

    # 2. 用 WordBoundary 把每个短句锚定到真实起止时间
    def norm_alnum(s: str) -> str:
        return re.sub(r"[^\w\u4e00-\u9fff]+", "", s).lower()

    if boundaries:
        # 构造字符级时间线
        char_times: list[tuple[float, float]] = []
        norm_stream = ""
        for b in boundaries:
            nt = norm_alnum(b["text"])
            if not nt:
                continue
            b_start = max(0.0, b["start"] - trim_offset)
            b_dur = max(0.02, b["duration"])
            per_ch = b_dur / len(nt)
            for ci in range(len(nt)):
                char_times.append((b_start + ci * per_ch, b_start + (ci + 1) * per_ch))
            norm_stream += nt

        cues: list[dict[str, Any]] = []
        cursor = 0
        total_norm = len(norm_stream)
        for idx, ph in enumerate(phrases):
            nph = norm_alnum(ph)
            if not nph:
                continue
            pos = norm_stream.find(nph, cursor)
            if pos == -1 and len(nph) >= 3:
                pos = norm_stream.find(nph[:3], cursor)
            if pos != -1 and pos < total_norm:
                end_pos = min(total_norm - 1, pos + len(nph) - 1)
                t0 = char_times[pos][0]
                t1 = char_times[end_pos][1]
                cursor = min(total_norm, end_pos + 1)
            else:
                # 回退按剩余时长比例分配
                t0 = cues[-1]["end"] - scene_start if cues else 0.0
                rem_ratio = len(nph) / max(1, sum(len(norm_alnum(x)) for x in phrases[idx:]))
                t1 = t0 + max(0.4, (scene_dur - t0) * rem_ratio)
            cues.append({
                "text": ph,
                "start": scene_start + max(0.0, min(scene_dur - 0.1, t0)),
                "end": scene_start + max(0.1, min(scene_dur, t1)),
            })

        # 让相邻字幕衔接自然（消除句间空窗闪烁，保证单调不重叠）
        for i in range(len(cues)):
            if i == 0:
                cues[i]["start"] = scene_start
            if i + 1 < len(cues):
                gap = cues[i + 1]["start"] - cues[i]["end"]
                if gap > 0 and gap < 0.45:
                    cues[i]["end"] = cues[i + 1]["start"]
                elif cues[i]["end"] > cues[i + 1]["start"]:
                    cues[i]["end"] = cues[i + 1]["start"]
            else:
                cues[i]["end"] = scene_start + scene_dur
        return cues

    # 无 WordBoundary 时按字数比例兜底
    weights = [max(2, len(p)) for p in phrases]
    total_w = float(sum(weights))
    cues = []
    acc = 0.0
    for p, w in zip(phrases, weights):
        dur = scene_dur * (w / total_w)
        cues.append({"text": p, "start": scene_start + acc, "end": scene_start + acc + dur})
        acc += dur
    return cues


def format_srt_time(sec: float) -> str:
    ms_total = max(0, int(round(sec * 1000)))
    h = ms_total // 3_600_000
    m = (ms_total % 3_600_000) // 60_000
    s = (ms_total % 60_000) // 1000
    ms = ms_total % 1000
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def write_srt(cues: list[dict[str, Any]], srt_path: Path) -> None:
    lines: list[str] = []
    for i, c in enumerate(cues, 1):
        lines.append(str(i))
        lines.append(f"{format_srt_time(c['start'])} --> {format_srt_time(c['end'])}")
        lines.append(c["text"])
        lines.append("")
    srt_path.write_text("\n".join(lines), encoding="utf-8")


def synthesize_soft_bgm(total_samples: int, sr: int = AUDIO_SR) -> np.ndarray:
    """生成一段柔和、清爽、100% 无版权风险的晨间电子钢琴和弦垫音（-24 dB 背景铺底）。"""
    t = np.arange(total_samples, dtype=np.float32) / float(sr)
    # 温暖明快的 Cmaj7 -> Am7 -> Fmaj7 -> G6（每和弦 2.5 秒，10 秒循环）
    chords = [
        [261.63, 329.63, 392.00, 493.88],  # Cmaj7
        [220.00, 261.63, 329.63, 392.00],  # Am7
        [174.61, 220.00, 261.63, 329.63],  # Fmaj7
        [196.00, 246.94, 293.66, 329.63],  # G6
    ]
    chord_dur = 2.5
    chord_samples = int(chord_dur * sr)
    bgm = np.zeros(total_samples, dtype=np.float32)

    idx = 0
    pos = 0
    while pos < total_samples:
        end = min(total_samples, pos + chord_samples)
        n = end - pos
        lt = np.arange(n, dtype=np.float32) / float(sr)
        # 柔和钟琴/电钢包络：快速起音 + 平滑衰减
        env = np.minimum(1.0, lt / 0.08) * np.exp(-lt * 0.65)
        freqs = chords[idx % len(chords)]
        seg = np.zeros(n, dtype=np.float32)
        for fi, f in enumerate(freqs):
            # 轻微错开拨弦（琶音感）
            delay = fi * 0.045
            active = np.maximum(0.0, lt - delay)
            n_env = np.where(lt >= delay, np.minimum(1.0, active / 0.04) * np.exp(-active * 0.85), 0.0)
            seg += (0.22 * np.sin(2.0 * math.pi * f * lt) + 0.05 * np.sin(4.0 * math.pi * f * lt)) * n_env
        # 极轻的半拍空气脉冲
        pulse = 0.05 * np.sin(2.0 * math.pi * (freqs[0] * 0.5) * lt) * env
        bgm[pos:end] = seg + pulse
        pos = end
        idx += 1

    # 归一化到柔和背景音量（约 -24 dB）并做首尾 1.5s 淡入淡出
    peak = float(np.max(np.abs(bgm))) or 1.0
    bgm = (bgm / peak) * 0.065
    fade_n = min(int(1.5 * sr), total_samples // 4)
    if fade_n > 0:
        bgm[:fade_n] *= np.linspace(0.0, 1.0, fade_n, dtype=np.float32)
        bgm[-fade_n:] *= np.linspace(1.0, 0.0, fade_n, dtype=np.float32)
    return bgm


def write_wav_mono(path: Path, samples: np.ndarray, sr: int = AUDIO_SR) -> None:
    clipped = np.clip(samples, -0.98, 0.98)
    int16 = (clipped * 32767.0).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(int16.tobytes())


def build_audio_track(
    script: dict[str, Any],
    day_dir: Path,
    ffmpeg_bin: str,
    proxy: str,
    bgm_mode: str,
    force_tts: bool = False,
) -> dict[str, Any]:
    """为全部分镜合成配音、拼接完整音轨、提取逐帧口型能量与全片字幕。"""
    cache_dir = day_dir / ".video_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    voice = script.get("voice") or DEFAULT_VOICE
    rate = script.get("rate") or DEFAULT_RATE
    fps = int(script.get("fps") or DEFAULT_FPS)

    scenes = script.get("scenes") or []
    gap_between = 0.38     # 场景间自然呼吸停顿
    tail_outro = 1.6       # 片尾定格停留

    voice_parts: list[np.ndarray] = []
    scene_timings: list[dict[str, Any]] = []
    all_cues: list[dict[str, Any]] = []
    cursor_sec = 0.20      # 开场留 0.2s 让标题卡先弹出
    voice_parts.append(np.zeros(int(cursor_sec * AUDIO_SR), dtype=np.float32))

    async def synth_all() -> list[tuple[Path, list[dict[str, Any]]]]:
        results: list[tuple[Path, list[dict[str, Any]]]] = []
        for idx, sc in enumerate(scenes):
            text = (sc.get("narration") or "").strip()
            mp3_path = cache_dir / f"tts_{idx:02d}_{sc['id']}.mp3"
            meta_path = cache_dir / f"tts_{idx:02d}_{sc['id']}.json"
            text_hash = f"{voice}|{rate}|{text}"
            if not force_tts and mp3_path.is_file() and meta_path.is_file():
                try:
                    cached = json.loads(meta_path.read_text(encoding="utf-8"))
                    if cached.get("key") == text_hash:
                        results.append((mp3_path, cached.get("boundaries") or []))
                        continue
                except Exception:
                    pass
            bounds = await synth_one_scene_tts(text, voice=voice, rate=rate, out_mp3=mp3_path, proxy=proxy)
            meta_path.write_text(
                json.dumps({"key": text_hash, "boundaries": bounds}, ensure_ascii=False),
                encoding="utf-8",
            )
            results.append((mp3_path, bounds))
        return results

    tts_outputs = asyncio.run(synth_all())

    for idx, (sc, (mp3_path, bounds)) in enumerate(zip(scenes, tts_outputs)):
        raw_pcm = decode_audio_to_float_mono(ffmpeg_bin, mp3_path, sr=AUDIO_SR)
        pcm, trim_off = trim_silence(raw_pcm, sr=AUDIO_SR)
        dur = pcm.size / float(AUDIO_SR)

        sc_start = cursor_sec
        sc_end = cursor_sec + dur
        cues = build_subtitle_cues(
            sc.get("narration") or "",
            bounds,
            scene_start=sc_start,
            scene_dur=dur,
            trim_offset=trim_off,
            max_chars=21,
        )
        all_cues.extend(cues)

        scene_timings.append({
            "scene_index": idx,
            "id": sc["id"],
            "start": sc_start,
            "end": sc_end + (gap_between if idx + 1 < len(scenes) else 0.0),
            "speech_end": sc_end,
            "duration": dur,
        })

        voice_parts.append(pcm)
        cursor_sec = sc_end
        if idx + 1 < len(scenes):
            voice_parts.append(np.zeros(int(gap_between * AUDIO_SR), dtype=np.float32))
            cursor_sec += gap_between

    # 片尾收束定格
    outro_start = cursor_sec
    voice_parts.append(np.zeros(int(tail_outro * AUDIO_SR), dtype=np.float32))
    total_dur = cursor_sec + tail_outro

    voice_wave = np.concatenate(voice_parts)
    # 规范化人声响度（清晰饱满不破音）
    v_peak = float(np.max(np.abs(voice_wave))) or 1.0
    voice_wave = voice_wave * (0.86 / v_peak)

    # 计算逐帧（30 fps）人声 RMS 能量（0..1）用于实时驱动小鲸鱼口型与律动！
    total_frames = int(math.ceil(total_dur * fps))
    spf = AUDIO_SR / float(fps)
    rms_env = np.zeros(total_frames, dtype=np.float32)
    for fi in range(total_frames):
        s0 = int(fi * spf)
        s1 = min(voice_wave.size, int((fi + 1) * spf))
        if s1 > s0:
            rms_env[fi] = float(np.sqrt(np.mean(voice_wave[s0:s1] ** 2)))
    # 适度平滑 + 归一化（95 分位映射为 1.0）
    p95 = float(np.percentile(rms_env[rms_env > 0.01], 92)) if np.any(rms_env > 0.01) else 0.15
    rms_norm = np.clip(rms_env / max(0.05, p95), 0.0, 1.0)

    # 混合轻 BGM
    mixed = voice_wave.copy()
    if bgm_mode != "none":
        if bgm_mode == "auto":
            bgm = synthesize_soft_bgm(voice_wave.size, sr=AUDIO_SR)
        else:
            bgm_path = Path(bgm_mode)
            if bgm_path.is_file():
                raw_bgm = decode_audio_to_float_mono(ffmpeg_bin, bgm_path, sr=AUDIO_SR)
                if raw_bgm.size < voice_wave.size:
                    reps = math.ceil(voice_wave.size / max(1, raw_bgm.size))
                    raw_bgm = np.tile(raw_bgm, reps)
                bgm = raw_bgm[: voice_wave.size]
                bp = float(np.max(np.abs(bgm))) or 1.0
                bgm = (bgm / bp) * 0.08
            else:
                bgm = synthesize_soft_bgm(voice_wave.size, sr=AUDIO_SR)
        mixed = np.tanh((voice_wave + bgm) * 1.05) * 0.96

    wav_path = cache_dir / "mixed_audio.wav"
    write_wav_mono(wav_path, mixed, sr=AUDIO_SR)
    srt_path = day_dir / "subtitles.srt"
    write_srt(all_cues, srt_path)

    return {
        "wav_path": wav_path,
        "srt_path": srt_path,
        "total_dur": total_dur,
        "total_frames": total_frames,
        "outro_start": outro_start,
        "scene_timings": scene_timings,
        "cues": all_cues,
        "rms_norm": rms_norm,
    }


# ---------------------------------------------------------------------------
# 画面绘制引擎（16:9 横屏 + 9:16 竖屏 · 浅色瑞士网格海报风）
# ---------------------------------------------------------------------------

def ease_out_cubic(x: float) -> float:
    x = max(0.0, min(1.0, x))
    return 1.0 - (1.0 - x) ** 3


def draw_swiss_bg(w: int, h: int, grid_step: int = 48) -> Image.Image:
    im = Image.new("RGB", (w, h), BG_BASE)
    d = ImageDraw.Draw(im)
    for x in range(0, w, grid_step):
        d.line([(x, 0), (x, h)], fill=GRID_LINE, width=1)
    for y in range(0, h, grid_step):
        d.line([(0, y), (w, y)], fill=GRID_LINE, width=1)

    # 品牌边角几何装饰（与封面图 cover_template_mascot.png 统一）
    bar = 22 if w >= h else 16
    # 左上：蓝竖条 + 红块
    d.rectangle((0, 0, bar, int(h * 0.22)), fill=BRAND_BLUE)
    d.rectangle((bar, 0, bar + grid_step, bar), fill=BRAND_RED)
    # 右上：蓝块 + 红块
    d.rectangle((w - bar, 0, w, int(h * 0.20)), fill=BRAND_BLUE)
    d.rectangle((w - bar - grid_step, 0, w - bar, bar), fill=BRAND_RED)
    # 左下：红块 + 蓝条
    d.rectangle((0, h - bar, bar + grid_step, h), fill=BRAND_RED)
    d.rectangle((0, int(h * 0.78), bar, h - bar), fill=BRAND_BLUE)
    # 右下：红块 + 蓝条
    d.rectangle((w - bar - grid_step, h - bar, w, h), fill=BRAND_RED)
    d.rectangle((w - bar, int(h * 0.80), w, h - bar), fill=BRAND_BLUE)
    return im


def draw_offset_card(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    shadow: int = 12,
    border: int = 4,
    fill: tuple[int, int, int] = WHITE,
    top_bar_color: tuple[int, int, int] | None = None,
    top_bar_h: int = 8,
) -> None:
    x0, y0, x1, y1 = box
    draw.rectangle((x0 + shadow, y0 + shadow, x1 + shadow, y1 + shadow), fill=SHADOW_COL)
    draw.rectangle((x0, y0, x1, y1), fill=fill, outline=NAVY_DARK, width=border)
    if top_bar_color is not None:
        draw.rectangle((x0 + border, y0 + border, x1 - border, y0 + border + top_bar_h), fill=top_bar_color)


def wrap_text_by_px(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_w: int) -> list[str]:
    """按像素宽度换行，优先保持英文单词/数字完整不拆断。"""
    if not text:
        return []
    lines: list[str] = []
    for raw_line in text.split("\n"):
        tokens = re.findall(r"[A-Za-z0-9._@~/%+-]+|\s+|.", raw_line)
        cur = ""
        for tok in tokens:
            if not cur and tok.isspace():
                continue
            cand = cur + tok
            if draw.textlength(cand.rstrip(), font=font) <= max_w:
                cur = cand
            else:
                if cur.strip():
                    lines.append(cur.rstrip())
                    cur = "" if tok.isspace() else tok
                else:
                    # 极长单个英文词超行宽时才逐字符折行
                    for ch in tok:
                        if cur and draw.textlength(cur + ch, font=font) > max_w:
                            lines.append(cur)
                            cur = ch
                        else:
                            cur += ch
        if cur.strip():
            lines.append(cur.rstrip())
    return lines


def load_mascot_sprites(target_h: int) -> dict[str, Image.Image]:
    sprites: dict[str, Image.Image] = {}
    for key in ("idle", "blink", "talk1", "talk2"):
        p = ASSETS_DIR / f"mascot_{key}.png"
        if not p.is_file():
            raise FileNotFoundError(f"缺少小鲸鱼精灵素材：{p}")
        im = Image.open(p).convert("RGBA")
        scale = target_h / float(im.height)
        nw = max(1, int(round(im.width * scale)))
        sprites[key] = im.resize((nw, target_h), Image.Resampling.LANCZOS)
    return sprites


def prepare_ken_burns_image(img_path: Path, box_w: int, box_h: int, max_zoom: float = 1.09) -> Image.Image:
    """将图片按 cover 模式预缩放到略大于目标视口（便于每帧超快裁切实现丝滑 Ken Burns 推拉）。"""
    im = Image.open(img_path).convert("RGB")
    target_w = int(math.ceil(box_w * max_zoom)) + 4
    target_h = int(math.ceil(box_h * max_zoom)) + 4
    scale = max(target_w / float(im.width), target_h / float(im.height))
    nw = max(target_w, int(math.ceil(im.width * scale)))
    nh = max(target_h, int(math.ceil(im.height * scale)))
    return im.resize((nw, nh), Image.Resampling.LANCZOS)


def sample_ken_burns(src: Image.Image, box_w: int, box_h: int, progress: float, reverse: bool = False) -> Image.Image:
    p = max(0.0, min(1.0, progress))
    zoom = 1.07 - 0.07 * p if reverse else 1.00 + 0.07 * p
    crop_w = int(round(box_w / zoom * (src.width / (box_w * 1.09))))
    # 直接在 src 内部做居中微幅推拉
    max_cw = src.width
    max_ch = src.height
    # 按视口宽高比确定当前裁切窗大小：zoom=1.0 时取最大可用窗，zoom=1.07 时缩小 7%
    base_scale = min(max_cw / float(box_w), max_ch / float(box_h))
    cw = min(max_cw, int(round(box_w * base_scale / zoom)))
    ch = min(max_ch, int(round(box_h * base_scale / zoom)))
    # 轻微水平平移（±2%）
    drift = (p - 0.5) * 0.04 * (max_cw - cw)
    x0 = int(round((max_cw - cw) * 0.5 + drift))
    y0 = int(round((max_ch - ch) * 0.5))
    x0 = max(0, min(max_cw - cw, x0))
    y0 = max(0, min(max_ch - ch, y0))
    patch = src.crop((x0, y0, x0 + cw, y0 + ch))
    return patch.resize((box_w, box_h), Image.Resampling.BILINEAR)


def render_kpi_visual_card(
    box_w: int,
    box_h: int,
    tag: str,
    accent: tuple[int, int, int],
    kpi: str,
    kpi_sub: str,
    headline: str,
    bullets: list[str],
    date_short: str,
) -> Image.Image:
    """当某条新闻暂无配图时，生成瑞士海报级高对比数据大字卡，绝不显空洞。"""
    card = Image.new("RGB", (box_w, box_h), (250, 252, 255))
    d = ImageDraw.Draw(card)
    # 内部极淡网格
    for x in range(0, box_w, 40):
        d.line([(x, 0), (x, box_h)], fill=(235, 241, 249), width=1)
    for y in range(0, box_h, 40):
        d.line([(0, y), (box_w, y)], fill=(235, 241, 249), width=1)

    # 左侧强调竖条
    d.rectangle((0, 0, 14, box_h), fill=accent)
    # 右上角几何装饰
    d.rectangle((box_w - 84, 0, box_w, 16), fill=accent)
    d.rectangle((box_w - 28, 16, box_w, 56), fill=NAVY_DARK)

    pad_x = 56
    # 顶部小标签
    f_tag = load_cn_font(max(22, int(box_h * 0.042)), weight=700)
    tag_w = int(d.textlength(tag, font=f_tag)) + 34
    tag_h = int(f_tag.size * 1.55)
    d.rounded_rectangle((pad_x, 42, pad_x + tag_w, 42 + tag_h), radius=8, fill=accent)
    d.text((pad_x + 17, 42 + (tag_h - f_tag.size) // 2 - 2), tag, font=f_tag, fill=WHITE)

    f_date = load_num_font(max(22, int(box_h * 0.038)), weight=600)
    d.text((pad_x + tag_w + 18, 42 + (tag_h - f_date.size) // 2), f"AI DAILY · {date_short}", font=f_date, fill=SLATE_MUTED)

    cur_y = 42 + tag_h + int(box_h * 0.07)

    # 巨型 KPI 焦点词 / 或大号主标题
    hero = kpi.strip() if kpi.strip() else headline
    # 自动适配字号避免超宽
    hero_size = int(box_h * (0.17 if kpi.strip() else 0.095))
    while hero_size > 40:
        f_hero = load_cn_font(hero_size, weight=900)
        if d.textlength(hero, font=f_hero) <= box_w - pad_x * 2:
            break
        hero_size -= 6
    f_hero = load_cn_font(hero_size, weight=900)
    hero_lines = wrap_text_by_px(d, hero, f_hero, box_w - pad_x * 2)[:2]
    for hl in hero_lines:
        d.text((pad_x, cur_y), hl, font=f_hero, fill=accent if kpi.strip() else NAVY_DARK)
        cur_y += int(hero_size * 1.18)

    cur_y += 14
    # 细分隔线
    d.rectangle((pad_x, cur_y, pad_x + 96, cur_y + 6), fill=NAVY_DARK)
    cur_y += 28

    # 副标题 / 摘要说明（不与右侧要点卡片重复罗列 bullet，保持瑞士海报呼吸感）
    sub_text = headline if kpi.strip() else kpi_sub
    f_sub = load_cn_font(max(30, int(box_h * 0.060)), weight=800)
    sub_lines = wrap_text_by_px(d, sub_text, f_sub, box_w - pad_x * 2)[:2]
    for sl in sub_lines:
        d.text((pad_x, cur_y), sl, font=f_sub, fill=NAVY_DARK)
        cur_y += int(f_sub.size * 1.32)

    if kpi_sub and kpi_sub != sub_text and cur_y + 44 < box_h - 68:
        cur_y += 10
        f_ksub = load_cn_font(max(24, int(box_h * 0.042)), weight=500)
        for ks in wrap_text_by_px(d, kpi_sub, f_ksub, box_w - pad_x * 2)[:2]:
            d.text((pad_x, cur_y), ks, font=f_ksub, fill=SLATE_MUTED)
            cur_y += int(f_ksub.size * 1.35)

    # 底部瑞士几何装饰栏（4 色可信度品牌圆点 + 细线 + 右侧色块）
    foot_y = box_h - 54
    for di, col in enumerate(DOT_COLORS):
        dx = pad_x + di * 28
        d.ellipse((dx, foot_y, dx + 16, foot_y + 16), fill=col)
    d.rectangle((pad_x + 128, foot_y + 6, box_w - pad_x - 70, foot_y + 10), fill=(214, 224, 238))
    d.rectangle((box_w - pad_x - 54, foot_y, box_w - pad_x, foot_y + 16), fill=accent)

    return card


def render_subtitle_pill(text: str, max_w: int, font_size: int) -> Image.Image:
    """渲染高对比圆角深蓝字幕条（透明 RGBA 覆盖层）。"""
    f = load_cn_font(font_size, weight=700)
    dummy = Image.new("RGBA", (10, 10))
    dd = ImageDraw.Draw(dummy)
    lines = wrap_text_by_px(dd, text, f, max_w - 64)[:2]
    if not lines:
        return Image.new("RGBA", (10, 10), (0, 0, 0, 0))
    line_h = int(font_size * 1.32)
    tw = int(max(dd.textlength(ln, font=f) for ln in lines))
    pw = min(max_w, tw + 68)
    ph = len(lines) * line_h + 26

    pill = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
    dp = ImageDraw.Draw(pill)
    dp.rounded_rectangle((0, 0, pw - 1, ph - 1), radius=16, fill=(15, 27, 54, 228), outline=(255, 255, 255, 45), width=2)
    y = 13
    for ln in lines:
        lw = dd.textlength(ln, font=f)
        x = (pw - lw) / 2.0
        dp.text((x, y), ln, font=f, fill=(255, 255, 255, 255))
        y += line_h
    return pill


def draw_header_bar(
    im: Image.Image,
    date_full: str,
    tag: str,
    accent: tuple[int, int, int],
    scene_idx: int,
    total_stories: int,
    progress_in_scene: float,
    is_vertical: bool,
) -> None:
    w, h = im.size
    d = ImageDraw.Draw(im)
    if not is_vertical:
        # 16:9 顶部信息条 y=18..76
        pad_x = 76
        f_brand = load_cn_font(28, weight=900)
        d.text((pad_x, 26), "AI 早报", font=f_brand, fill=NAVY_DARK)
        bw = int(d.textlength("AI 早报", font=f_brand))
        f_dt = load_num_font(26, weight=600)
        d.text((pad_x + bw + 14, 30), f"·  {date_full}", font=f_dt, fill=SLATE_MUTED)

        # 右侧当前模块标签
        f_tag = load_cn_font(24, weight=700)
        tw = int(d.textlength(tag, font=f_tag)) + 32
        tx = w - pad_x - tw
        d.rounded_rectangle((tx, 24, w - pad_x, 62), radius=8, fill=accent)
        d.text((tx + 16, 29), tag, font=f_tag, fill=WHITE)

        # 顶部分段进度条（中间区域）
        if total_stories > 0 and scene_idx >= 1:
            bar_x0 = pad_x + bw + 190
            bar_x1 = tx - 28
            bar_y = 40
            gap = 10
            seg_w = max(12, (bar_x1 - bar_x0 - gap * (total_stories - 1)) / total_stories)
            for si in range(total_stories):
                sx0 = int(bar_x0 + si * (seg_w + gap))
                sx1 = int(sx0 + seg_w)
                d.rounded_rectangle((sx0, bar_y, sx1, bar_y + 9), radius=4, fill=(214, 224, 238))
                cur_story = scene_idx - 1
                if si < cur_story:
                    d.rounded_rectangle((sx0, bar_y, sx1, bar_y + 9), radius=4, fill=BRAND_BLUE)
                elif si == cur_story:
                    fill_x = sx0 + int(max(6, (sx1 - sx0) * max(0.0, min(1.0, progress_in_scene))))
                    d.rounded_rectangle((sx0, bar_y, fill_x, bar_y + 9), radius=4, fill=accent)
    else:
        # 9:16 竖屏顶部安全区 y=100..195
        pad_x = 60
        f_brand = load_cn_font(34, weight=900)
        d.text((pad_x, 108), "AI 早报", font=f_brand, fill=NAVY_DARK)
        bw = int(d.textlength("AI 早报", font=f_brand))
        f_dt = load_num_font(30, weight=600)
        d.text((pad_x + bw + 14, 114), date_full, font=f_dt, fill=SLATE_MUTED)

        f_tag = load_cn_font(26, weight=700)
        tw = int(d.textlength(tag, font=f_tag)) + 34
        tx = w - pad_x - tw
        d.rounded_rectangle((tx, 106, w - pad_x, 152), radius=8, fill=accent)
        d.text((tx + 17, 114), tag, font=f_tag, fill=WHITE)

        if total_stories > 0 and scene_idx >= 1:
            bar_y = 172
            gap = 10
            seg_w = (w - pad_x * 2 - gap * (total_stories - 1)) / total_stories
            for si in range(total_stories):
                sx0 = int(pad_x + si * (seg_w + gap))
                sx1 = int(sx0 + seg_w)
                d.rounded_rectangle((sx0, bar_y, sx1, bar_y + 10), radius=5, fill=(214, 224, 238))
                cur_story = scene_idx - 1
                if si < cur_story:
                    d.rounded_rectangle((sx0, bar_y, sx1, bar_y + 10), radius=5, fill=BRAND_BLUE)
                elif si == cur_story:
                    fill_x = sx0 + int(max(8, (sx1 - sx0) * max(0.0, min(1.0, progress_in_scene))))
                    d.rounded_rectangle((sx0, bar_y, fill_x, bar_y + 10), radius=5, fill=accent)


def draw_intro_frame(
    bg: Image.Image,
    date_short: str,
    date_full: str,
    title: str,
    headline: str,
    mascot: Image.Image,
    t_local: float,
    is_vertical: bool,
    is_outro: bool = False,
) -> Image.Image:
    w, h = bg.size
    frame = bg.copy()
    d = ImageDraw.Draw(frame)
    pop = ease_out_cubic(min(1.0, t_local / 0.55)) if not is_outro else 1.0

    if not is_vertical:
        # 16:9 居中瑞士海报卡片（左）+ 小鲸鱼女仆（右）
        card_w, card_h = 620, 680
        cx0 = 330
        cy0 = int(165 + (1.0 - pop) * 38)
        draw_offset_card(d, (cx0, cy0, cx0 + card_w, cy0 + card_h), shadow=18, border=5)

        # 4 个彩色实心圆点
        for di, col in enumerate(DOT_COLORS):
            dx = cx0 + 48 + di * 36
            dy = cy0 + 48
            d.ellipse((dx, dy, dx + 22, dy + 22), fill=col)

        # 主标题 AI 早报
        f_title = load_cn_font(124, weight=900)
        tw = d.textlength(title, font=f_title)
        d.text((cx0 + (card_w - tw) / 2, cy0 + 115), title, font=f_title, fill=NAVY_DARK)

        # 大号红色日期 MM.DD（带独立实心圆点）
        mm, dd = date_short.split(".") if "." in date_short else (date_short, "")
        f_big = load_num_font(206, weight=700, width=82)
        if dd:
            w_mm = d.textlength(mm, font=f_big)
            w_dd = d.textlength(dd, font=f_big)
            dot_r = 16
            gap = 20
            tot_w = w_mm + gap * 2 + dot_r * 2 + w_dd
            sx = cx0 + (card_w - tot_w) / 2
            ny = cy0 + 275
            d.text((sx, ny), mm, font=f_big, fill=BRAND_RED)
            dot_cx = sx + w_mm + gap + dot_r
            dot_cy = ny + 158
            d.ellipse((dot_cx - dot_r, dot_cy - dot_r, dot_cx + dot_r, dot_cy + dot_r), fill=BRAND_RED)
            d.text((dot_cx + dot_r + gap, ny), dd, font=f_big, fill=BRAND_RED)
        else:
            tw_b = d.textlength(date_short, font=f_big)
            d.text((cx0 + (card_w - tw_b) / 2, cy0 + 275), date_short, font=f_big, fill=BRAND_RED)

        # 完整日期 / 片尾标语
        sub_str = "感谢观看 · 明天早报见" if is_outro else date_full
        f_sub = load_cn_font(38, weight=700) if is_outro else load_num_font(44, weight=600)
        sw = d.textlength(sub_str, font=f_sub)
        d.text((cx0 + (card_w - sw) / 2, cy0 + 560), sub_str, font=f_sub, fill=SLATE_MUTED)

        # 小鲸鱼在卡片右侧轻柔漂浮
        bob_y = int(round(math.sin(t_local * 3.4) * 8))
        mx = 1090
        my = int(170 + (1.0 - pop) * 28 + bob_y)
        frame.paste(mascot, (mx, my), mascot)
    else:
        # 9:16 竖屏开场/片尾海报
        card_w, card_h = 740, 780
        cx0 = (w - card_w) // 2
        cy0 = int(210 + (1.0 - pop) * 44)
        draw_offset_card(d, (cx0, cy0, cx0 + card_w, cy0 + card_h), shadow=18, border=5)

        for di, col in enumerate(DOT_COLORS):
            dx = cx0 + 54 + di * 40
            dy = cy0 + 52
            d.ellipse((dx, dy, dx + 24, dy + 24), fill=col)

        f_title = load_cn_font(146, weight=900)
        tw = d.textlength(title, font=f_title)
        d.text((cx0 + (card_w - tw) / 2, cy0 + 135), title, font=f_title, fill=NAVY_DARK)

        mm, dd = date_short.split(".") if "." in date_short else (date_short, "")
        f_big = load_num_font(236, weight=700, width=82)
        if dd:
            w_mm = d.textlength(mm, font=f_big)
            w_dd = d.textlength(dd, font=f_big)
            dot_r = 18
            gap = 22
            tot_w = w_mm + gap * 2 + dot_r * 2 + w_dd
            sx = cx0 + (card_w - tot_w) / 2
            ny = cy0 + 325
            d.text((sx, ny), mm, font=f_big, fill=BRAND_RED)
            dot_cx = sx + w_mm + gap + dot_r
            dot_cy = ny + 180
            d.ellipse((dot_cx - dot_r, dot_cy - dot_r, dot_cx + dot_r, dot_cy + dot_r), fill=BRAND_RED)
            d.text((dot_cx + dot_r + gap, ny), dd, font=f_big, fill=BRAND_RED)

        sub_str = "感谢观看 · 明天早报见" if is_outro else date_full
        f_sub = load_cn_font(42, weight=700) if is_outro else load_num_font(48, weight=600)
        sw = d.textlength(sub_str, font=f_sub)
        d.text((cx0 + (card_w - sw) / 2, cy0 + 640), sub_str, font=f_sub, fill=SLATE_MUTED)

        bob_y = int(round(math.sin(t_local * 3.4) * 9))
        mx = (w - mascot.width) // 2
        my = int(1065 + (1.0 - pop) * 32 + bob_y)
        frame.paste(mascot, (mx, my), mascot)

    return frame


def build_takeaway_card_states(
    card_w: int,
    card_h: int,
    headline: str,
    bullets: list[str],
    accent: tuple[int, int, int],
    is_vertical: bool,
) -> list[Image.Image]:
    """预渲染右侧/中部的要点白卡片（逐条显现状态 0..len(bullets)），加速 30fps 合成。"""
    states: list[Image.Image] = []
    f_hl = load_cn_font(42 if is_vertical else 34, weight=900)
    f_bl = load_cn_font(30 if is_vertical else 24, weight=600)
    pad_x = 34 if is_vertical else 28

    for reveal_n in range(len(bullets) + 1):
        im = Image.new("RGBA", (card_w + 16, card_h + 16), (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        draw_offset_card(d, (0, 0, card_w, card_h), shadow=12, border=4, top_bar_color=accent, top_bar_h=8)

        y = 32
        hl_lines = wrap_text_by_px(d, headline, f_hl, card_w - pad_x * 2)[:2]
        for ln in hl_lines:
            d.text((pad_x, y), ln, font=f_hl, fill=NAVY_DARK)
            y += int(f_hl.size * 1.28)

        y += 12
        d.line([(pad_x, y), (card_w - pad_x, y)], fill=(226, 232, 240), width=2)
        y += 20

        for bi in range(reveal_n):
            btxt = bullets[bi]
            bl_lines = wrap_text_by_px(d, btxt, f_bl, card_w - pad_x * 2 - 28)[:2]
            if y + len(bl_lines) * int(f_bl.size * 1.38) > card_h - 14:
                break
            d.ellipse((pad_x, y + int(f_bl.size * 0.35), pad_x + 12, y + int(f_bl.size * 0.35) + 12), fill=accent)
            for bl in bl_lines:
                d.text((pad_x + 24, y), bl, font=f_bl, fill=NAVY_TEXT)
                y += int(f_bl.size * 1.38)
            y += 10
        states.append(im)
    return states


def draw_voice_wave(draw: ImageDraw.ImageDraw, x: int, y: int, energy: float, accent: tuple[int, int, int], t: float) -> None:
    """在小鲸鱼身边画 3 根迷你音频律动条（仅说话时跳动）。"""
    if energy < 0.08:
        return
    for i in range(3):
        phase = math.sin(t * 18.0 + i * 1.7) * 0.45 + 0.55
        bh = int(10 + 26 * energy * phase)
        bx = x + i * 11
        draw.rounded_rectangle((bx, y - bh, bx + 6, y), radius=3, fill=accent)


def choose_mascot_pose(t_sec: float, energy: float) -> str:
    # 每 3.8 秒自然眨眼 0.13 秒
    blink_phase = t_sec % 3.8
    if 3.55 <= blink_phase <= 3.68:
        return "blink"
    if energy >= 0.42:
        return "talk2"
    if energy >= 0.14:
        return "talk1"
    return "idle"


def render_video_ratio(
    script: dict[str, Any],
    audio_info: dict[str, Any],
    day_dir: Path,
    ffmpeg_bin: str,
    ratio: str,
    preview_frames: bool = False,
) -> Path:
    is_vertical = ratio == "9:16"
    W, H = (1080, 1920) if is_vertical else (1920, 1080)
    fps = int(script.get("fps") or DEFAULT_FPS)
    date_str = str(script.get("date") or dt.date.today().isoformat())
    date_short = date_str[5:].replace("-", ".")
    date_full = date_str.replace("-", ".")
    title = str(script.get("title") or "AI 早报")

    scenes = script.get("scenes") or []
    timings = audio_info["scene_timings"]
    cues = audio_info["cues"]
    rms_norm = audio_info["rms_norm"]
    total_frames = int(audio_info["total_frames"])
    outro_start = float(audio_info["outro_start"])
    story_count = sum(1 for sc in scenes if sc.get("kind") != "intro")

    # 1. 预建静态基础图层
    bg = draw_swiss_bg(W, H, grid_step=48 if not is_vertical else 44)
    mascot_intro_h = 560 if not is_vertical else 520
    mascot_host_h = 410 if not is_vertical else 350
    sprites_intro = load_mascot_sprites(mascot_intro_h)
    sprites_host = load_mascot_sprites(mascot_host_h)

    # 布局坐标
    if not is_vertical:
        media_box = (76, 108, 1180, 862)       # 1104 x 754
        card_pos = (1224, 108)
        card_size = (620, 396)
        host_base = (1395, 508)
        sub_max_w = 1520
        sub_font_size = 40
        sub_y_center = 965
    else:
        media_box = (60, 218, 1020, 774)       # 960 x 556
        card_pos = (60, 816)
        card_size = (960, 412)
        host_base = (110, 1445)                # 靠左下，避让抖音/视频号右侧点赞图标栏
        sub_max_w = 960
        sub_font_size = 44
        sub_y_center = 1345

    mb_w = media_box[2] - media_box[0] - 8
    mb_h = media_box[3] - media_box[1] - 8

    # 2. 预加载每个分镜的视觉素材与要点卡片状态
    scene_assets: list[dict[str, Any]] = []
    for sc in scenes:
        accent = parse_hex_color(sc.get("accent") or "", BRAND_BLUE)
        if sc.get("kind") == "intro":
            scene_assets.append({"kind": "intro", "accent": accent})
            continue

        img_objs: list[Image.Image] = []
        for rel in sc.get("images") or []:
            ip = (day_dir / rel).resolve()
            if ip.is_file():
                try:
                    img_objs.append(prepare_ken_burns_image(ip, mb_w, mb_h))
                except Exception:
                    pass

        kpi_card = None
        if not img_objs:
            kpi_card = render_kpi_visual_card(
                mb_w,
                mb_h,
                tag=str(sc.get("tag") or "AI 动态"),
                accent=accent,
                kpi=str(sc.get("kpi") or ""),
                kpi_sub=str(sc.get("kpi_sub") or ""),
                headline=str(sc.get("headline") or ""),
                bullets=list(sc.get("bullets") or []),
                date_short=date_short,
            )

        card_states = build_takeaway_card_states(
            card_size[0],
            card_size[1],
            headline=str(sc.get("headline") or ""),
            bullets=list(sc.get("bullets") or []),
            accent=accent,
            is_vertical=is_vertical,
        )
        scene_assets.append({
            "kind": "story",
            "accent": accent,
            "images": img_objs,
            "kpi_card": kpi_card,
            "card_states": card_states,
        })

    # 3. 预渲染全部字幕条（避免每帧重复排版文字）
    cue_pills: list[tuple[float, float, Image.Image]] = [
        (c["start"], c["end"], render_subtitle_pill(c["text"], sub_max_w, sub_font_size))
        for c in cues
    ]

    out_name = "video-9x16.mp4" if is_vertical else "video-16x9.mp4"
    out_mp4 = day_dir / out_name
    preview_dir = day_dir / ".video_cache" / f"preview_{ratio.replace(':', 'x')}"
    if preview_frames:
        preview_dir.mkdir(parents=True, exist_ok=True)
    saved_preview_scenes: set[int] = set()

    # 4. 启动 FFmpeg 接收 raw RGB24 帧流 + 混合音频 WAV → 一次出 H.264/AAC MP4
    ff_cmd = [
        ffmpeg_bin,
        "-y",
        "-v", "error",
        "-f", "rawvideo",
        "-pix_fmt", "rgb24",
        "-s", f"{W}x{H}",
        "-r", str(fps),
        "-i", "pipe:0",
        "-i", str(audio_info["wav_path"]),
        "-c:v", "libx264",
        "-preset", "fast",
        "-crf", "20",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-b:a", "192k",
        "-shortest",
        "-movflags", "+faststart",
        str(out_mp4),
    ]
    proc = subprocess.Popen(ff_cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdin is not None

    t_render_start = time.monotonic()
    cue_cursor = 0

    try:
        for fi in range(total_frames):
            t_sec = fi / float(fps)
            energy = float(rms_norm[fi]) if fi < rms_norm.size else 0.0
            pose = choose_mascot_pose(t_sec, energy)

            # 定位当前分镜
            is_outro = t_sec >= outro_start
            cur_si = len(timings) - 1
            for ti, tm in enumerate(timings):
                if t_sec < tm["end"]:
                    cur_si = ti
                    break

            if is_outro:
                frame = draw_intro_frame(
                    bg,
                    date_short,
                    date_full,
                    title,
                    "",
                    sprites_intro["idle" if pose != "blink" else "blink"],
                    t_sec - outro_start,
                    is_vertical=is_vertical,
                    is_outro=True,
                )
            else:
                sc = scenes[cur_si]
                tm = timings[cur_si]
                asset = scene_assets[cur_si]
                t_local = max(0.0, t_sec - tm["start"])
                dur = max(0.2, tm["end"] - tm["start"])
                prog = max(0.0, min(1.0, t_local / dur))

                if asset["kind"] == "intro":
                    frame = draw_intro_frame(
                        bg,
                        date_short,
                        date_full,
                        title,
                        str(sc.get("headline") or ""),
                        sprites_intro[pose],
                        t_local,
                        is_vertical=is_vertical,
                        is_outro=False,
                    )
                else:
                    frame = bg.copy()
                    accent = asset["accent"]
                    draw_header_bar(
                        frame,
                        date_full=date_full,
                        tag=str(sc.get("tag") or "AI 动态"),
                        accent=accent,
                        scene_idx=cur_si,
                        total_stories=story_count,
                        progress_in_scene=prog,
                        is_vertical=is_vertical,
                    )
                    d = ImageDraw.Draw(frame)

                    # 左侧/上部主视觉框（配图 Ken Burns 或瑞士 KPI 大字卡）
                    enter = ease_out_cubic(min(1.0, t_local / 0.35))
                    slide_y = int((1.0 - enter) * 26)
                    mx0, my0, mx1, my1 = media_box
                    draw_offset_card(d, (mx0, my0 + slide_y, mx1, my1 + slide_y), shadow=14, border=4)

                    imgs: list[Image.Image] = asset["images"]
                    if imgs:
                        if len(imgs) == 1:
                            view = sample_ken_burns(imgs[0], mb_w, mb_h, prog, reverse=(cur_si % 2 == 0))
                        else:
                            # 双图在中段平滑淡切（0.45 ~ 0.55 交叉溶解）
                            if prog < 0.45:
                                view = sample_ken_burns(imgs[0], mb_w, mb_h, prog / 0.55, reverse=False)
                            elif prog > 0.55:
                                view = sample_ken_burns(imgs[1], mb_w, mb_h, (prog - 0.45) / 0.55, reverse=True)
                            else:
                                alpha = (prog - 0.45) / 0.10
                                v0 = sample_ken_burns(imgs[0], mb_w, mb_h, prog / 0.55, reverse=False)
                                v1 = sample_ken_burns(imgs[1], mb_w, mb_h, (prog - 0.45) / 0.55, reverse=True)
                                view = Image.blend(v0, v1, alpha)
                        frame.paste(view, (mx0 + 4, my0 + 4 + slide_y))
                    elif asset["kpi_card"] is not None:
                        frame.paste(asset["kpi_card"], (mx0 + 4, my0 + 4 + slide_y))

                    # 要点白卡片（随口播进度逐条显现！）
                    states: list[Image.Image] = asset["card_states"]
                    n_bullets = len(states) - 1
                    if n_bullets > 0:
                        # 0.08 后出第 1 条，均匀分布到 0.72 出全
                        rev = min(n_bullets, 1 + int(max(0.0, prog - 0.05) / 0.72 * n_bullets))
                    else:
                        rev = 0
                    card_im = states[rev]
                    frame.paste(card_im, (card_pos[0], card_pos[1] + int((1.0 - enter) * 18)), card_im)

                    # 小鲸鱼女仆主持（呼吸浮动 + 说话微弹跳 + 实时口型/眨眼 + 迷你声波）
                    bob = math.sin(t_sec * 3.2) * 6.0 - energy * 7.5
                    sp = sprites_host[pose]
                    hx = host_base[0]
                    hy = int(round(host_base[1] + bob))
                    frame.paste(sp, (hx, hy), sp)
                    draw_voice_wave(
                        d,
                        hx + (sp.width - 28 if not is_vertical else sp.width + 12),
                        hy + 82,
                        energy,
                        accent,
                        t_sec,
                    )

            # 叠加精准同步字幕条
            if not is_outro:
                while cue_cursor < len(cue_pills) and cue_pills[cue_cursor][1] < t_sec:
                    cue_cursor += 1
                if cue_cursor < len(cue_pills):
                    c_start, c_end, pill = cue_pills[cue_cursor]
                    if c_start <= t_sec <= c_end:
                        px = (W - pill.width) // 2
                        # 竖屏开场页小鲸鱼居中在 y=1065..1585，把开场字幕放到她脚下避免遮脸
                        cur_sub_y = 1675 if (is_vertical and scenes[cur_si].get("kind") == "intro") else sub_y_center
                        py = cur_sub_y - pill.height // 2
                        frame.paste(pill, (px, py), pill)

            # 按需导出关键帧抽检图
            if preview_frames and not is_outro and cur_si not in saved_preview_scenes:
                tm = timings[cur_si]
                if t_sec >= tm["start"] + min(1.8, tm["duration"] * 0.55):
                    frame.save(preview_dir / f"frame_{cur_si:02d}_{scenes[cur_si]['id']}.png")
                    saved_preview_scenes.add(cur_si)

            proc.stdin.write(frame.tobytes())

        proc.stdin.close()
        stderr_bytes = proc.stderr.read() if proc.stderr else b""
        rc = proc.wait()
        if rc != 0:
            raise RuntimeError(f"FFmpeg 编码失败 (exit {rc}): {stderr_bytes.decode('utf-8', 'replace')}")
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
        raise

    elapsed = time.monotonic() - t_render_start
    size_mb = out_mp4.stat().st_size / (1024 * 1024)
    print(
        f"已生成 {ratio} 视频：{out_mp4}（{W}×{H} · {audio_info['total_dur']:.1f}s · {size_mb:.2f} MB · 渲染耗时 {elapsed:.1f}s）",
        flush=True,
    )
    return out_mp4


def main() -> int:
    parser = argparse.ArgumentParser(description="AI Daily 自动短视频生成器（支持 16:9 横屏 + 9:16 竖屏双比例）")
    parser.add_argument("target", help="article.md 路径、日期目录或 YYYY-MM-DD")
    parser.add_argument("--init", action="store_true", help="仅从 article.md 生成/重置 video_script.json 分镜脚本")
    parser.add_argument("--ratio", choices=["16:9", "9:16", "both"], default="16:9", help="输出画面比例（默认 16:9 横屏）")
    parser.add_argument("--voice", default=DEFAULT_VOICE, help=f"edge-tts 音色（默认 {DEFAULT_VOICE}）")
    parser.add_argument("--rate", default=DEFAULT_RATE, help=f"语速（默认 {DEFAULT_RATE}）")
    parser.add_argument("--bgm", default="auto", help="背景音乐：auto（内置无版权轻电钢）/ none / 自定义 mp3 路径")
    parser.add_argument("--force", action="store_true", help="强制重建分镜脚本与重跑 TTS 缓存")
    parser.add_argument("--preview-frames", action="store_true", help="导出每个分镜的代表帧 PNG 到 .video_cache 便于目检")
    args = parser.parse_args()

    article_path = resolve_article_path(args.target)
    if not article_path.is_file():
        print(f"错误：找不到文章文件 {article_path}", file=sys.stderr)
        return 1

    day_dir = article_path.parent
    script_path = init_video_script(article_path, voice=args.voice, rate=args.rate, force=args.force)
    if args.init:
        print(f"已生成分镜脚本：{script_path}", flush=True)
        return 0

    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        print("错误：未在 PATH 中找到 ffmpeg，请先安装 FFmpeg。", file=sys.stderr)
        return 1

    script = json.loads(script_path.read_text(encoding="utf-8"))
    if args.voice != DEFAULT_VOICE:
        script["voice"] = args.voice
    if args.rate != DEFAULT_RATE:
        script["rate"] = args.rate

    proxy = load_proxy_from_config(DEFAULT_CONFIG)
    print(f"正在合成中文神经配音（{script['voice']} · {script['rate']}）并提取词级时间戳...", flush=True)
    audio_info = build_audio_track(
        script=script,
        day_dir=day_dir,
        ffmpeg_bin=ffmpeg_bin,
        proxy=proxy,
        bgm_mode=args.bgm,
        force_tts=args.force,
    )
    print(
        f"音频与字幕就绪：总时长 {audio_info['total_dur']:.1f}s（{len(audio_info['cues'])} 条字幕 → {audio_info['srt_path'].name}）",
        flush=True,
    )

    ratios = ["16:9", "9:16"] if args.ratio == "both" else [args.ratio]
    for r in ratios:
        render_video_ratio(
            script=script,
            audio_info=audio_info,
            day_dir=day_dir,
            ffmpeg_bin=ffmpeg_bin,
            ratio=r,
            preview_frames=args.preview_frames,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
