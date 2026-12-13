---
name: ai-daily-wechat
description: >-
  End-to-end daily AI news curation and WeChat Official Account (微信公众号) drafting workflow
  for ordinary readers following cutting-edge AI trends. Use this skill when the user asks to
  fetch today's AI news, summarize their X (Twitter) Lists, triage AI leaks/rumors with community
  feedback, draft a daily AI WeChat article ("写今天的AI日报", "出今天的公众号文章", "抓取AI动态",
  "汇总X爆料"), or render an AI daily draft into WeChat-ready HTML.
---

# AI Daily 微信公众号编辑部 Skill

面向**关注 AI 前沿动向的普通人**，把「X 爆料/高管剧透 + 官博实锤 + 社区真实反馈」整合成**按模型/厂商分区、每条带明确信息源、非官方消息带醒目提示语、可直接粘贴发布**的微信公众号日更文章。

## 关键文件

- 信源配置：`config/sources.json`
- X 账号、List 与**分轮优化日志**：`config/x_watchlist.json`（`optimization_log`）
- 公共工具模块：`scripts/common.py`（统一代理优先级 `--proxy` > 环境变量 > `config/local.json` > `config/sources.json`、SSL 上下文与图片 URL 规范化）
- 抓取去重脚本：`scripts/fetch.py`（期次 `edition_id` + `draft/committed` 状态管理、`--plan` 抓前时间规划与 `--since` 精确起止、RSS 时间窗口前移 + SQLite ETag/Last-Modified 条件缓存 + 单源不限条数 + 各 List X 扫描时间水位 `x_watermarks` + Inbox 跨源同题自动归并印证与往期已定稿去重，提取候选图片 URL 写入 `raw.json`）
- 规范质检脚本：`scripts/lint_article.py`（确定性拦截 `@handle`、海外时区、禁用套话/免责语、版面结构错误及贴图格式/超字数，并输出相对时间词清单辅助 LLM 复查）
- 配图与截图归档脚本：`scripts/fetch_media.py`（混合模式：优先读取成稿隐形来源注释并按官方>追踪>媒体优先级并发下载原图 `01-1.jpg`、支持文章改序两阶段安全重编号、原图失败自动回退 `og:image` + 导入重点条目浏览器截图 `01-tweet.png` + 生成 `images/INDEX.md`）
- 公众号排版脚本：`scripts/render_wechat.py`（渲染前自动跑规范质检，先联动生成当日 `cover.png` / `cover-1x1.png`，再隔离渲染顶部备选标题/摘要一键复制卡、封面预览卡、`wechat-post` 贴图卡与 `images/` 内联预览，复制正文自动跳过所有非正文区域；渲染 `output/<edition_id>/article.html` 成功后自动将该期标记为 `committed`）
- 封面自动生成脚本：`scripts/generate_cover.py` + 固定底图 `assets/cover_template_mascot.png`（小鲸鱼女仆浅色瑞士网格海报风，默认同时输出 `1800×766` `2.35:1` 头图与 `900×900` `1:1` 纯方框分享小图）
- 素材梳理、同题合并与价值分流规范：[triage-rules.md](./references/triage-rules.md)
- 主编口味校准本（Few-shot 正反例，随用户拍板持续沉淀）：[taste-examples.md](./references/taste-examples.md)
- 写作铁律、非官方提示语与去 AI 味规范：[editorial-guide.md](./references/editorial-guide.md)
- 按模型分区的标准栏目模板：[article-template.md](./references/article-template.md)

## 发布档期与时间范围口径

- **目标发文**：默认早报档 **08:30 ~ 09:00**（北京时间 UTC+8），同时原生支持**一天多更**（自动新开 `YYYY-MM-DD-2` 独立期次，不覆盖早报）与**断更恢复**。
- **开抓前必先确认时间范围**：每次做日报前先跑 `python scripts/fetch.py --plan`（零网络），根据上一期已定稿（`committed`）记录自动给出建议范围并请用户确认后再抓取：
  - **连续日更**（昨天刚发过一期）：紧接昨天各 List `committed` 水位 → 现在（自动信源覆盖同区间 + 2h 缓冲）；
  - **同日加更**（今天已发过一期）：自动新开 `YYYY-MM-DD-2`，紧接今天上一期 `committed` 水位 → 现在；
  - **断更 1 天及以上 / 首次运行**：默认建议**前一天全部到现在**（即前一天北京时间 `00:00:00` → 现在），不把断更的几天全量拉出来；
  - 用户也可直接微调起止时间，由 `--since` 统一控制全网信源与 X Lists 截断线。
- **淡旺季节奏**：周二～周六消息最密；周日/周一（对应美国周末）若素材偏淡，按实际含金量自然精简，不硬凑水货。

## 执行流程

先确定目标期次 `edition_id`（默认由 `--plan` 自动推荐：当日首期 `YYYY-MM-DD`，同日加更 `YYYY-MM-DD-2`；下文路径中的 `output/YYYY-MM-DD/` 在同日加更时统一对应 `output/<edition_id>/`）。

### 0. 抓前时间范围确认 & X 账号优化待办检查（每次抓取前必做）

先执行一次零网络本地规划：
```powershell
python scripts/fetch.py --plan
```
脚本会自动读取 `data/seen.db` 的最近一期 `committed` 记录与 `config/x_watchlist.json` 的 `optimization_log`：
1. **向用户发出极简「抓前时间范围确认卡」**：明确列出建议期次 `edition_id`、模式（连续日更 / 今日加更 / 断更 N 天恢复 / 首次运行）、上一期已定稿时间、以及本次建议的起止时间范围（北京时间；连续日更/同日加更同时列出 3 个 X List 各自水位）。
2. **等待用户确认（或微调起止时间）后，再启动第 1 步全网抓取与 X 浏览器扫描**（仅当用户在首条指令里已经明确指定了具体起止时间或明确说“按默认时间直接抓”时可直接开抓）。
3. **同步检查 `optimization_log`**：只要存在未处理（`pending`）项，在同一条回复里按「第 n 次优化」分组提醒用户（列清 `id`、动作、`@handle`、所属 List 与简短建议）。若用户确认已处理，顺手把对应 `status` 改为 `done`（并同步更新 `accounts` / `handles_quick_view`）；若本次扫描 X 又发现新的刷屏号、失效号或高价值一手源，按需追加为 `round: n+1`。

### 1. 并行收集 X List 与全网自动信源（提速核心）

1. 检查 `inbox/` 下是否已有本期文件（`inbox/{edition_id}*.md`）。
2. **并行启动（不要串行干等）**：读取 `config/x_watchlist.json` 中的 `x_lists`，若用户要求抓 X 且至少有一个 `url` 非空，在**派发 `browser` subagent 扫描 X List 的同一轮**，并行运行：
   ```powershell
   python scripts/fetch.py --edition <edition_id> --since "<已确认起点>"
   ```
   先抓完 14 个全网免费信源（单源不限条数，几秒内完成；此时仅以 `draft` 草稿态落库，若中途放弃不发不会污染历史去重和水位）；等 X List 扫描完毕写入 `inbox/{edition_id}-x.md` 后，再跑一次 `python scripts/fetch.py --edition <edition_id> --only-inbox` 完成 Inbox 跨源同题归并印证、往期已定稿去重以及**暂存各 List 最新水位到 `data/seen.db`**（待第 7 步渲染成稿后自动定稿生效）。
3. **X List 高效批量 DOM 提取 + 按已确认时间水位严格截断（不设条数上限）**：
   - 在给 `browser` subagent 的任务指令中明确要求：
     - **不设推文条数上限**，严格按第 0 步用户确认后的**各 List 独立 `cutoff_utc`** 做时间截断（连续日更/同日加更按各 List 上期 `committed` 水位；断更恢复/手动改时间时按统一 `since_utc`）。
     - 每滚动一屏用一段 JS 批量读取当前 DOM 中所有 `article[data-testid="tweet"]`，一次性抽取：`@handle`、`<time datetime>`、`/status/<id>` 链接、正文文本、`pbs.twimg.com/media/...` 附图 URL、互动数、转推/引用关系，并显式标记 `is_pinned`（置顶帖）与 `is_retweet`（`socialContext` 含 `reposted` / `转帖` / `Retweeted` 的**纯转推**；注意**引用推文 Quote Tweet 属于原创发布，不计为纯转推**），按 status ID 在内存去重（**不逐条点开浪费时间**，仅在极少数高价值长帖被折叠时按需展开）。
     - **防转推旧时间误停红线**：由于 X 纯转推的 `<time datetime>` 显示的是原帖而非转发时间，只有当当前 List 内**连续遇到 3 条【非置顶、且非纯转推（即原创或引用）】推文**的 `datetime <= 该 List 的 cutoff_utc` 时，才**立即停止滚动**并切下一个 List（停滚前遇到的新转发旧帖可正常保留给后续去重）。
     - **技术防卡死兜底**：若当前 List **连续滚动 3 屏后已采集的唯一推文 ID 数量完全没有新增**（说明已滚到底部或触发 X 前端限流），立即停止当前 List 并注明 `stop_reason: "stalled_or_end"`，绝不死等。
     - **汇报各 List 新水位**：对每个 List，明确返回本次扫到的**最新一条【非置顶、且非纯转推（原创/引用）】推文**的精确 UTC ISO 时间（`latest_tweet_at`）和链接（`latest_tweet_url`），供下期无缝衔接。
   - **合规边界**：若 X 要求登录或出现验证/CAPTCHA，立即暂停并请用户在浏览器窗口中亲自登录或完成验证，绝不尝试绕过。
4. **单事单块写入 `inbox/{edition_id}-x.md`**：
   - 按 `inbox/TEMPLATE.md` 的 `## 标题` 格式写入 `inbox/{edition_id}-x.md`（**不要覆盖**用户手动写的 `inbox/{edition_id}.md`；有附图的帖子填 `- **配图**：url1, url2`）。
   - **单事单块红线**：**一件独立事件只写一个 `##` 块**，严禁把同一厂商的两件不同事件揉进同一个 `##` 块（同一件事的多条 X 帖子可以合并为一个 `##` 块并用 `- **补充链接**：` 汇总），既减少第 3 步拆块损耗，也杜绝第 6 步配图串台。
   - 每条务必保留精确 ISO 时间戳（`datetime`）以及原帖中的时间/钟点与时区原文（如 `"tomorrow"`、`Dec 10 at 9am PT`），方便后续精确换算为北京时间。
   - **记录 X 独立耗时与各 List 水位（必写）**：根据 `browser` 子代理启动/完成时间戳与各 List 返回的最新原创/引用推文时间，在 `inbox/{edition_id}-x.md` 顶部写入注释（`fetch.py` 会在合并时自动把各 List 的 `latest_tweet_at` 暂存到 `data/seen.db` 的 `x_watermarks` 表，成稿渲染提交后生效）：
     `<!-- x-timing: {"elapsed_ms": 总毫秒数, "started_at": "...", "ended_at": "...", "scanned_tweets": 扫描总条数, "lists": [{"id": "...", "scanned": N, "kept": M, "cutoff_utc": "...", "latest_tweet_at": "YYYY-MM-DDTHH:MM:SSZ", "latest_tweet_url": "https://x.com/.../status/...", "stop_reason": "watermark"}]} -->`（也可在运行 `fetch.py` 时传 `--x-seconds 秒数`）。
5. 若 `x_lists` 的 `url` 均为空且用户希望补齐当天 X 爆料，先提醒用户后续可填入 List 链接，并在本次用联网搜索做有限补漏（严格注明来源链接与发布时间）。

### 2. 自动抓取全网免费信源并合并去重

执行抓取脚本（脚本通过 `common.py` 按 `--proxy` > 环境变量 > `config/local.json` > `config/sources.json` 自动解析代理，单源不限条数，启用 RSS 时间过滤前移与 SQLite ETag/Last-Modified 条件缓存，仅过滤**其他已定稿（`committed`）期次**审阅过的旧闻，同一期次重复运行 100% 幂等，自动把与 Inbox 明显同一事件的自动信源归并到 Inbox 条目的 `跨源同题印证` 中，同时记录各源耗时到 `data/fetch_timings.jsonl` 与 `digest.md` 底部耗时表）：

```powershell
python scripts/fetch.py --edition <edition_id> --since "<已确认起点>"
```

- 如果全网信源已在第 1 步并行抓完、或刚补充了 `inbox/{edition_id}*.md`，跑：
  ```powershell
  python scripts/fetch.py --edition <edition_id> --only-inbox
  ```
- 如果大部分信源超时失败，提示用户检查代理设置（可用 `--no-proxy` 测试直连或在 `config/local.json` 覆盖本地代理端口），并用 `python scripts/fetch.py --check` 定位单个失效 RSS。
- 读取生成的 `output/{edition_id}/digest.md`。

### 3. 硬粗滤、同题合并与价值准入分流

执行本步前同时读取 [triage-rules.md](./references/triage-rules.md) 与 [taste-examples.md](./references/taste-examples.md)，严格按以下顺序梳理 `digest.md` 中的素材（**不限制每日篇幅上限**，但改为「价值准入、平庸默认淘汰」）：

1. **先拆单事 → 硬粗滤（8 条红线 + 增量保护）**：
   - 将 `inbox` 中的复合块拆成单条单事，先按 8 条红线直接砍掉**明显整件事都不要**的噪音（听证八卦、裁员/创投宏观、培训课程、无名小厂早期融资、纯夸赞/旧闻口水/泛聊、无新模型 ID 的常规 SDK/底层细节、局部机构禁用、个案吐槽），减少无效整合。
   - **增量保护条**：凡挂钩当天留存**新模型/大事件**的预告、实测、日期爆料或接入渠道，先放行进下一步当次源增量，不得误杀。
2. **同题多源合并 & 置信度择主（仅对留存条目）**：
   - 按 `T1 官方一手 > T2 核心当事人/权威外媒 > T3 实证代码/灰度追踪 > T4 垂直媒体/聚合 > T5 一线实测/社区 > T6 匿名爆料` 选主源；纯复述次源仅放元信息佐证，独有额外信息用括号显式归因补全（如 `据 @xxx 透露……`），绝不越级抬标。
   - 顶部附精简**合并明细表**与 `[原 #a, #b]` 溯源编号，保证零静默丢失。
3. **价值准入分流（3 个编辑直觉追问 + `taste-examples.md` 口味校准）**：
   - 对留存条目逐一用**「缺席测试 / 增量测试 / 饭桌测试」**三问并对照 `taste-examples.md` 历史正反例分流为两档（不限条数，够格即入）：
     - **🔥【核心必留 · 默认入选】**：包含 `模型与厂商`（`跨厂联合焦点` + 各具体厂商子区，强绑定某模型的社区反馈/实测/安全工具/免费活动并入该厂商子区）、`其它`（州/国家级监管、大行业落地、算力基建、实用工具、平台大盘数据）、`社区反馈`（不强绑定单一模型的跨模型硬数据讨论）。
     - **📋【候选池 · 默认不选，按需捞回】**：未踩 8 条红线、但三条直觉追问全答“否”的弱增量动态（如已有功能宣传片、官网新增更新日志页、小众第三方工具适配已发模型、仅补齐 Linux 包、常规社区量化、未上线小按钮线索、单一小幅跑分等），集中单列并附一句话归档理由；**哪怕来自顶级大厂官方号，未过三问也一律放 📋 候选池**。
   - **⚠️【疑似可过滤（待确认）】**：仅放拿不准是否踩中 8 条硬红线的边际项，注明疑似命中规则。
   - **🗑️【已过滤留底】**：放末尾，极简编号 + 标题 + 命中规则防误杀。
4. **内部审阅输出强制两行格式**（第二行必须用 `> ` 开头防 Markdown 合并成一行）：
   ```markdown
   **编号.** 【标记】主源（互动数据）（MM-DD HH:MM）｜合并自：次源...
   > 整合后的具体消息内容。（📋 候选池条目末尾附：归入候选理由）
   ```
- **强制标注可信度**（每条只能选其一）：
  - `🟢 已官宣` — 官方博客/账号/仓库正式发布
  - `🟡 强线索` — 高管明确暗示、前端代码/灰度截图、SDK/匿名榜单实证、权威媒体一手报道
  - `🟠 业内传闻（待证实）` — 爆料人消息、未证实截图或时间表
  - `🟣 社区反馈` — 开发者/普通人实测、对比评测或高赞社区吐槽
- **选题确认 & 口味校准本自动更新**：
  - 默认（或用户说“先看选题/汇总”）时，输出上述分档**选题确认单**，明确告知 **默认仅写 🔥 核心必留**（用户可回 `直接写`、`候选捞回 #X、#Y` 或 `主区去掉 #Z`），并附上**未处理的 X 账号优化提醒**，等用户拍板后再写全文。
  - **拍板后自动沉淀口味**：只要用户的最终决定推翻了 Agent 原先分档（从 🔥 删掉或从 📋 捞回），在动笔写稿前顺手将纠偏案例各追加 1 行到 [taste-examples.md](./references/taste-examples.md)（并在回复中简短提示已记录），让后续分档越来越贴合用户直觉。
  - 若用户明确说“**直接出稿** / **一键生成**”，跳过等待，**仅按 🔥 核心必留直接成稿**（不把 📋 候选池硬塞进正文），并在交付汇报末尾顺带列出略过的 📋 候选条目供按需增补。

### 4. 撰写公众号文章

写稿前读取 [editorial-guide.md](./references/editorial-guide.md) 和 [article-template.md](./references/article-template.md)，将成稿写入 `output/YYYY-MM-DD/article.md`。

核心要求：
- 把 **备选标题（3~5 个）、摘要文案、重点速览备选说明** 放进 `<!-- wechat-meta-start --> ... <!-- wechat-meta-end -->` 区块里（排版脚本会自动隔离，防止误粘进正文；封面图已固定由脚本自动生成，无需重复编写 AI 生图提示词）。
- **同步撰写每日口语版贴图文案（必做）**：紧跟 `wechat-meta` 之后写入 `<!-- wechat-post-start --> ... <!-- wechat-post-end -->` 区块（同样由排版脚本隔离渲染，**不混入正文**）：
  - 挑选当天最有价值、意义较重大的动态（**绝不漏掉头号发布**，兼顾免费/开源福利与国产模型亮点），用**微信原生、朋友聊天般的口语化语气**串成 **5~7 个自然段**。
  - **纯文本直出**：不加 `【】` 分类标题、不加序号、不使用 `**` / `` ` `` / `#` 等 Markdown 符号，段间空一行。
  - **字数硬红线**：含标点、空格与段间空行**严格 ≤ 1,000 字**（建议 **650~900 字**）。
  - 遵循与正文一致的事实准确、精准动词（不写冗余免责语）、北京时间静默换算与无结尾互动 CTA 规范（详见 `editorial-guide.md` 第 8 节）。
- **顶部极简图例栏**：正文开头**不写日期、期数和收录时段**（标题与封面已含日期），仅保留 1 行彩色实心圆点图例（`> 🟢 官方　　🟡 线索　　🟠 传闻　　🟣 社区`）。
- **正文只用实心圆点**：所有 `###` 标题只带对应颜色圆点（`### 🟢 标题` / `### 🟡 标题` / `### 🟠 标题` / `### 🟣 标题`），**不带文字标签**。
- **`## 重点速览`（可选）**：渲染器自动包成红色基调圆角卡片；仅提炼重要模型厂商的重磅消息，**不设固定条数区间**，完全按当天实际含金量判断，**没有够分量消息时直接省略，不要硬凑**。
- **按厂商单开模块 + 标题/正文分行**：**不划分“其他国产/海外模型”**，每个有消息的厂商一律单独开 `##` 模块；`## 其它` 与 `## 社区反馈` 由渲染器自动包成浅灰 / 浅紫灰独立卡片拉开区分度。所有条目统一 `### 圆点 标题` + 换行正文，**绝不把消息直接接在标题后面**。
- **砍掉内部信息、所有社交账号名与独立来源行**：不写原始编号、不写零碎点赞/浏览数、不写单条时分、不写独立 `来源：` 行、**不加文末网址脚注**；**正文中一律不出现任何 `@xxx` 社交平台账号名及“XX 账号”表述**，统一保留 `据爆料`、`据报道`、`据消息`、`有开发者演示`、`有博主分享`、`有学者解读`、`XX 官方` 等自然引导词句（权威媒体名、机构与高管实名照常保留；原始 `@handle` 仅保留在内部 `digest.md` 核查）。
- **每条 `###` 下方附隐形来源锚点注释（强烈推荐）**：紧跟在每条 `###` 标题下一行写入一行单行 HTML 注释，例如 `<!-- src: https://官方原文链接 | tweet: https://x.com/.../status/... -->`（若该条打算纳入高权重配图，可追加 `| media: highlight`）。`render_wechat.py`、`article-numbered.md` 与 `lint_article.py` 会自动剥离所有 HTML 注释，读者端完全不可见，但 `fetch_media.py` 会直接按该链接 100% 精准反查 `raw.json` 配图且不再发生中英模糊匹配失配或串台，同时也方便人工/LLM 核查事实。
- **全部时间统一换算为北京时间**：面向北京时间读者，**正文不保留 `太平洋时间 / PT / ET / UTC / 美西` 等海外时区标签**；海外具体活动钟点与昨日消息中的相对时间词（今天/明天/昨天/后天/上月/明年）一律以**日报发布当天（北京时间 UTC+8）**为基准静默换算（如昨日说“明天”→ 写“今天”；海外昨夜说 `"tomorrow"` → 写“今晚至明日”），详见 `editorial-guide.md` 第 5 节。
- **不写冗余免责套话 & 不写收尾语**：不要补“尚未官宣 / 尚未获官方证实 / 谨慎看待 / 待证实”等语句，直接靠圆点颜色与精准动词表达；**文末不需要任何收尾/互动语句**，最后一条结束即全文结束。

### 5. 自动规范质检 + 事实与语义复查（写完必做，缺一不可）

本步实行 **「脚本硬拦截 + LLM 语义复查」双保险**——脚本确保所有机械红线 100% 零漏网，LLM 聚焦脚本无法替代的事实与语义判断：

1. **先跑确定性规范质检脚本（机械红线 0 ERROR 硬门槛）**：
   ```powershell
   python scripts/lint_article.py output/YYYY-MM-DD/article.md --show-times
   ```
   - 脚本自动逐行检查：`@handle` 及“XX 账号”残留、海外时区标签、禁用夸张词/AI 味连接词/冗余免责语/收尾套话、内部溯源/零碎互动痕迹、顶部日期重复/缺图例、`###` 圆点与文字标签/缺独立正文、独立 `来源：` 行、打包分区标题、裸露 URL，以及贴图文案字数（≤1,000 字）与纯文本纯净度；同时提醒超出微信 64 字上限的备选标题。
   - **只要出现任何 `ERROR`，必须先修改 `output/YYYY-MM-DD/article.md` 并重跑直到 `0 ERROR`**，再进入下一步。
2. **再由 LLM 做语义与事实复查（脚本无法替代的 3 项）**：
   - **内部事实与定性对齐**：对照 `digest.md` / `inbox` 核查每条关键事实、数字、价格与发布状态；**严禁脑补未出现的数字或结论**，绝不把 `🟡` / `🟠` 写成确定官宣；确认隐形注释里的 `src` / `tweet` 链接未串台。
   - **相对时间北京时间换算核验**：逐条对照上一步 `--show-times` 输出的相对时间词清单（今天/昨日/今明两天/即日起等），结合原帖精确时间戳与冬/夏令时差，确认已全部准确静默换算为以**日报发布日（北京时间 UTC+8）**为基准的表述，且未把上周/上月旧闻写成“刚刚发布”。
   - **贴图文案与人话质量**：确认贴图文案未漏掉当天头号重磅、事实与正文完全一致、过渡口语自然不生硬。

### 6. 按权重落盘重要消息的配图与截图（混合模式 · 按最终成稿顺序编号）

成稿 `output/YYYY-MM-DD/article.md` 定稿后执行（**不需要每条消息都配图，也不要在原始全量抓取阶段逐条截图**）：

- **权重筛选原则（由 Agent 自主判断，每天一般精选 4~8 条）**：
  - **必抓**：`## 重点速览` 入选的全部重磅条目（头号模型发布、重大安全政策/漏洞、高关注科研突破等）。
  - **优先补抓（看视觉信息量）**：有官方样张、对比评测柱状图、Arena/榜单截图、开源下载破纪录图、限免海报的高价值动态。
  - **直接略过**：纯文字表态、常规融资数字、小幅功能微调、次要行业延伸与无图快讯（保持 `highlight: false` 即可）。
- **图片来源优先级（拒绝把媒体自绘插画冒充官方图，`INDEX.md` 与预览卡片会自动标注来源域名）**：
  1. **官方/一手推文附图原图**（`pbs.twimg.com/media/...`）
  2. **官方博客一手配图**（如 `blog.google`、`openai.com`、`anthropic.com`、`huggingface.co`）
  3. **真实推文卡片 / 动态榜单截图**（内置浏览器截 `NN-tweet.png` / `NN-arena.png`）
  4. **第三方垂直媒体 `og:image`**（仅作兜底参考，须明示来源域名）

执行步骤：
1. **生成清单并人工/Agent 勾选权重**：
   ```powershell
   python scripts/fetch_media.py output/YYYY-MM-DD/article.md --init
   ```
   脚本按 `article.md` 中所有 `###` 条目的最终出现顺序编号（`01`、`02`……），优先读取每条下方的隐形 HTML 来源注释（无注释时自动以中英双语增强匹配 `raw.json`），默认将 `## 重点速览` 对应条目及注有 `media: highlight` 的条目自动标为 `highlight: true`，并按「官方/一手推文图 > 追踪源 > 第三方媒体」优先级排序写入 `output/YYYY-MM-DD/media_manifest.json`；若后续对成稿做了增删改序，重跑 `--init` 会自动对已有 `images/` 文件执行两阶段安全重编号防止图文错位。
2. **并发下载高权重条目原图**（**脚本默认只抓 `highlight: true` 的条目**，其余自动标为 `⚪ 非重点略过`；已成功拿到官方/一手图时不再混入第三方媒体插画，原图全部失败时自动回退公开页面 `og:image`，遇到付费墙或 HTTP 401/403/429/验证码页自动跳过，绝不绕过）：
   ```powershell
   python scripts/fetch_media.py output/YYYY-MM-DD/article.md --download
   ```
   *(如需临时补抓特定编号传 `--items 16,18`；仅在明确要求全量抓取时才加 `--all`；若只想抓推文附图/RSS 原图而跳过媒体 `og:image`，加 `--no-og`。)*
3. **重点条目必补真实推文/榜单网页截图（不要只下推文附图原图而漏截推文卡片本身！）**：
   - **高清晰度视口规则（防缩放发糊）**：复用已登录 X 的内置 `browser` subagent，截图前将视口临时设为 **`700×1024`**（宽高均 `≤ 1024`，避免 `1280×800` 被系统压成 `1024×640` 导致 `0.8×` 模糊，同时单屏完整容纳长推文；全部截完后恢复 `1280×800`）。
   - **逐条采样与精确裁切规则（只截到日期行，下方全部裁掉）**：对每日高权重条目（**所有入选 `## 重点速览` 的 X 动态 + 1~3 条高互动官方原帖**，通常 5~8 条），**每条推文单独一步**打开其 `/status/<id>` 链接，定位焦点的 `article[data-testid="tweet"]` 并滚动至 X 顶栏下方对齐，同时测量 `artBox` 与日期行 `timeBox = focal.locator('a:has(time)').first().boundingBox()`（遇登录/CAPTCHA 暂停，绝不绕过）。
   - **严格底边裁切**：保留「作者信息 + 推文正文 + 内嵌图/卡片 + 日期/浏览量行」，**底边止于日期/浏览量行下方留白处（横分隔线之上）**，**坚决不截出下方的回复/转发/点赞/收藏互动栏及 `Relevant / View quotes` 区域**；长图文（如 Daily AI Brief）仅截取相关核心段落并在段间留白处收口。用 `--import-shot` 归档为 `NN-tweet.png`（榜单用 `--tag arena`）：
     ```powershell
     python scripts/fetch_media.py output/YYYY-MM-DD/article.md --import-shot 01 <截图路径.png> --tag tweet --crop x1,y1,x2,y2
     ```
   - 命名规范：**原图 `NN-1.jpg` / `NN-2.png`，真实推文/榜单网页截图 `NN-tweet.png` / `NN-arena.png`**；同一条新闻同时存在原图与推文截图时会在 `article.html` 该新闻正文下方并排展示，由用户最终挑选插入；含**图片来源域名**的完整映射表自动写入 `output/YYYY-MM-DD/images/INDEX.md`。

### 7. 渲染公众号排版 HTML、自动生成封面并交付

执行排版脚本（渲染前自动复跑 `lint_article.py` 规范质检；默认关闭文末网址脚注；**先联动 `scripts/generate_cover.py` 生成当日两张封面** `cover.png` + `cover-1x1.png` 并内嵌到顶部折叠封面预览卡；顶部辅助区支持**备选标题与公众号摘要逐条一键复制**；若存在 `images/` 会将配图直接内联展示在对应新闻正文下方，**一键复制及手动 `Ctrl+C` 复制正文时均自动跳过所有非正文区域与预览图片**；同时自动生成剔除隐形注释的带编号终稿 `article-numbered.md`）：

```powershell
python scripts/render_wechat.py output/<edition_id>/article.md --strict-lint
```

*(渲染 `output/<edition_id>/article.html` 成功后会自动将本期标记为 `committed`，推进下一期的去重基准线与各 X List 水位；若只是演习/历史回放可加 `--no-commit`；若渲染完又临时决定不发布，可执行 `python scripts/fetch.py --uncommit --edition <edition_id>` 一键撤回。如仅需重排 HTML 可加 `--no-cover`；如仅跳过 `1:1` 小图可加 `--no-cover-square`。)*

确认生成 `output/YYYY-MM-DD/article.html`、`output/YYYY-MM-DD/article-numbered.md`、`output/YYYY-MM-DD/cover.png` 与 `output/YYYY-MM-DD/cover-1x1.png` 后，向用户汇报：
- 给出 `article.md`、`article-numbered.md`（带 `[01]`..`[NN]` 编号，方便与 `images/NN-*` 关联）、`article.html`、`cover.png`（`2.35:1` 头图）、`cover-1x1.png`（`1:1` 分享小图）与 `images/INDEX.md`（若已落盘配图/截图）的可点击链接。
- 列出 **3~5 个备选标题**、**重点速览入选/备选说明**、**质检结果与贴图文案字数（X / 1000 字）**、**配图/截图统计（原图 X 张 + 截图 Y 张，标出跳过项）** 供拍板。
- 提醒用户用 Chrome / Edge 打开 `article.html`：可在顶部直接点按钮**一键复制备选标题与摘要**、展开核对**当日封面预览**，点顶部绿色 **「一键复制正文到公众号」** 粘贴到公众号后台「**写新文章**」（非图片/小绿书）；如需发微信**贴图**，点上方蓝色卡片的 **「一键复制贴图文案」**（若贴图框空行翻倍或丢失，改点 **「复制纯文本」**）；正文插图或贴图配图直接从 `images/` 文件夹按最终成稿编号拖入上传；首条大图用 `cover.png`，分享小图/次条可直接用 `cover-1x1.png`（或在 `cover.png` 裁切框里将 `1:1` 左移居中）。
- 若 `config/x_watchlist.json` 仍有未处理的 `optimization_log` 条目（且本轮未提醒过），附一句简短提醒。
