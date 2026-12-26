# AI Daily — 极简 AI 垂直信息流

设计文档与参考图保存在本地 `docs/` 目录（已加入 `.gitignore`，不随仓库分发）。

当前阶段：**M2 + M3 已实现并上线**
- 线上前端（Cloudflare Pages）：https://ai-daily-c65.pages.dev
- 线上 API（Cloudflare Worker）：https://ai-daily-api.ai-daily-you170917.workers.dev （前端通过 Pages Function 同源代理 `/api/*`）
- 仓库：https://github.com/you170917/AIInfo （公开）
- **M2**：Cloudflare Worker + D1（`workers/`）+ GitHub Actions 每 10 分钟触发（网站源 10 分钟增量、X 源 60 分钟增量）+ XFeedAPI X 数据源；
- **M3**：`/api/news`、`/api/news/:id`、`/api/tags` + Web/H5 前端（`web/`，悬浮卡片流 + 话题详情页，不展示标签与话题追踪），部署到 Cloudflare Pages；
- **内容**：卡片摘要 `summary_zh`（2-3 句 70-100 字，最多 110 字，信息流卡片最多约 6 行）+ 话题正文 `detail_zh`（2-4 句 160-220 字，硬上限 240 字；素材较长时由 AI 压缩提炼，超长自动打回重写）+ 高亮词 `highlights` + 详情页配图 `images`（优先保留大模型能力评测、评分对比、榜单排名、性能/成本对比与模型发布评分图，以及 AI 架构/流程图；最多 8 张，点击查看大图）；S2.5 正文补全（原文 / GitHub README / HF 模型卡）；DeepSeek 推理模式已关闭（`thinking: {type: disabled}`）。

## 管线运行模式

| 条件 | 行为 |
|---|---|
| 未配置 `WORKER_BASE_URL` / `INTERNAL_TOKEN`，或加 `--dry-run` | 本地 dry-run：只采集、摘要并在终端打印，不写数据库 |
| 配置了上述两个环境变量（GitHub Actions 中通过 Secrets 注入） | 同步信源 → 抓取 → 摘要 → 写入 Worker/D1 → 更新信源健康与运行记录 |

```bash
pip install -r requirements.txt          # Python 3.12+
python -m pipeline sources validate      # 校验 sources/tags/pipeline 配置
python -m pipeline run                   # 本地无 Worker 配置时自动 dry-run
python -m pipeline run --only hf_papers --dry-run --limit 5
python -m pipeline run --ignore-interval # 忽略 fetch_interval_min 强制抓所有启用源
python -m pytest -q                      # 119 个离线单测
```

`.env` 常用变量（参考 `.env.example`）：`DEEPSEEK_API_KEY`、`BASE_URL_OPENAI`、`MODEL`、`SOCIALDATA_API_KEY`、`WORKER_BASE_URL`、`INTERNAL_TOKEN`。本地访问 HuggingFace 慢时可设 `HF_ENDPOINT=https://hf-mirror.com`。

## Cloudflare Worker API（`workers/`）

| 路径 | 鉴权 | 说明 |
|---|---|---|
| `GET /api/news?limit=20&cursor=&tag=&vendor=&since=` | 无 | 卡片流分页（含 `summary`、`related_count`、`is_ad`） |
| `GET /api/news/:id` | 无 | 话题详情（`detail`、`highlights`、`images` 配图、`source` 链接卡片、`timeline` 话题追踪） |
| `GET /api/tags` | 无 | 标签与条目计数 |
| `POST /api/internal/sources/sync` | `INTERNAL_TOKEN` | 同步 YAML 信源并返回运行态信源 + 增量状态 |
| `POST /api/internal/items/batch` | `INTERNAL_TOKEN` | 批量 upsert items + item_links |
| `GET /api/internal/items/recent?hours=72&limit=600` | `INTERNAL_TOKEN` | 最近已入库条目 + 链接（供管线跨轮去重） |
| `POST /api/internal/source-health`、`/api/internal/runs` | `INTERNAL_TOKEN` | 更新信源健康 / source_state / 运行记录 |
| `GET/POST/PATCH/DELETE /api/admin/sources[/:id]` | `ADMIN_TOKEN` | 远程增删改信源（软删/`?hard=1` 硬删 admin 源）+ 审计 |

**本地开发 Worker**：

```bash
cd workers
npm install
npx wrangler d1 execute ai-daily --local --file=./schema.sql
# .dev.vars 放 INTERNAL_TOKEN / ADMIN_TOKEN（已 gitignore）
npx wrangler dev --local --port 8787
```

**部署（需 `wrangler login` 或 `CLOUDFLARE_API_TOKEN`）**：

```bash
cd workers
npx wrangler d1 create ai-daily                      # 把 database_id 填入 wrangler.toml
npx wrangler d1 execute ai-daily --remote --file=./schema.sql
npx wrangler secret put INTERNAL_TOKEN               # 与 GitHub Secret 保持一致
npx wrangler secret put ADMIN_TOKEN
npx wrangler deploy                                  # 得到 https://ai-daily-api.<subdomain>.workers.dev

cd ../web
# 把 Worker 地址写入 web/config.js 的 window.AI_DAILY_API_BASE
npx wrangler pages project create ai-daily --production-branch main
npx wrangler pages deploy . --project-name ai-daily --branch main   # 得到 https://ai-daily.pages.dev
```

## Web/H5 前端（`web/`）

无构建依赖的静态 SPA（原生 ES2020 + CSS），可直接由 Cloudflare Pages 托管：
- `/`：悬浮卡片信息流（标题、卡片摘要约 100 字/最多 6 行截断、相对时间、`N 家媒体报道`、分享、骨架屏、无限滚动；不展示标签）
- `/topic/:id`：话题详情页（返回、长标题、约 200 字正文、配图画廊与大图查看、收藏/分享、来源链接卡片；不展示话题追踪）
- 本地预览：`python -m http.server 8788`（`web/` 目录），打开 `http://127.0.0.1:8788/?api=http://127.0.0.1:8787`（把 `api` 参数指向本地 Worker）。

## 信源管理（增删入口）

```bash
python -m pipeline sources list
python -m pipeline sources validate
python -m pipeline sources test deepseek_news
python -m pipeline sources add --id x_karpathy --name "Andrej Karpathy" \
    --type x_account --handle karpathy --vendor Independent --tier 1 --disabled
python -m pipeline sources disable x_elonmusk
python -m pipeline sources enable  x_zai
python -m pipeline sources remove  x_karpathy
```

配置文件 `config/sources.yaml`（推荐，带注释与 review）。YAML 是声明基线；线上可通过管理 API 临时增删/停用（写入 D1 `override_status`，YAML 同步不会覆盖）。

### X（Twitter）数据源：XFeedAPI

`config/sources.yaml` 中 `x_provider.type: xfeedapi`，密钥来自 `XFEEDAPI_API_KEY`（https://xfeedapi.com ，支持支付宝充值，$1 = 100,000 credits，永不过期；Starter $10 起）。
- 使用用户时间线接口 `GET /twitter/user/tweets?userId=...&includeReplies=false&sinceTime=...`：按返回推文计费（12 credits/条，非空请求最低 30 credits；4xx/5xx 与空结果不扣费，付费档每个自然日非搜索空结果前 30 次免费、之后 25 credits/次；缓存命中半价）；服务端按 `sinceTime` 增量，每个账号 1 次请求。
- 每个启用账号的 `sinceTime` 取各自 `last_published_at`（-5 分钟重叠，最多回溯 7 天；首次回溯 24 小时）；返回后再按各源 `seen_ids` 去重并排除回复/转推；推文 `media` 中的照片/视频封面、引用推文配图会写入 `images`。
- 各账号的数字 `user_id` 预先写在 `config/sources.yaml` 的 `options.user_id`（缺失时退回 handle）。27 个启用账号 = 11 个官方/负责人 + 5 个 AI 工具（Perplexity/Kimi/ElevenLabs/Runway/Suno）+ 3 个视觉/小模型账号（Ultralytics/Roboflow/Ai2）+ 8 个高频研究/工程账号（ArtificialAnlys/swyx/minchoi/simonw/_akhaliq/huggingface/arankomatsuzaki/_jasonwei）；[@elonmusk](https://x.com/elonmusk)、[@xai](https://x.ai)（已变为 protected 空账号）停用。每小时 27 次单账号请求，按 0.3s 间隔串行（Starter 4 QPS/6 并发，单轮上限 32 请求、200 条推文），实测估算约 $4–6/月，在 $10 月预算内。
- 旧 TwittrAPI provider（`pipeline/x_providers/twittrapi.py`，不支持支付宝充值）与 SocialData provider 保留在仓库但不再启用。

### 新增信源（2026-12-22 / 12-23 / 12-24 / 12-25）

共 130 个信源（启用 127）：非 X 网站/API 源 101 个（含 1 个停用 `import_ai`）+ X 源 29 个（27 启用，`@elonmusk`、`@xai` 停用）。除原有厂商官方博客与 X 外，新增：
- **AI 工具/产品更新**：Cursor Changelog、Ollama Blog、GitHub Copilot Changelog、GitHub Blog AI & ML、Hugging Face Blog、Product Hunt · AI、Claude Code Releases（过滤纯 bugfix 版本）、Vercel Changelog、Codex Changelog & Releases、OpenCode Changelog、Pi Coding Agent Changelog；
- **厂商官方**：Meta AI Blog（HTML，官方 RSS 非良构）、Mistral AI News（HTML）、Kimi Research Blog（`www.kimi.com/blog/`）、Kimi 资讯（`www.kimi.com/news/`）、Z.ai Release Notes（HTML 单页多条目解析）、Cohere Blog、ByteDance Seed Blog（JSON API）、Black Forest Labs Blog、Sakana AI Blog、阶跃星辰 StepFun News（SPA bundle 解析）、AI21 Labs Blog、LG AI Research Blog（JSON API）、Thinking Machines Lab（Connectionism 博客 + News）、Cognition Blog、Kyutai Blog、腾讯混元（JSON API）、TypeSafe AI Blog (JEV)、小米 MiMo 模型更新；
- **高质量 AI 媒体/独立博客**：Simon Willison、Latent Space、One Useful Thing、Interconnects、Ahead of AI（Sebastian Raschka）、TechCrunch AI、The Verge AI、MIT Technology Review AI、Import AI（Substack 对 Actions IP 返回 Cloudflare 403，暂 `enabled: false`）；
- **热门 AI 工具 X 账号**：Perplexity、Kimi、ElevenLabs、Runway、Suno；
- **视觉 / 语音 / 小模型 / 行业应用**：Ultralytics Blog、Roboflow Blog、PaddleOCR Releases、MediaPipe Releases、Anomalib Releases、Docling Releases、MinerU Releases、MONAI Releases、FunASR Releases、whisper.cpp Releases、Ai2 Blog（Molmo/OLMo）、Liquid AI Blog（LFM）、Microsoft Research Blog、Apple ML Research、NVIDIA Technical Blog、OpenBMB News（MiniCPM）、LeRobot Releases、Nixtla Blog、TabPFN Releases；均配置标题/正文过滤以控制版本补丁与研究博客噪音；
- **视觉 / 小模型 X 账号**：Ultralytics、Roboflow、Ai2（`@allen_ai`）；
- **机器学习 / 深度学习框架与工具**（2026-12-24）：Ollama Releases、llama.cpp Releases（`github_releases` latest 接口，跳过 b#### prerelease 每日构建）、TensorFlow Blog & Releases、PyTorch Blog & Releases（latest 接口避开 trunk 构建）、OpenCV Blog（curl_cffi 回退）& Releases、LangChain Blog & Releases、LangGraph Releases、vLLM Releases、Transformers Releases、Anthropic Skills（GitHub commits，过滤非 skill 变更）；
- **机器学习 / 深度学习研究与行业媒体**（2026-12-24）：BAIR Blog、MIT News AI、Google Research Blog、The Decoder、Ars Technica AI、MarkTechPost、KDnuggets、MachineLearningMastery；研究/媒体源均配置标题关键词白名单或排除列表降噪；
- **高频 AI 媒体 / 官方工程博客**（2026-12-25）：SiliconANGLE AI、AWS Machine Learning Blog、InfoQ AI/ML、Databricks Blog、TLDR AI、Cloudflare AI Blog、Amazon Science；AWS/Databricks/Amazon Science 用标题白名单保留模型、Agent、Bedrock 等技术内容；
- **高频 AI 研究 / 工程 / 工具 X 账号**（2026-12-25）：ArtificialAnlys、swyx、minchoi、simonw、_akhaliq、huggingface、arankomatsuzaki、_jasonwei（24h 实测发帖量 3-12 条）；HF Daily Papers 单日抓取上限 20→30；修复 `json_api` 适配器按 `seen_ids` 去重，避免每轮重复返回旧内容；
- **详情页配图**（2026-12-25）：新增 `pipeline/images.py`，从 RSS/HTML/JSON API/X/正文补全抽取并清洗图片（过滤头像/logo/badge/SVG/统计像素/广告横幅/相关推荐图），再按局部上下文（alt/figcaption/相邻文字/文件名/推文正文）做相关性筛选：优先保留评测、评分对比、榜单排名、性能指标、新模型发布评分图与 AI 架构/流程图；`x_artificial_anlys` 作为纯评测账号使用 `image_policy: always`；写入 D1 `items.images_json`，`/api/news/:id` 返回 `images`，Web 详情页支持配图画廊与大图查看；线上需执行 `workers/migrations/20261225_add_item_images.sql`。

抓取频率：`defaults.fetch_interval_min: 10`（所有网站/API 源 10 分钟增量），每个 X 源显式 `fetch_interval_min: 60`（每小时一次；27 个启用账号各 1 次请求，XFeedAPI 按 0.3s 间隔串行）；全部网站/API 源统一 10 分钟增量。
定时任务：GitHub Actions `cron: "*/10 * * * *"`；Worker Cron `"5-59/10 * * * *"` 错峰兜底（每 10 分钟检查，9 分钟内无运行则由 `GITHUB_DISPATCH_TOKEN` 触发 `workflow_dispatch`）。

### 反爬抓取策略（`pipeline/fetcher.py`）

- **随机浏览器请求头**：Chrome/Edge/Firefox/Safari 桌面画像随机轮换（UA、`sec-ch-ua`、`Sec-Fetch-*`、`Accept-Language` 等）；调用方可覆盖条件请求/Authorization 等头；HTML 详情页带 `Referer`。
- **curl_cffi TLS 指纹回退**：遇 403/429/503/Cloudflare 验证页先用 `curl_cffi`（`impersonate=chrome`，UA 与 TLS 指纹一致的多画像重试）重试；RSS 源也受益。
- **Playwright 无头浏览器回退**：HTML 列表/详情页、GitHub Trending 页面、正文补全遇反爬时启动无头 Chromium（独立子进程，隐藏 `webdriver`、拦截图片/字体/媒体、等待 JS 渲染与验证页，最长 ~8s）；可用 `http.browser_fallback` 关闭。
- **重试策略**：429/5xx/被拦截时指数退避 + 随机抖动，换画像重试；尊重 `Retry-After`；带鉴权的 API 请求不触发 curl/浏览器回退。
- **Actions 环境**：`requirements.txt` 增加 `curl_cffi`、`playwright`；无头浏览器优先使用 Actions Ubuntu runner 自带的系统 Chrome/Chromium（无需下载浏览器与安装系统依赖，显著缩短每轮耗时），缺失时回退到 Playwright 自带 Chromium；`.github/workflows/browser-smoke.yml` 可手动触发验证无头浏览器。
- **局限**：Cloudflare Turnstile / 针对数据中心 IP 的强拦截（如 Substack）仍可能 403，需要住宅代理或第三方抓取服务；目前未引入代理池。
- 旧方案 SocialData provider（`socialdata.py`）保留备用，当前配置不再使用。

## 目录

```
config/            sources.yaml（信源） tags.yaml（标签） pipeline.yaml（阈值/权重/正文补全）
pipeline/
  adapters/        rss / html / json_api / stepfun / github_releases / github_trending / hn / huggingface / x_account
  x_providers/     xfeedapi（当前）/ twittrapi（旧）/ socialdata（备用）/ third_party / rsshub
  dedup/           simhash、本地聚类、跨轮去重（crossrun）、LLM 跨语言同事件判定
  prompts/         摘要 Prompt v3（卡片摘要 + 话题正文）、去重 Prompt
  clean.py images.py enrich.py score.py summarize.py llm_client.py run.py cli.py
  d1_client.py     Worker 内部 API 客户端（M2）
  sources_tool.py  YAML 文本级增删改（保留注释）
  tags.py          标签枚举管理
workers/           Cloudflare Worker（src/index.js）+ D1 schema + wrangler.toml
web/               Cloudflare Pages 前端（index.html / styles.css / app.js / config.js / _redirects）
.github/workflows/ pipeline.yml（每小时管线）+ ci.yml（测试）
tests/             119 个离线单测
output/            本地产物（已忽略）
```

## 信源/标签管理补充

```bash
python -m pipeline.tags list
python -m pipeline.tags add "行业人事" --desc "招聘与团队动态"
python -m pipeline.tags disable "其他"   # 注意：必须恰好保留一个 fallback 标签
```

## 后续（M4）

- 管理 API 已具备（`/api/admin/sources`），可补一个简易管理页或脚本入口
- TG / Newsletter / 小红书日报图分发
- 广告卡片运营位（`items.is_ad=1` / `ad_payload_json`）
- 汇率/费用记账、`llm_cache` 接入、D1 90 天清理任务
