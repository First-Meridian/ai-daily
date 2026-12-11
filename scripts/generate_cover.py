#!/usr/bin/env python3
"""
AI Daily 公众号封面自动生成脚本（浅色瑞士网格海报风 · 自动换日期）

用法：
  python scripts/generate_cover.py --date 2026-12-08
  python scripts/generate_cover.py --date 2026-12-09 --square
  python scripts/generate_cover.py --date 2026-12-09 --no-mascot

输出说明：
  - 默认基于 assets/cover_template_mascot.png 生成 1800×766（精准 2.35:1）首条大图：
    左侧白色日期卡 + 右侧小鲸鱼女仆 Q 版角色；两者间已预留 3 格纯网格安全间距。
  - 在微信公众号后台上传 cover.png 后：
      · 首条大图（2.35:1）：默认全选整张图（完整人物 + 日期卡）。
      · 分享/朋友圈小图（1:1）：把 766×766 正方形裁切框往左拖到白色卡片居中（x=185..951），
        即可得到 100% 纯净的白色日期卡片（无人物耳朵尖、无边角色块干扰）。
  - 默认同步导出独立 900×900（1:1）纯卡片分享小图 cover-1x1.png（如需跳过可加 --no-square）。
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys
from pathlib import Path

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:
    print("错误：缺少 Pillow 库，请先安装：pip install pillow", file=sys.stderr)
    sys.exit(1)

REPO_ROOT = Path(__file__).resolve().parent.parent
MASCOT_TEMPLATE = REPO_ROOT / "assets" / "cover_template_mascot.png"

# assets/cover_template_mascot.png（1800×766）中白色卡片精确边框坐标
TPL_W, TPL_H = 1800, 766
TPL_CARD_LEFT, TPL_CARD_TOP = 303, 90
TPL_CARD_W, TPL_CARD_H = 515, 584
TPL_BORDER_W = 5
# 居中包住白色卡片+阴影的 766×766 纯净 1:1 裁切区间（左角标止于 127，人物始于 963）
TPL_SQ_LEFT = 185

# 配色（与公众号极简正文排版 + 四色圆点图例严格配套）
BG_COLOR = (239, 245, 253)       # #EFF5FD 浅蓝白方格纸底
GRID_COLOR = (212, 224, 239)     # #D4E0EF 细网格线
CARD_BG = (255, 255, 255)        # #FFFFFF 纯白卡片
BORDER_COLOR = (17, 26, 44)      # #111A2C 深藏青描边
SHADOW_COLOR = (82, 98, 123)     # #52627B 硬偏移阴影
TITLE_COLOR = (17, 26, 44)       # #111A2C 标题深墨蓝
DATE_RED = (206, 40, 34)         # #CE2822 重点速览同系深红
DATE_SUB = (92, 108, 128)        # #5C6C80 副日期灰蓝
DOT_COLORS = [
    (22, 163, 74),   # 官方 · 绿 #16A34A
    (234, 179, 8),   # 线索 · 黄 #EAB308
    (234, 88, 12),   # 传闻 · 橙 #EA580C
    (124, 58, 237),  # 社区 · 紫 #7C3AED
]

FONT_DIRS = [
    Path(r"C:\Windows\Fonts"),
    Path("/usr/share/fonts"),
    Path("/System/Library/Fonts"),
    Path("/Library/Fonts"),
]


def _find_font(candidates: list[str]) -> str:
    for name in candidates:
        p = Path(name)
        if p.is_file():
            return str(p)
        for d in FONT_DIRS:
            fp = d / name
            if fp.is_file():
                return str(fp)
    raise FileNotFoundError(f"未找到可用字体，请检查系统字体目录：{candidates}")


def _load_font(
    candidates: list[str],
    size: int,
    axes: list[float] | None = None,
    named: str | None = None,
):
    path = _find_font(candidates)
    font = ImageFont.truetype(path, size)
    if named:
        try:
            font.set_variation_by_name(named)
            return font
        except Exception:
            pass
    if axes:
        try:
            font.set_variation_by_axes(axes)
            return font
        except Exception:
            pass
    return font


def _draw_card_content(
    draw: ImageDraw.ImageDraw,
    left: int,
    top: int,
    card_w: int,
    card_h: int,
    date_obj: dt.date,
    title: str,
    u: float,
) -> None:
    """在卡片内部绘制四色圆点、主标题、巨幅深红 MM.DD（圆点分隔）及底部 YYYY.MM.DD。"""
    big_left = f"{date_obj.month:02d}"
    big_right = f"{date_obj.day:02d}"
    sub_date = f"{date_obj.year}.{date_obj.month:02d}.{date_obj.day:02d}"

    # 左上四色实心圆点（呼应正文图例）
    dot_r = 11.5 * u
    dot_gap = 37 * u
    dot_x0 = left + 52 * u
    dot_y = top + 50 * u
    for idx, col in enumerate(DOT_COLORS):
        dx = dot_x0 + idx * dot_gap
        draw.ellipse([dx - dot_r, dot_y - dot_r, dx + dot_r, dot_y + dot_r], fill=col)

    cn_candidates = ["NotoSansSC-VF.ttf", "msyhbd.ttc", "Dengb.ttf", "simhei.ttf", "PingFang.ttc"]
    num_candidates = ["bahnschrift.ttf", "NotoSansSC-VF.ttf", "ARIALNB.TTF", "arialbd.ttf"]
    sub_candidates = ["NotoSansSC-VF.ttf", "segoeui.ttf", "bahnschrift.ttf", "msyh.ttc"]

    # 主标题（统一使用 NotoSansSC Black 900，保证中英文笔画粗细一致）
    compact_title = title.replace(" ", "")
    f_title = _load_font(cn_candidates, round(126 * u), axes=[900])
    if compact_title == "AI早报":
        bb_ai = draw.textbbox((0, 0), "AI", font=f_title)
        bb_cn = draw.textbbox((0, 0), "早报", font=f_title)
        w_ai = bb_ai[2] - bb_ai[0]
        w_cn = bb_cn[2] - bb_cn[0]
        gap = round(8 * u)
        total_tw = w_ai + gap + w_cn
        tx = left + (card_w - total_tw) // 2
        title_cy = top + round(card_h * 0.326)
        y_ai = title_cy - (bb_ai[1] + bb_ai[3]) // 2 + round(2 * u)
        y_cn = title_cy - (bb_cn[1] + bb_cn[3]) // 2
        draw.text((tx - bb_ai[0], y_ai), "AI", fill=TITLE_COLOR, font=f_title)
        draw.text((tx + w_ai + gap - bb_cn[0], y_cn), "早报", fill=TITLE_COLOR, font=f_title)
    else:
        bb_t = draw.textbbox((0, 0), title, font=f_title)
        tw = bb_t[2] - bb_t[0]
        tx = left + (card_w - tw) // 2 - bb_t[0]
        ty = top + round(card_h * 0.326) - (bb_t[1] + bb_t[3]) // 2
        draw.text((tx, ty), title, fill=TITLE_COLOR, font=f_title)

    # 巨幅深红日期（如 12.08，中间用实心圆点呼应顶部四色圆点）
    f_num = _load_font(num_candidates, round(214 * u), axes=[700, 88])
    bb_l = draw.textbbox((0, 0), big_left, font=f_num)
    bb_r = draw.textbbox((0, 0), big_right, font=f_num)
    wl = bb_l[2] - bb_l[0]
    wr = bb_r[2] - bb_r[0]
    hl = bb_l[3] - bb_l[1]
    dot_date_r = 16.0 * u
    dot_pad = 13.5 * u
    total_dw = wl + dot_pad + round(dot_date_r * 2) + dot_pad + wr

    # 防止极宽数字（如 10.28）贴边，自动微缩字号
    max_dw = card_w - round(76 * u)
    if total_dw > max_dw:
        ratio = max_dw / total_dw
        f_num = _load_font(num_candidates, round(214 * u * ratio), axes=[700, 88])
        bb_l = draw.textbbox((0, 0), big_left, font=f_num)
        bb_r = draw.textbbox((0, 0), big_right, font=f_num)
        wl = bb_l[2] - bb_l[0]
        wr = bb_r[2] - bb_r[0]
        hl = bb_l[3] - bb_l[1]
        dot_date_r *= ratio
        dot_pad *= ratio
        total_dw = wl + dot_pad + round(dot_date_r * 2) + dot_pad + wr

    dx = left + (card_w - total_dw) / 2
    date_cy = top + round(card_h * 0.636)
    yl = date_cy - (bb_l[1] + bb_l[3]) / 2
    yr = date_cy - (bb_r[1] + bb_r[3]) / 2
    draw.text((dx - bb_l[0], yl), big_left, fill=DATE_RED, font=f_num)
    baseline_y = date_cy + hl / 2
    cdot_x = dx + wl + dot_pad + dot_date_r
    cdot_y = baseline_y - dot_date_r + round(1 * u)
    draw.ellipse(
        [cdot_x - dot_date_r, cdot_y - dot_date_r, cdot_x + dot_date_r, cdot_y + dot_date_r],
        fill=DATE_RED,
    )
    draw.text((dx + wl + dot_pad * 2 + dot_date_r * 2 - bb_r[0], yr), big_right, fill=DATE_RED, font=f_num)

    # 底部完整日期（2026.12.08）
    f_sub = _load_font(sub_candidates, round(39 * u), axes=[500])
    track = 1.8 * u
    chars = list(sub_date)
    widths = [draw.textlength(ch, font=f_sub) for ch in chars]
    total_sw = sum(widths) + track * (len(chars) - 1)
    sx = left + (card_w - total_sw) / 2
    bb_s = draw.textbbox((0, 0), sub_date, font=f_sub)
    sy = top + round(card_h * 0.870) - (bb_s[1] + bb_s[3]) / 2
    for ch, cw in zip(chars, widths):
        draw.text((sx, sy), ch, fill=DATE_SUB, font=f_sub)
        sx += cw + track


def render_mascot_cover(date_obj: dt.date, title: str = "AI 早报") -> Image.Image:
    """在带小鲸鱼女仆的 1800×766 固定底图上，2× 超采样填入当日锐利卡片文字。"""
    base = Image.open(MASCOT_TEMPLATE).convert("RGB")
    if base.size != (TPL_W, TPL_H):
        base = base.resize((TPL_W, TPL_H), Image.Resampling.LANCZOS)

    # 仅对白色卡片做 2× 超采样渲染再精确贴回，文字锐利且保留原角色全部细节
    S = 2
    card_img = Image.new("RGB", (TPL_CARD_W * S, TPL_CARD_H * S), CARD_BG)
    cdraw = ImageDraw.Draw(card_img)
    cdraw.rectangle(
        [0, 0, TPL_CARD_W * S - 1, TPL_CARD_H * S - 1],
        fill=CARD_BG,
        outline=BORDER_COLOR,
        width=TPL_BORDER_W * S,
    )
    _draw_card_content(cdraw, 0, 0, TPL_CARD_W * S, TPL_CARD_H * S, date_obj, title, u=float(S))
    card_1x = card_img.resize((TPL_CARD_W, TPL_CARD_H), Image.Resampling.LANCZOS)
    base.paste(card_1x, (TPL_CARD_LEFT, TPL_CARD_TOP))
    return base


def render_pure_card_canvas(
    date_obj: dt.date,
    width: int,
    height: int,
    title: str = "AI 早报",
    card_scale: float = 1.0,
) -> Image.Image:
    """纯代码 2× 超采样渲染无人物的居中瑞士网格卡片（适合 1:1 小图或无人物备选）。"""
    S = 2
    W, H = width * S, height * S
    u = S * card_scale

    im = Image.new("RGB", (W, H), BG_COLOR)
    draw = ImageDraw.Draw(im)

    pitch = round(43 * u)
    cx, cy = W // 2, H // 2
    x0 = (cx - pitch // 2) % pitch
    y0 = (cy - pitch // 2) % pitch
    grid_w = max(1, round(1.25 * S))
    for x in range(x0, W, pitch):
        draw.line([(x, 0), (x, H)], fill=GRID_COLOR, width=grid_w)
    for y in range(y0, H, pitch):
        draw.line([(0, y), (W, y)], fill=GRID_COLOR, width=grid_w)

    card_w = round(515 * u)
    card_h = round(584 * u)
    sh_dx = round(16 * u)
    sh_dy = round(16 * u)
    border_w = max(2, round(5 * u))

    left = (W - card_w - sh_dx // 2) // 2
    top = (H - card_h - sh_dy // 2) // 2
    right = left + card_w
    bottom = top + card_h

    draw.rectangle([left + sh_dx, top + sh_dy, right + sh_dx, bottom + sh_dy], fill=SHADOW_COLOR)
    draw.rectangle([left, top, right, bottom], fill=CARD_BG, outline=BORDER_COLOR, width=border_w)
    _draw_card_content(draw, left, top, card_w, card_h, date_obj, title, u=u)

    return im.resize((width, height), Image.Resampling.LANCZOS)


def main() -> int:
    parser = argparse.ArgumentParser(description="生成 AI 早报公众号高清封面图（2.35:1 + 可选 1:1 纯卡片）")
    parser.add_argument(
        "--date",
        default=dt.date.today().isoformat(),
        help="目标日期 YYYY-MM-DD（默认今天）",
    )
    parser.add_argument("--title", default="AI 早报", help="卡片主标题（默认：AI 早报）")
    parser.add_argument("--width", type=int, default=1800, help="头图宽度（默认 1800）")
    parser.add_argument("--height", type=int, default=766, help="头图高度（默认 766，2.35:1）")
    parser.add_argument("--out", default="", help="输出路径（默认 output/YYYY-MM-DD/cover.png）")
    parser.add_argument("--no-mascot", action="store_true", help="不使用人物底图，仅生成居中纯网格卡片")
    parser.add_argument("--square", action="store_true", help="（兼容参数）生成 900×900 的 1:1 纯卡片方形封面（现已默认开启）")
    parser.add_argument("--no-square", action="store_true", help="跳过生成 900×900 的 cover-1x1.png")
    args = parser.parse_args()

    try:
        date_obj = dt.date.fromisoformat(args.date)
    except ValueError:
        print(f"错误：日期格式须为 YYYY-MM-DD，收到：{args.date}", file=sys.stderr)
        return 1

    out_path = Path(args.out) if args.out else (REPO_ROOT / "output" / args.date / "cover.png")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    use_mascot = (not args.no_mascot) and MASCOT_TEMPLATE.is_file()
    if use_mascot:
        wide = render_mascot_cover(date_obj, title=args.title)
        if (args.width, args.height) != (TPL_W, TPL_H):
            wide = wide.resize((args.width, args.height), Image.Resampling.LANCZOS)
        mode_note = "人物海报版，微信 1:1 框左移居中即可截纯方框"
    else:
        wide = render_pure_card_canvas(
            date_obj,
            args.width,
            args.height,
            title=args.title,
            card_scale=args.height / 766.0,
        )
        mode_note = "纯卡片居中版"

    wide.save(out_path, "PNG", optimize=True)
    print(
        f"已生成公众号封面（{args.width}×{args.height} · {mode_note}）："
        f"{out_path}（{out_path.stat().st_size // 1024} KB）"
    )

    if not args.no_square:
        sq_path = out_path.with_name(f"{out_path.stem}-1x1.png")
        sq = render_pure_card_canvas(date_obj, 900, 900, title=args.title, card_scale=900.0 / 766.0)
        sq.save(sq_path, "PNG", optimize=True)
        print(f"已生成 1:1 纯卡片小图（900×900）：{sq_path}（{sq_path.stat().st_size // 1024} KB）")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
