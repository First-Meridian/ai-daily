# AI Daily — 微信公众号 AI 前沿日报工作台

面向**关注 AI 前沿动向的普通人**，采用 **「轻量抓取脚本 + Antigravity 写作 Skill」** 组合：

- **确定性工作交给脚本（纯 Python 3 标准库，零 `pip install`）**：并发抓取官博 RSS、灰度爆料站、GitHub SDK Releases、Reddit、Hacker News、Hugging Face Daily Papers；自动同日跨源聚合、SQLite 跨天去重、合并手动线索池，并渲染带内联样式的公众号 HTML。
- **判断与创作交给 Skill**：自动读取 X List 浏览器线索、把同一件事的「官宣 + 爆料 + 社区吐槽」聚成一条、打上可信度标签（`🟢 已官宣` / `🟡 强线索` / `🟠 业内传闻`），写成普通人爱看的大白话公众号文章。

---

## 目录结构

```text
ai-daily/
├── config/
│   ├── sources.json           # 自动抓取信源配置（含默认代理与 AI 关键词）
│   ├── local.json             # （可选，已 gitignore）本地代理端口等个人覆盖配置
│   └── x_watchlist.json       # X 核心账号分级表 + 你的 3 个 X List 链接位
├── assets/
│   └── cover_template_mascot.png # 浅色瑞士网格 + 小鲸鱼女仆封面底图（预留 1:1 纯卡片安全间距）
├── scripts/
│   ├── common.py              # 公共底层工具（代理优先级、SSL、图片 URL 规范化）
│   ├── fetch.py               # 全网抓取（单源不限条数）+ --plan 抓前规划 + 期次 draft/committed 去重 + X 分 List 水位
│   ├── lint_article.py        # 确定性成稿规范质检（拦截 @handle/时区/套话/版面/贴图超字数）
│   ├── fetch_media.py         # 混合模式配图下载与截图归档（支持隐形注释锚定与改序安全重编号）
│   ├── render_wechat.py       # Markdown -> 公众号内联样式 HTML（含质检、标题摘要复制、封面预览与自动定稿提交）
│   └── generate_cover.py      # 封面自动换日期脚本（1800×766 + 900×900，依赖 Pillow）
├── inbox/
│   ├── TEMPLATE.md            # 手动线索模板
│   ├── YYYY-MM-DD.md          # 你平时刷 X/群聊随手丢进来的猛料
│   └── YYYY-MM-DD-x.md        # 浏览器读取 X List 自动写入的汇总
├── data/
│   └── seen.db                # 运行 fetch.py 后自动生成的期次状态、已定稿去重、RSS 条件缓存与 X 分 List 水位库
├── output/
│   └── YYYY-MM-DD/
│       ├── raw.json           # 当日结构化原始素材
│       ├── digest.md          # 合并 Inbox 后的分类素材简报
│       ├── article.md         # 公众号 Markdown 成稿（含顶部元信息、≤1000 字贴图文案与可选隐形来源注释）
│       ├── article-numbered.md# 自动生成的带 [01]..[NN] 编号终稿（与 images/NN-* 一一对应）
│       ├── article.html       # 浏览器打开即可一键复制标题/摘要/正文/贴图并预览封面的排版文件
│       ├── media_manifest.json# 按成稿顺序编号的配图/截图来源清单
│       ├── images/            # 按成稿编号命名的原图（01-1.jpg）与截图（01-tweet.png）及 INDEX.md
│       ├── cover.png          # 自动生成的 1800×766（2.35:1）人物海报头图
│       └── cover-1x1.png      # 自动生成的 900×900（1:1）纯方框分享小图
└── .agents/skills/ai-daily-wechat/
    ├── SKILL.md               # 工作区专属 Skill（Antigravity 自动发现）
    └── references/
        ├── triage-rules.md    # 8 条硬粗滤红线、T1~T6 择主合并与价值准入分流规范
        ├── taste-examples.md  # 主编口味校准本（随用户拍板自动沉淀 Few-shot 正反例）
        ├── editorial-guide.md # 写作规范、可信度铁律、人话翻译、去 AI 味词表
        └── article-template.md# 标准公众号栏目模板
```

---

## 首次配置（5 分钟）

### 1. 配置本地代理（如访问海外信源需要）

代理按 **`--no-proxy` / `--proxy` > 环境变量（`AI_DAILY_PROXY` / `HTTPS_PROXY` / `HTTP_PROXY`）> `config/local.json`（已 `.gitignore`，推荐填个人端口如 `{"proxy": "http://127.0.0.1:7890"}`）> [config/sources.json](config/sources.json) 默认值** 生效。

然后一键体检所有信源连通性：

```powershell
python scripts/fetch.py --check
```

若某个 RSS 官网改版导致失效，直接在 `config/sources.json` 里把它的 `"enabled"` 改为 `false`，或替换为你的 RSSHub / 镜像链接。

### 2. 在 X（Twitter）建 3 个 List（零成本拿核心爆料）

参考 [config/x_watchlist.json](config/x_watchlist.json) 里的分级账号清单，在 X 网页端建 3 个私有 List：

1. **AI 官方与负责人**（官方号 + CEO/产品负责人）
2. **AI 前瞻爆料与代码挖掘**（`@btibor91`、`@testingcatalog` 等）
3. **AI 一线实测与点评**（`@karpathy`、`@emollick`、`@simonw` 等）

建好后，把类似 `https://x.com/i/lists/123456789` 的链接填回 `config/x_watchlist.json` 的 `x_lists[].url`。顺手也可以加上你常关注的国内大模型团队账号。

---

## 每天 10 分钟日更流程

1. **平时随手记（可选）**
   刷手机看到猛料或 X 链接，运行 `python scripts/fetch.py --init-inbox` 生成 `inbox/YYYY-MM-DD.md` 贴进去。
2. **一键抓全网 + 读 X List + 出选题/成稿**
   直接在 Antigravity 对话里说：
   - **稳妥模式**：「帮我抓今天的 AI 日报，先读我的 X List，给我一份选题确认单」
   - **快捷模式**：「直接帮我出今天的 AI 公众号文章并排版」
   Agent 会自动触发 `ai-daily-wechat` Skill 完成全流程。
3. **人工 10 分钟终审 & 发布**
   - 核对 `🟠 业内传闻（待证实）` 条目措辞和原文链接。
   - 双击打开 `output/YYYY-MM-DD/article.html`，挑一个备选标题。
   - 点击顶部绿色按钮 **「一键复制正文到公众号」**，到微信公众号后台「写新文章」正文区 `Ctrl+V` 粘贴即可（每条新闻下方内联显示的配图预览仅用于预览定位，无论一键复制还是手动 `Ctrl+C` 都会自动跳过；需要哪张图直接从 `images/` 目录按文件名拖入即可）；如需使用微信**贴图**功能，点击上方蓝色卡片的 **「一键复制贴图文案」**（≤ 1,000 字口语版，自动保留段间空行；若输入框空行异常可改点「复制纯文本」）。

> **定时自动化提示**：想每天早上自动准备好简报或初稿，可以在对话中使用 `/schedule` 设置每日定时任务。

---

## 常用脚本命令

```powershell
# 体检信源连通性（不写文件与去重库）
python scripts/fetch.py --check

# 抓前时间规划（零网络）：自动根据上期已定稿记录推荐期次、起止时间与各 X List 水位
# 连续日更/同日加更衔接上期水位；断更 ≥1 天或首次运行默认「前一天 00:00 至现在」
python scripts/fetch.py --plan

# 按确认后的期次与起点抓取（单源不限条数；同日加更用 --edition 2026-12-14-2）
python scripts/fetch.py --edition 2026-12-14 --since "2026-12-13 00:00"

# 查看近期期次状态（draft / committed），或手动提交/撤回定稿状态
python scripts/fetch.py --list-editions
python scripts/fetch.py --commit --edition 2026-12-14
python scripts/fetch.py --uncommit --edition 2026-12-14

# 创建本期手记线索文件 inbox/<edition_id>.md
python scripts/fetch.py --init-inbox --edition 2026-12-14

# 指定代理或强制直连，并自定义时间窗口（例如最近 48 小时）
python scripts/fetch.py --proxy http://127.0.0.1:7890 --hours 48
python scripts/fetch.py --no-proxy --dry-run

# 仅演习，不写入 output 与 seen.db
python scripts/fetch.py --dry-run

# 刚往 inbox 补了新线索，跳过网络抓取直接重新合并去重 digest.md
python scripts/fetch.py --edition 2026-12-14 --only-inbox

# 成稿自动化规范质检（--show-times 额外输出相对时间词复查清单）
python scripts/lint_article.py output/2026-12-11/article.md --show-times

# 按最终成稿顺序生成配图清单，默认仅下载高权重重点条目原图（指定编号用 --items 1,4；全量用 --all）
python scripts/fetch_media.py output/2026-12-11/article.md --init --download

# 将浏览器截取的重点推文/榜单截图按成稿编号归档为 01-tweet.png
python scripts/fetch_media.py output/2026-12-11/article.md --import-shot 01 path/to/shot.png --tag tweet

# 渲染公众号 HTML（先质检并生成双尺寸封面，内嵌封面预览、标题/摘要一键复制与带编号终稿）
python scripts/render_wechat.py output/2026-12-11/article.md --strict-lint

# 单独生成某天双尺寸封面图（跳过 1:1 加 --no-square）
python scripts/generate_cover.py --date 2026-12-11
```

---

## 后续升级路径

- **全自动抓 X**：若后续不想手动/浏览器看 X List，接入 X 官方 API、RSSHub 或合规第三方 X 数据接口，只需在 `scripts/fetch.py` 里新增一个 source type 分支，编辑部 Skill 完全不用改。
- **自动推送公众号草稿箱**：稳定日更后，可补一个 `scripts/push_draft.py` 调用微信公众号 `draft/add` 接口（仍建议人工在草稿箱预览后再点发布）。
