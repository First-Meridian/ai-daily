#!/usr/bin/env python3
"""
AI Daily 公众号成稿自动化规范质检脚本（纯 Python 3 标准库）。

定位：
  - 把 editorial-guide.md 与 SKILL.md 第 5 步中所有「确定性机械红线」交给代码 100% 稳定拦截，
    让 LLM 复查聚焦于脚本无法替代的语义层工作（事实核对、相对时间北京时间换算准确性、人话可读性）。
  - 可独立执行，也由 scripts/render_wechat.py 在渲染前自动调用。

用法：
  python scripts/lint_article.py output/2026-12-11/article.md
  python scripts/lint_article.py output/2026-12-11/article.md --show-times
  python scripts/lint_article.py output/2026-12-11/article.md --strict
  python scripts/lint_article.py output/2026-12-11/article.md --json
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import re
import sys
from pathlib import Path
from typing import Any

# Windows 终端 UTF-8 安全输出
for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

ROOT_DIR = Path(__file__).resolve().parent.parent
OUTPUT_DIR = ROOT_DIR / "output"

VALID_DOTS = ("🟢", "🟡", "🟠", "🟣")
ALL_DOT_CHARS = "🟢🟡🟠🟣🔵💬"

# ---- 共同硬红线规则（适用于正文与贴图文案；自动跳过 HTML 注释与 wechat-meta）----

# 社媒 @handle（排除邮箱 a@b.com 与 npm scoped 包名 @scope/pkg）
HANDLE_RE = re.compile(r"(?<![A-Za-z0-9._%+-])@([A-Za-z0-9_]{2,30})(?![A-Za-z0-9_./-])")

# 禁止出现的社媒“账号”修饰表述
BANNED_ACCOUNT_PHRASE_RE = re.compile(
    r"(?:代码追踪账号|灰度追踪账号|X\s*账号|推特账号|爆料账号|官方账号)"
)

# 海外时区残留（精确词边界，避免误伤 GPT / PPT / 14pt / Meta）
FOREIGN_TZ_CN_RE = re.compile(r"(?:太平洋时间|美西时间|美东时间|东部时间|美国西部时间|美国东部时间|夏令时|冬令时)")
FOREIGN_TZ_EN_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:PST|PDT|EST|EDT|CST|CDT|MST|MDT|UTC|GMT|PT|ET)(?![A-Za-z0-9_-])"
)

# 禁用夸张空话、AI 味连接词、假大空收尾与冗余免责语（同步 editorial-guide.md 第 7 节）
BANNED_CLICHE_PATTERNS: list[tuple[str, re.Pattern[str], str]] = [
    (
        "banned_hype",
        re.compile(r"(?:颠覆性|划时代|史诗级|炸裂|重磅来袭|一夜变天|迈入新纪元|打响了.{0,8}第一枪)"),
        "禁用夸张空话",
    ),
    (
        "banned_connector",
        re.compile(r"(?:值得注意的是|总而言之|综上所述|不仅如此，更为关键的是|是一把双刃剑)"),
        "禁用机械 AI 连接词",
    ),
    (
        "banned_outro",
        re.compile(r"(?:让我们拭目以待|未来已来|唯有不断学习|以上就是今天的\s*AI\s*(?:早报|日报)|欢迎在评论区)"),
        "禁用假大空/文末收尾套话",
    ),
    (
        "banned_disclaimer",
        re.compile(r"(?:尚未官宣|尚未获官方证实|未获官方证实|谨慎看待|切勿当作实锤|以官方公布为准|待证实)"),
        "禁用冗余免责语（请直接用圆点颜色与精准动词表达）",
    ),
]

# 内部溯源痕迹 / 零碎社媒互动格式
INTERNAL_TRACE_RE = re.compile(
    r"(?:\[原\s*#\d+|合并自\s*\d*\s*源|经\s*Techmeme|\bList\s*[123]\b|(?<![A-Za-z0-9])T[1-6](?=\s|级|源|信源))"
)
ENGAGEMENT_NOISE_RE = re.compile(r"\d[\d,]*\s*赞\s*/\s*\d[\d,]*\s*(?:转|评|浏览)")

# 正文版面结构检查
BANNED_BUCKET_H2_RE = re.compile(r"(?:其[他它]\s*(?:国产|海外)\s*模型)")
H3_TEXT_LABEL_RE = re.compile(
    r"^[🟢🟡🟠🟣]\s*(?:已官宣|官方|强线索|线索|业内传闻|传闻|社区反馈|社区)(?:[：:\s]|$)"
)
STANDALONE_SOURCE_RE = re.compile(r"^(?:📌\s*)?(?:\*\*)?(?:信息源|来源)(?:\*\*)?[：:]")
REDUNDANT_DATE_HEADER_RE = re.compile(
    r"(?:\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日|\d{4}-\d{2}-\d{2}|收录时段|第\s*\d+\s*期)"
)
BARE_URL_RE = re.compile(r"https?://[^\s)>\]\"']+")

# 贴图文案纯文本纯净度检查
POST_MD_BOLD_RE = re.compile(r"\*\*[^*]+\*\*")
POST_MD_CODE_RE = re.compile(r"`[^`]+`")
POST_MD_LINK_RE = re.compile(r"\[[^\]]+\]\(https?://[^)]+\)")
POST_MD_PREFIX_RE = re.compile(r"^(?:#{1,6}\s+|[-*+]\s+|\d+[.、]\s+)")
POST_BRACKET_TAG_RE = re.compile(r"【[^】]{1,20}】")

# 相对时间词（用于 --show-times 辅助 LLM 第 5 步语义核对换算）
RELATIVE_TIME_RE = re.compile(
    r"(?:今明两天|今明|明后两天|明后|今天|今日|明天|明日|昨天|昨日|后天|前天|昨晚|今晚|昨夜|今晨|"
    r"上月|下月|明年|去年|本周|上周|下周|即日起|今日起|刚刚|"
    r"\d+\s*小时内|限时\s*\d+\s*[天日周小时])"
)


@dataclasses.dataclass
class LintIssue:
    severity: str       # "ERROR" | "WARN"
    code: str
    scope: str          # "meta" | "post" | "body"
    line: int           # 1-based line number (0 = file-level)
    message: str
    snippet: str = ""

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass
class TimeMention:
    scope: str
    line: int
    terms: list[str]
    snippet: str

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass
class LintResult:
    path: str
    issues: list[LintIssue]
    stats: dict[str, Any]
    time_mentions: list[TimeMention]

    @property
    def error_count(self) -> int:
        return sum(1 for x in self.issues if x.severity == "ERROR")

    @property
    def warn_count(self) -> int:
        return sum(1 for x in self.issues if x.severity == "WARN")

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "error_count": self.error_count,
            "warn_count": self.warn_count,
            "stats": self.stats,
            "issues": [i.to_dict() for i in self.issues],
            "time_mentions": [t.to_dict() for t in self.time_mentions],
        }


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


def _shorten(text: str, limit: int = 72) -> str:
    s = re.sub(r"\s+", " ", text).strip()
    if len(s) > limit:
        return s[: limit - 1] + "…"
    return s


def _count_body_chars(body_lines: list[str]) -> int:
    text = "\n".join(body_lines)
    plain = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
    plain = re.sub(r"<!--.*?-->", "", plain, flags=re.DOTALL)
    plain = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", plain)
    cjk = len(re.findall(r"[\u4e00-\u9fff]", plain))
    words = len(re.findall(r"[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*", plain))
    return cjk + words


def _split_post_paragraphs(post_text: str) -> list[str]:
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


def _strip_inline_html_comments(line: str, in_comment: bool) -> tuple[str, bool]:
    """逐行剥离 HTML 注释内容，保留注释外的真实文本，确保精确行号不漂移。"""
    out: list[str] = []
    pos = 0
    n = len(line)
    while pos < n:
        if in_comment:
            end_idx = line.find("-->", pos)
            if end_idx == -1:
                return "".join(out), True
            in_comment = False
            pos = end_idx + 3
        else:
            start_idx = line.find("<!--", pos)
            if start_idx == -1:
                out.append(line[pos:])
                break
            out.append(line[pos:start_idx])
            in_comment = True
            pos = start_idx + 4
    return "".join(out), in_comment


def _check_shared_prose_rules(
    text: str,
    line_no: int,
    scope: str,
    issues: list[LintIssue],
    time_mentions: list[TimeMention],
) -> None:
    if not text.strip():
        return

    # 1. @handle 检查（允许反引号内的 scoped 包名如 `@scope/pkg`）
    check_text = re.sub(r"`@[A-Za-z0-9_-]+/[^`]+`", "", text)
    handles = [f"@{m.group(1)}" for m in HANDLE_RE.finditer(check_text)]
    if handles:
        issues.append(
            LintIssue(
                severity="ERROR",
                code="leaked_handle",
                scope=scope,
                line=line_no,
                message=f"出现社媒账号名：{', '.join(dict.fromkeys(handles))}（正文与贴图一律禁写 @handle）",
                snippet=_shorten(text),
            )
        )

    # 2. 禁止账号类修饰语
    acct_hits = list(dict.fromkeys(m.group(0) for m in BANNED_ACCOUNT_PHRASE_RE.finditer(text)))
    if acct_hits:
        issues.append(
            LintIssue(
                severity="ERROR",
                code="banned_account_phrase",
                scope=scope,
                line=line_no,
                message=f"出现禁用账号表述：{', '.join(acct_hits)}（改用“据爆料/据报道/XX 官方”等自然引导词）",
                snippet=_shorten(text),
            )
        )

    # 3. 海外时区残留
    tz_hits = list(dict.fromkeys(
        [m.group(0) for m in FOREIGN_TZ_CN_RE.finditer(text)]
        + [m.group(0) for m in FOREIGN_TZ_EN_RE.finditer(text)]
    ))
    if tz_hits:
        issues.append(
            LintIssue(
                severity="ERROR",
                code="foreign_timezone",
                scope=scope,
                line=line_no,
                message=f"残留海外时区标签：{', '.join(tz_hits)}（须静默换算为北京时间）",
                snippet=_shorten(text),
            )
        )

    # 4. 禁用夸张词 / AI 味连接词 / 结尾套话 / 冗余免责语
    for code, pat, desc in BANNED_CLICHE_PATTERNS:
        hits = list(dict.fromkeys(m.group(0) for m in pat.finditer(text)))
        if hits:
            issues.append(
                LintIssue(
                    severity="ERROR",
                    code=code,
                    scope=scope,
                    line=line_no,
                    message=f"{desc}：{', '.join(hits)}",
                    snippet=_shorten(text),
                )
            )

    # 5. 内部溯源/聚合痕迹
    trace_hits = list(dict.fromkeys(m.group(0) for m in INTERNAL_TRACE_RE.finditer(text)))
    if trace_hits:
        issues.append(
            LintIssue(
                severity="ERROR",
                code="internal_trace",
                scope=scope,
                line=line_no,
                message=f"残留内部溯源/聚合标记：{', '.join(trace_hits)}",
                snippet=_shorten(text),
            )
        )

    # 6. 零碎社媒互动统计
    eng_hits = list(dict.fromkeys(m.group(0) for m in ENGAGEMENT_NOISE_RE.finditer(text)))
    if eng_hits:
        issues.append(
            LintIssue(
                severity="ERROR",
                code="engagement_noise",
                scope=scope,
                line=line_no,
                message=f"残留零碎互动统计：{', '.join(eng_hits)}",
                snippet=_shorten(text),
            )
        )

    # 7. 记录相对时间词（供 LLM 语义复查时快速锚定）
    time_hits = list(dict.fromkeys(m.group(0) for m in RELATIVE_TIME_RE.finditer(text)))
    if time_hits:
        time_mentions.append(
            TimeMention(
                scope=scope,
                line=line_no,
                terms=time_hits,
                snippet=_shorten(text),
            )
        )


def lint_markdown(md_text: str, path_label: str = "<memory>") -> LintResult:
    normalized = md_text.replace("\r\n", "\n").replace("\r", "\n")
    raw_lines = normalized.split("\n")

    issues: list[LintIssue] = []
    time_mentions: list[TimeMention] = []

    has_meta = False
    has_post = False
    meta_lines: list[tuple[int, str]] = []
    post_lines: list[tuple[int, str]] = []
    body_lines: list[tuple[int, str]] = []

    in_meta = False
    in_post = False
    in_comment = False
    in_code = False

    meta_start_re = re.compile(r"<!--\s*wechat-meta-start\s*-->", re.IGNORECASE)
    meta_end_re = re.compile(r"<!--\s*wechat-meta-end\s*-->", re.IGNORECASE)
    post_start_re = re.compile(r"<!--\s*wechat-post-start\s*-->", re.IGNORECASE)
    post_end_re = re.compile(r"<!--\s*wechat-post-end\s*-->", re.IGNORECASE)

    # 1. 按区块切分并保留精确 1-based 行号
    for idx, line in enumerate(raw_lines, 1):
        if not in_meta and not in_post:
            if meta_start_re.search(line):
                has_meta = True
                in_meta = True
                if meta_end_re.search(line):
                    in_meta = False
                continue
            if post_start_re.search(line):
                has_post = True
                in_post = True
                if post_end_re.search(line):
                    in_post = False
                continue
        elif in_meta:
            if meta_end_re.search(line):
                in_meta = False
                continue
            meta_lines.append((idx, line))
            continue
        elif in_post:
            if post_end_re.search(line):
                in_post = False
                continue
            post_lines.append((idx, line))
            continue

        stripped = line.strip()
        if stripped.startswith("```"):
            in_code = not in_code
            body_lines.append((idx, line))
            continue
        if in_code:
            body_lines.append((idx, line))
            continue

        clean_line, in_comment = _strip_inline_html_comments(line, in_comment)
        body_lines.append((idx, clean_line))

    if in_meta:
        issues.append(LintIssue("ERROR", "unclosed_meta", "meta", 0, "未闭合的 <!-- wechat-meta-start --> 区块"))
    if in_post:
        issues.append(LintIssue("ERROR", "unclosed_post", "post", 0, "未闭合的 <!-- wechat-post-start --> 区块"))

    # 2. 检查 wechat-meta（备选标题长度提醒）
    if not has_meta:
        issues.append(LintIssue("WARN", "missing_meta", "meta", 0, "未找到 <!-- wechat-meta-start --> 备选标题/摘要区块"))
    else:
        in_titles = False
        in_summary = False
        for line_no, raw in meta_lines:
            s = raw.strip()
            if s.startswith("【备选标题"):
                in_titles, in_summary = True, False
                continue
            if s.startswith("【公众号摘要"):
                in_titles, in_summary = False, True
                continue
            if s.startswith("【"):
                in_titles, in_summary = False, False
                continue
            if in_titles and s:
                m_t = re.match(r"^\d+[.、]\s*(?:[（(][^）)]{1,12}[）)]\s*)?(.+)$", s)
                if m_t:
                    title_clean = m_t.group(1).strip()
                    if len(title_clean) > 64:
                        issues.append(
                            LintIssue(
                                "WARN",
                                "title_too_long",
                                "meta",
                                line_no,
                                f"备选标题超出微信公众号 64 字上限（当前 {len(title_clean)} 字）",
                                snippet=_shorten(title_clean),
                            )
                        )
            elif in_summary and s and len(s) > 120:
                issues.append(
                    LintIssue(
                        "WARN",
                        "summary_too_long",
                        "meta",
                        line_no,
                        f"公众号摘要超出微信 120 字上限（当前 {len(s)} 字）",
                        snippet=_shorten(s),
                    )
                )

    # 3. 检查 wechat-post（贴图文案）
    post_raw_text = "\n".join(ln for _, ln in post_lines)
    post_paragraphs = _split_post_paragraphs(post_raw_text)
    post_chars = len("\n\n".join(post_paragraphs)) if post_paragraphs else 0

    if not has_post or not post_paragraphs:
        issues.append(
            LintIssue("ERROR", "missing_post", "post", 0, "缺少必填的 <!-- wechat-post-start --> 每日口语版贴图文案")
        )
    else:
        post_first_line = post_lines[0][0] if post_lines else 0
        if post_chars > 1000:
            issues.append(
                LintIssue(
                    "ERROR",
                    "post_over_limit",
                    "post",
                    post_first_line,
                    f"贴图文案超出 1,000 字硬红线（当前 {post_chars} 字，超出 {post_chars - 1000} 字）",
                )
            )
        elif post_chars > 950:
            issues.append(
                LintIssue(
                    "WARN",
                    "post_near_limit",
                    "post",
                    post_first_line,
                    f"贴图文案逼近 1,000 字红线（当前 {post_chars} 字，建议 650~900 字）",
                )
            )
        elif post_chars < 400:
            issues.append(
                LintIssue(
                    "WARN",
                    "post_too_short",
                    "post",
                    post_first_line,
                    f"贴图文案偏短（当前 {post_chars} 字，建议 650~900 字）",
                )
            )
        if len(post_paragraphs) < 3 or len(post_paragraphs) > 9:
            issues.append(
                LintIssue(
                    "WARN",
                    "post_paragraph_count",
                    "post",
                    post_first_line,
                    f"贴图文案共 {len(post_paragraphs)} 段（建议 5~7 个自然段）",
                )
            )

        for line_no, text in post_lines:
            s = text.strip()
            if not s:
                continue
            _check_shared_prose_rules(s, line_no, "post", issues, time_mentions)
            if POST_BRACKET_TAG_RE.search(s):
                issues.append(
                    LintIssue(
                        "ERROR",
                        "post_bracket_heading",
                        "post",
                        line_no,
                        "贴图文案禁止使用【】分类标签",
                        snippet=_shorten(s),
                    )
                )
            if (
                POST_MD_BOLD_RE.search(s)
                or POST_MD_CODE_RE.search(s)
                or POST_MD_LINK_RE.search(s)
                or POST_MD_PREFIX_RE.match(s)
            ):
                issues.append(
                    LintIssue(
                        "ERROR",
                        "post_markdown_syntax",
                        "post",
                        line_no,
                        "贴图文案须纯文本直出，禁止使用 **、`、#、列表符号或 Markdown 链接",
                        snippet=_shorten(s),
                    )
                )
            if BARE_URL_RE.search(s):
                issues.append(
                    LintIssue(
                        "ERROR",
                        "post_bare_url",
                        "post",
                        line_no,
                        "贴图文案不应包含裸露网址",
                        snippet=_shorten(s),
                    )
                )

    # 4. 检查正文版面结构与逐行红线
    first_non_empty_seen = False
    in_highlights = False
    in_body_code = False
    item_count = 0
    open_h3: tuple[int, str, bool] | None = None  # (line_no, title, has_body_para)

    def close_open_h3() -> None:
        nonlocal open_h3
        if open_h3 is not None:
            h_line, h_title, has_para = open_h3
            if not has_para:
                issues.append(
                    LintIssue(
                        "ERROR",
                        "h3_missing_body",
                        "body",
                        h_line,
                        "条目 ### 标题下方缺少独立正文段落（禁止将正文直接拼在标题行后）",
                        snippet=_shorten(h_title),
                    )
                )
            open_h3 = None

    for line_no, text in body_lines:
        s = text.strip()
        if s.startswith("```"):
            in_body_code = not in_body_code
            continue
        if in_body_code or not s:
            continue

        # 正文首行检查（顶部图例与禁止重复日期）
        if not first_non_empty_seen:
            first_non_empty_seen = True
            if s.startswith(">"):
                q_body = re.sub(r"^>\s?", "", s)
                if REDUNDANT_DATE_HEADER_RE.search(q_body):
                    issues.append(
                        LintIssue(
                            "ERROR",
                            "redundant_top_date",
                            "body",
                            line_no,
                            "正文开头不应写日期、期数或收录时段（标题与封面已含日期，仅保留圆点图例行）",
                            snippet=_shorten(s),
                        )
                    )
                dot_cnt = len(re.findall(f"[{ALL_DOT_CHARS}]", q_body))
                if dot_cnt < 2:
                    issues.append(
                        LintIssue(
                            "WARN",
                            "missing_top_legend",
                            "body",
                            line_no,
                            "正文首行引用块不像四色圆点图例栏（期望如 `> 🟢 官方　　🟡 线索　　🟠 传闻　　🟣 社区`）",
                            snippet=_shorten(s),
                        )
                    )
                continue
            else:
                issues.append(
                    LintIssue(
                        "WARN",
                        "missing_top_legend",
                        "body",
                        line_no,
                        "正文顶部缺少四色圆点图例栏（`> 🟢 官方　　🟡 线索　　🟠 传闻　　🟣 社区`）",
                        snippet=_shorten(s),
                    )
                )

        # 独立来源行检查
        if STANDALONE_SOURCE_RE.match(s):
            issues.append(
                LintIssue(
                    "ERROR",
                    "standalone_source_line",
                    "body",
                    line_no,
                    "禁止独立 `来源：` / `信息源：` 行（来源应自然融入正文句子）",
                    snippet=_shorten(s),
                )
            )

        # H1/H2/H3 标题结构检查
        m_h2 = re.match(r"^##\s+(.+)$", s)
        if m_h2:
            close_open_h3()
            h2_title = m_h2.group(1).strip()
            in_highlights = h2_title in ("重点速览", "今日重点", "核心速览")
            if BANNED_BUCKET_H2_RE.search(h2_title):
                issues.append(
                    LintIssue(
                        "ERROR",
                        "banned_bucket_heading",
                        "body",
                        line_no,
                        f"禁止打包分区标题 `{h2_title}`（每个有消息的厂商须单独开 `##` 模块）",
                        snippet=_shorten(s),
                    )
                )
            _check_shared_prose_rules(h2_title, line_no, "body", issues, time_mentions)
            continue

        m_h3 = re.match(r"^###\s+(.+)$", s)
        if m_h3:
            close_open_h3()
            item_count += 1
            in_highlights = False
            h3_raw = m_h3.group(1).strip()
            if h3_raw.startswith("💬"):
                issues.append(
                    LintIssue(
                        "ERROR",
                        "legacy_community_dot",
                        "body",
                        line_no,
                        "正文 `###` 应使用紫色圆点 `🟣` 而非 `💬`",
                        snippet=_shorten(s),
                    )
                )
            elif not any(h3_raw.startswith(d) for d in VALID_DOTS):
                issues.append(
                    LintIssue(
                        "ERROR",
                        "missing_h3_dot",
                        "body",
                        line_no,
                        "条目 `###` 标题开头缺少实心圆点（须为 🟢 / 🟡 / 🟠 / 🟣 之一）",
                        snippet=_shorten(s),
                    )
                )
            elif H3_TEXT_LABEL_RE.match(h3_raw):
                issues.append(
                    LintIssue(
                        "ERROR",
                        "h3_text_label",
                        "body",
                        line_no,
                        "正文 `###` 只保留实心圆点，不得附加“官方/线索/传闻/社区”文字标签",
                        snippet=_shorten(s),
                    )
                )
            open_h3 = (line_no, h3_raw, False)
            _check_shared_prose_rules(h3_raw, line_no, "body", issues, time_mentions)
            continue

        # 重点速览内部风格检查
        if in_highlights:
            if re.match(r"^\d+[.、]\s+", s):
                issues.append(
                    LintIssue(
                        "ERROR",
                        "highlight_numbered",
                        "body",
                        line_no,
                        "「重点速览」应使用 `- ` 无序列表，不加数字序号",
                        snippet=_shorten(s),
                    )
                )
            if re.match(r"^[-*+]\s+【", s):
                issues.append(
                    LintIssue(
                        "ERROR",
                        "highlight_bracket_prefix",
                        "body",
                        line_no,
                        "「重点速览」不加 `【】` 分类前缀，请将厂商名自然写入句子",
                        snippet=_shorten(s),
                    )
                )
        elif open_h3 is not None and not s.startswith("#"):
            open_h3 = (open_h3[0], open_h3[1], True)

        # 检查正文是否残留裸露 URL（忽略 Markdown 链接中的 URL？按规范正文也不应保留文末 URL 列表）
        plain_no_md_link = re.sub(r"\[([^\]]+)\]\(https?://[^)]+\)", r"\1", s)
        if BARE_URL_RE.search(plain_no_md_link):
            issues.append(
                LintIssue(
                    "ERROR",
                    "body_bare_url",
                    "body",
                    line_no,
                    "正文出现裸露 URL（原始链接保留在 digest.md 或隐形 HTML 注释中即可）",
                    snippet=_shorten(s),
                )
            )

        _check_shared_prose_rules(s, line_no, "body", issues, time_mentions)

    close_open_h3()

    body_chars = _count_body_chars([ln for _, ln in body_lines])

    stats = {
        "body_chars": body_chars,
        "item_count": item_count,
        "post_chars": post_chars,
        "post_paragraphs": len(post_paragraphs),
        "has_meta": has_meta,
        "has_post": has_post,
        "time_mention_count": len(time_mentions),
    }
    return LintResult(
        path=path_label,
        issues=issues,
        stats=stats,
        time_mentions=time_mentions,
    )


def lint_file(article_path: Path) -> LintResult:
    text = article_path.read_text(encoding="utf-8")
    return lint_markdown(text, path_label=str(article_path))


def format_report(result: LintResult, show_times: bool = False) -> str:
    st = result.stats
    status = "✅ 通过" if result.error_count == 0 else f"❌ 发现 {result.error_count} 处硬违规"
    warn_part = f" · {result.warn_count} 条提醒" if result.warn_count else ""
    lines = [
        f"[规范质检] {status}{warn_part} — {result.path}",
        f"  统计：正文约 {st['body_chars']} 字（{st['item_count']} 条）"
        f"｜贴图文案 {st['post_chars']} / 1000 字（{st['post_paragraphs']} 段）"
        f"｜相对时间词 {st['time_mention_count']} 处",
    ]
    for iss in result.issues:
        icon = "❌" if iss.severity == "ERROR" else "⚠️"
        loc = f"L{iss.line}" if iss.line > 0 else "全局"
        scope_map = {"meta": "meta", "post": "贴图", "body": "正文"}
        sc = scope_map.get(iss.scope, iss.scope)
        lines.append(f"  {icon} [{iss.severity}][{sc} {loc}] ({iss.code}) {iss.message}")
        if iss.snippet:
            lines.append(f"      ↳ {iss.snippet}")

    if show_times and result.time_mentions:
        lines.append("  ⏱️ 相对时间词复查清单（请人工/LLM 对照原帖精确时间核验北京时间换算）：")
        scope_map = {"meta": "meta", "post": "贴图", "body": "正文"}
        for tm in result.time_mentions:
            sc = scope_map.get(tm.scope, tm.scope)
            lines.append(f"      - [{sc} L{tm.line}] {', '.join(tm.terms)} → {tm.snippet}")

    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="AI Daily 公众号成稿自动化规范质检工具")
    parser.add_argument("target", help="article.md 路径、日期目录或 YYYY-MM-DD")
    parser.add_argument("--strict", action="store_true", help="存在 ERROR 时返回退出码 1（默认存在 ERROR 即返回 1；此参数保留显式语义）")
    parser.add_argument("--warn-only", action="store_true", help="仅打印报告，存在 ERROR 也返回退出码 0")
    parser.add_argument("--show-times", action="store_true", help="额外列出全文相对时间词及行号，辅助核对北京时间换算")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出结果")
    args = parser.parse_args()

    article_path = resolve_article_path(args.target)
    if not article_path.is_file():
        print(f"错误：找不到文章文件 {article_path}", file=sys.stderr)
        return 2

    result = lint_file(article_path)
    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(format_report(result, show_times=args.show_times))

    if result.error_count > 0 and not args.warn_only:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
