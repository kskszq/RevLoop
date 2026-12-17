# RevLoop

RevLoop（Review + Evolution Loop）是一个 GitHub PR 代码审查 Agent。

## 界面预览

<p align="center">
  <img src="./docs/screenshots/overview.png" alt="RevLoop 运行总览" width="900">
</p>

> 更多完整端到端运行效果（PR 提交、多 Agent 协同审查与运行时间线、证据溯源与采纳、漏报反馈回流、演进实验室双集回放门禁与激活上线、新 PR 精准拦截同类缺陷），请查看完整图文说明：**[功能效果与闭环演示（docs/showcase.md）](./docs/showcase.md)**。

## 架构

![RevLoop 系统架构图](./docs/evoagent-architecture.svg)

### 审查任务流程

<a href="./docs/evoagent-workflow.png"><img src="./docs/evoagent-workflow.png" alt="RevLoop 审查任务流程图" width="100%"></a>

## 功能概览

- 审查统一 diff，输出结构化问题、修复建议和测试建议
- 粘贴 GitHub PR 链接导入，或通过 `pull_request` Webhook（`opened`、`reopened`、`synchronize`）触发审查
- `agentic` 运行模式：Lead、Security、Correctness/Reliability、Critic 多 Agent 协作
- SQLite 保存任务状态、执行轨迹和最终报告
- JSON API 与 Markdown 报告
- webhook HMAC-SHA256 签名校验，以及可选的 GitHub PR 评论回写
- Web 管理台、任务 Dashboard 与 Prometheus 指标
- 每批由 Lead、两类 Worker 和 Critic 协作审查，高风险批次最多允许一轮 Worker 返工
- LLM unified patch、AST/CST、沙箱前后测试对比与仅 Draft PR 的修复闭环
- PostgreSQL、Redis 生产模式
- 失败案例回流、提示词评测、版本激活与回滚
- 自研 Agent Runtime、持久化 checkpoint、执行预算与任务断点续跑
- 带 Tool Registry、参数 Schema 校验和结构化 Observation 的 Agent Loop
- 确认反馈的租户/仓库隔离记忆、检索与过期清理
- Redis Streams ACK、Worker 租约、指数退避重试和死信队列
- Webhook delivery 幂等、重放时间窗与评论 upsert
- 用户登录、RBAC、租户/仓库隔离和不可变管理审计
- 动态 Skill manifest 校验、签名校验和隔离进程沙箱
- 自动修复后的编译/测试门禁、灰度发布与影子流量
- OpenTelemetry Trace、Prometheus 指标和持久化告警

## 更新记录

### 2026-12-17

- 支持粘贴 GitHub PR 链接发起审查。链接导入和 Webhook 共用去重逻辑，同一 PR 的 base 和 head 提交都相同时复用已有任务。
- 任务详情可跳转到 GitHub PR、查看历史报告并识别旧提交。管理员可按仓库选择关闭回写、仅回写摘要或同时发布行级评论。[ebbf3c1](https://github.com/kskszq/RevLoop/commit/ebbf3c1d0f0467e0c3223f4b5ef0d4b535598121)

### 2026-12-15

- 新增站内「接受审查」，记录确认人、确认时间和报告版本。每条发现可单独标记为待处理、已采纳、误报或已修复，并填写备注。
- 同一 PR 跨提交时，仅在证据行能唯一匹配时沿用处理状态。部分审查未再次发现某个问题时，保留其原有状态。[1fccb5b](https://github.com/kskszq/RevLoop/commit/1fccb5b6d767d7aabb9d00e3add487de366c6dfd)

### 2026-12-09

- 升级任务中心与 Diff 工作台，支持按仓库、PR 编号和状态筛选，每页显示 20 条任务。
- 支持复制任务与发现链接。点击发现可打开对应文件并高亮证据行。进度使用独立接口，Diff 按文件分段加载，修复结果单独展示。[cc20950](https://github.com/kskszq/RevLoop/commit/cc2095001ed1c1a12aa5b7bbd15d079188918030)

### 2026-12-08

- 新增审查任务 Token 预算。模型调用前检查上下文窗口、角色额度和任务剩余额度。任务额度不足时进入 `PAUSED_BUDGET`，追加 Token 后复用已完成批次和检查点。
- 审查任务详情区分空响应、无效 JSON、无效 action 和输出截断等错误。[44e48fd](https://github.com/kskszq/RevLoop/commit/44e48fd7ad64aafc911af14d6297fa8d9b696267)

### 2026-12-07

- 新增基于仓库上下文的 Diff 批次排序。有可用的本地检出时，使用 Python AST 与可识别的导入关系决定哪些批次优先审查。缺少结构证据时按原始批次顺序处理，所有可审查文本批次均保留。[d4a4b5a](https://github.com/kskszq/RevLoop/commit/d4a4b5a2816e4f62207cb45bd52880a4d0118715)

### 2026-12-06

- 新增大 Diff 分批审查。按文件、hunk 和变更行拆分，保留增删原文与新旧行号。模型输入超出限制时会进一步拆分，任务详情和 Markdown 报告会列出已审和未审的范围。[846667d](https://github.com/kskszq/RevLoop/commit/846667d5d784ea1d0bd34e03cdf4238a30ea6743)
- 新增两套离线评测数据。PR Diff 审查集包含 100 条样本（40 条带问题标注、60 条无问题样本）。Prompt 演进回放集包含 130 条样本（104 条验证样本、26 条留出样本）。[846667d](https://github.com/kskszq/RevLoop/commit/846667d5d784ea1d0bd34e03cdf4238a30ea6743)

[查看完整提交历史](https://github.com/kskszq/RevLoop/commits/main/)

## 大 Diff 分批审查

新任务默认按文件、hunk 和变更行拆分统一 Diff。批次中保留增删原文与旧、新行号。单行超过批次大小时按字符切分，记录片段在原行中的偏移。模型请求超出可用输入空间时，运行时进一步拆分该批次。

分批引擎保留所有可审查文本批次。提供本地 `repository_root` 时，系统根据变更行中的 Python 导入、函数和类定义，以及仓库内可识别的导入方调整批次优先级。同分批次按原始顺序处理。缺少本地仓库或可用结构证据时，沿用原始顺序。

任务详情和 Markdown 报告列出已审、未审的变更范围，以及二进制文件和文件元信息。可用 `EVOAGENT_REVIEW_BATCHING_ENABLED=false` 为新任务切回旧审查路径。

### Token 预算与断点续跑

分批审查的初始任务额度默认是 64,000 Token，可通过 `EVOAGENT_REVIEW_TASK_TOKEN_BUDGET` 调整。每次调用前预留输入与输出额度，有供应商用量时按实际用量结算。

任务进入 `PAUSED_BUDGET` 后，可在 Web 任务详情追加额度，也可调用 `POST /v1/tasks/{id}/resume`，提交 `{"additional_tokens": 20000}`。续跑复用已完成批次和已保存的审查检查点，任务详情和部分报告仍可查看覆盖进度。

## 任务中心与 Diff 工作台

在 Web 管理台打开「任务中心」，按仓库、PR 编号或状态筛选，再选择任务。点击发现可在 Diff 面板定位证据行，并查看新旧行号。任务和发现均提供可复制的站内链接，接收者仍需具备对应任务的访问权限。

工作台通过独立接口轮询状态、分批进度和 Token 用量，选中文件或发现后才读取该段 Diff。修复分支与验证结果显示在独立区域，审查报告仍可导出为 Markdown。

### 报告确认与逐条处理

审查成功且所有文本批次都已完成后，有审查权限的用户可以点击「接受审查」。重复确认同一版本会保留首次确认记录。该操作只在站内生效，不会批准 GitHub PR，也不会批量采纳发现。

点击一条发现，选择处理状态，填写可选备注后点击「保存状态」。工作台会显示处理人和时间。将状态改为「误报」时，系统会把这条发现加入反馈历史。

对于已核对提交版本的 GitHub PR，系统按租户、仓库和 PR 隔离处理记录。文件路径、Diff 新旧侧、规则和证据行内容一致且匹配唯一时，即使行号变化也会沿用状态。手动提交的 Diff、证据不足或重复的代码行只保留当前任务内的处理记录。

## 评测数据

| 数据文件 | 样本数 | 用途 |
| --- | ---: | --- |
| [pr_diff_100.jsonl](evaluation_data/pr_diff_100.jsonl) | 100 | PR Diff 审查评测，包含 40 条带问题标注和 60 条无问题样本。 |
| [prompt_evolution_130.jsonl](evaluation_data/prompt_evolution_130.jsonl) | 130 | Prompt 演进回放，包含 104 条验证集和 26 条留出集样本。 |

两个数据集均为受控离线样本，带有预期问题标注，用于可复现评测。

## 快速开始

项目使用 Python 3.11。先安装锁定范围内的运行依赖，并在同一个 PowerShell 窗口中配置本地管理员：

```powershell
python -m pip install -r requirements.txt

$bytes = New-Object byte[] 32
[Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
$env:EVOAGENT_AUTH_REQUIRED = 'true'
$env:EVOAGENT_AUTH_SECRET = [Convert]::ToBase64String($bytes)
$env:EVOAGENT_BOOTSTRAP_ADMIN_USERNAME = 'admin'
$env:EVOAGENT_BOOTSTRAP_ADMIN_PASSWORD = '<替换为至少 10 个字符的密码>'

python -m evoagent
```

不要直接使用示例占位符作为密码或密钥。环境变量只对当前 PowerShell 及其子进程生效；修改配置后需要停止并重新启动 EvoAgent。服务可以在未配置模型时启动并提供健康检查，但提交审查前必须按下方“模型配置”章节配置模型。

Bootstrap 管理员只在用户名尚不存在时创建；已有同名用户的密码不会在重启时被覆盖。

服务默认监听 `127.0.0.1:8080`。启动后打开 `http://127.0.0.1:8080/`，前端会在业务 API 返回未授权状态后显示登录层。登录状态保存在当前浏览器的 `localStorage` 中；需要重新登录时可以点击退出，或清除站点数据。

API 调用需要先登录并携带 Bearer Token：

```powershell
$session = Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8080/v1/auth/login `
  -ContentType 'application/json' `
  -Body (@{username='admin'; password='<你的密码>'} | ConvertTo-Json)
$headers = @{Authorization="Bearer $($session.access_token)"}
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8080/v1/reviews `
  -Headers $headers `
  -ContentType 'application/json' `
  -Body (@{
    repository = 'demo/api'
    pull_request = 12
    mode = 'agentic'
    diff = "diff --git a/app.py b/app.py`n--- a/app.py`n+++ b/app.py`n@@ -1 +1,2 @@`n+password = 'secret'`n+eval(user_input)"
  } | ConvertTo-Json)
```

查询任务：

```powershell
Invoke-RestMethod -Headers $headers http://127.0.0.1:8080/v1/tasks/<task-id>
Invoke-WebRequest -Headers $headers http://127.0.0.1:8080/v1/tasks/<task-id>/report
```

运行测试：

```powershell
python -m unittest discover -s tests -v
```

## 模型配置

DeepSeek 官方 API（按 Token 计费）：

```powershell
$env:EVOAGENT_LLM_PROVIDER = 'deepseek'
$env:EVOAGENT_DEEPSEEK_API_KEY = '<deepseek-api-key>'
python -m evoagent
```

通过 OpenRouter 使用有速率限制、可用性可能变化的 DeepSeek 免费模型：

```powershell
$env:EVOAGENT_LLM_PROVIDER = 'openrouter-deepseek-free'
$env:EVOAGENT_OPENROUTER_API_KEY = '<openrouter-api-key>'
python -m evoagent
```

如果指定的免费 DeepSeek 版本下线，可将 `EVOAGENT_LLM_MODEL` 改为 OpenRouter 当前提供的其他 `:free` 模型，或把 Provider 改为 `openrouter-free` 让免费路由自动选择可用模型。

任意其他 OpenAI Chat Completions 兼容端点使用 `custom`：

```powershell
$env:EVOAGENT_LLM_PROVIDER = 'custom'
$env:EVOAGENT_LLM_BASE_URL = 'https://example.com/v1'
$env:EVOAGENT_LLM_API_KEY = '<token>'
$env:EVOAGENT_LLM_MODEL = '<model-name>'
```

密钥只通过环境变量读取，不要提交到仓库。

项目启动时会自动读取项目根目录的 `.env`，也兼容 `evoagent/.env`；系统环境变量优先于 `.env` 文件。推荐将以下内容写入根目录 `.env`（该文件已被 `.gitignore` 忽略）：

```env
EVOAGENT_LLM_PROVIDER=deepseek
EVOAGENT_DEEPSEEK_API_KEY=你的真实APIKey
```

## GitHub PR 协作

在「发起审查」中选择「GitHub PR」，粘贴 `https://github.com/owner/repo/pull/42`，点击「导入并审查」。也可以粘贴同一 PR 的 `/files` 或 `/commits` 页面链接。非默认租户需要先获得对应仓库的授权。

每次审查都会记录目标分支提交（base）和 PR 分支提交（head）。在同一租户、仓库和 PR 下，任一提交变化都会产生新的审查版本。打开「任务中心」中的任务，点击「查看 GitHub PR」可返回原 PR，展开「提交记录与历史报告」可切换最近 12 个版本。

工作台根据已导入的版本标记旧报告。下载 Diff 前后、回写评论前以及创建修复分支前，系统还会向 GitHub 核对提交。版本不匹配时会停止相应操作，并标记旧提交。

### 按仓库配置回写

管理员在「发起审查」的「GitHub 回写策略」中填写 `owner/repo`，点击「读取配置」，选择回写方式后点击「保存配置」。

| 回写方式 | GitHub 上的效果 |
| --- | --- |
| 关闭（`off`） | 只在站内保存审查结果 |
| 仅摘要（`summary`） | 在 PR 下创建或更新一条评论，显示提交、风险、发现数量和摘要 |
| 摘要与行级评论（`inline`） | 在摘要之外，每次审查最多发布 12 条可定位到 Diff 新旧行的评论 |

回写失败时，已完成的站内报告仍可查看。重试会复用已有报告，并检查已经发布的评论。

## GitHub Webhook

项目使用“GitHub 仓库 Webhook + 公网转发 + fine-grained PAT”接收 PR 事件，不需要创建或安装 GitHub App：

```text
GitHub Pull request 事件
        │
        ▼
https://<公网域名>/webhooks/github
        │  公网转发
        ▼
http://127.0.0.1:8080/webhooks/github
        │
        ▼
EvoAgent 创建异步审查任务
```

### 1. 配置 EvoAgent

先生成一个 Webhook Secret，并根据需要配置 GitHub fine-grained personal access token：

```powershell
$webhookBytes = New-Object byte[] 32
[Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($webhookBytes)
$env:EVOAGENT_GITHUB_WEBHOOK_SECRET = [Convert]::ToBase64String($webhookBytes)

# 私有仓库、PR 评论回写或自动修复需要；只审查公开仓库且不回写时可以不配置。
$env:EVOAGENT_GITHUB_TOKEN = '<GitHub fine-grained PAT>'

# 默认关闭。设为 true 后，审查完成时更新或创建 PR 评论。
$env:EVOAGENT_AUTO_POST_REVIEW = 'true'

python -m evoagent
```

Webhook Secret 用于验证 GitHub 请求头中的 HMAC-SHA256 签名，不能与登录用的 `EVOAGENT_AUTH_SECRET` 混用。Webhook 请求不携带管理台 Bearer Token；`/webhooks/github` 使用签名而不是用户登录进行认证。

fine-grained PAT 只授权需要接入的仓库，并按功能授予最小权限：

- 读取私有仓库 PR Diff：`Contents: Read`、`Pull requests: Read`；
- 回写审查评论：`Pull requests: Read and write`；
- 创建自动修复分支和提交：`Contents: Read and write`、`Pull requests: Read and write`。

只接收 Webhook 但不访问私有仓库、不回写评论且不执行自动修复时，可以不设置 PAT。密钥必须在启动 EvoAgent 前设置，修改后需要重启服务。

### 2. 建立公网转发

GitHub 无法访问 `127.0.0.1`，需要把公网 HTTPS 地址转发到本地 `http://127.0.0.1:8080`。任选一种已安装的转发工具，例如：

```powershell
# Cloudflare Quick Tunnel
cloudflared tunnel --url http://127.0.0.1:8080

# 或 ngrok
ngrok http 8080
```

命令启动后会显示一个形如 `https://example.trycloudflare.com` 或 `https://example.ngrok-free.app` 的公网 HTTPS 地址。保持 EvoAgent 和转发进程同时运行。临时公网地址通常会在转发工具重启后变化，变化后必须同步更新 GitHub Webhook 的 Payload URL。

上述快捷转发会把 8080 端口上的管理台和 API 一并暴露到公网，因此必须保持 `EVOAGENT_AUTH_REQUIRED=true`，并使用强管理员密码和随机 `EVOAGENT_AUTH_SECRET`。长期部署建议通过反向代理只公开 `/webhooks/github`（以及按需公开 `/health`），不要向公网暴露整个管理台。

### 3. 在 GitHub 仓库中添加 Webhook

进入目标仓库的 **Settings → Webhooks → Add webhook**，填写：

- **Payload URL**：`https://<公网域名>/webhooks/github`；
- **Content type**：`application/json`；
- **Secret**：与 `EVOAGENT_GITHUB_WEBHOOK_SECRET` 完全相同；
- **SSL verification**：保持启用；
- **Which events would you like to trigger this webhook?**：选择 **Let me select individual events**，只勾选 **Pull requests**；
- **Active**：保持勾选。

EvoAgent 会处理 `opened`、`reopened` 和 `synchronize` 三种 PR 动作；其他 `pull_request` 动作会正常接收但被忽略。服务会根据 payload 中的 `diff_url` 下载 Diff，并异步创建审查任务。

### 4. 验证连接

先确认本地服务和公网地址都能访问健康检查：

```powershell
Invoke-RestMethod http://127.0.0.1:8080/health
Invoke-RestMethod https://<公网域名>/health
```

然后新建 PR、重新打开 PR，或向 PR 推送一次提交。在 GitHub 的 **Settings → Webhooks → Recent Deliveries** 中应看到 `/webhooks/github` 返回 `202`；管理台的任务中心随后会出现对应审查任务。如果失败，优先检查公网转发进程是否仍在运行、Payload URL 是否包含 `/webhooks/github`、Secret 是否一致，以及 PAT 是否有目标仓库权限。

仓库级配置优先。未单独配置的仓库默认关闭回写，设置 `EVOAGENT_AUTO_POST_REVIEW=true` 后默认仅回写摘要。

自动修复只覆盖可确定安全的规则，例如调试输出、`shell=True` 和硬编码 Python 凭据；结果始终提交到新的 `evoagent/fix-pr-*` 分支，不直接修改源分支。

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/health` | 健康检查 |
| `POST` | `/v1/auth/login` | 登录并获取租户绑定的短期 Bearer Token |
| `POST` | `/v1/reviews` | 创建同步审查任务 |
| `POST` | `/v1/reviews?async=true` | 创建异步审查任务 |
| `POST` | `/v1/reviews/github` | 提交 `pr_url` 导入 PR，返回 `task_id` 和是否复用已有任务的 `duplicate` 字段 |
| `GET` | `/v1/review-settings?repository=owner/repo` | 管理员读取仓库的回写方式 |
| `POST` | `/v1/review-settings` | 管理员提交 `repository` 和 `publication`（`off`、`summary` 或 `inline`） |
| `GET` | `/v1/tasks/{id}` | 获取状态、轨迹和报告 |
| `GET` | `/api/tasks?page=1` | 分页列出任务，可选 `repository`、`pull_request`、`state` |
| `GET` | `/v1/tasks/{id}/progress` | 获取轻量状态、覆盖进度、预算、提交版本和回写状态 |
| `GET` | `/v1/tasks/{id}/workbench` | 获取文件列表、发现、独立修复结果和 PR 历史任务 |
| `GET` | `/v1/tasks/{id}/diff` | 按 `file`、`offset` 或 `side` 与 `line` 加载 Diff |
| `GET` | `/v1/tasks/{id}/report` | 获取 Markdown 报告 |
| `GET` | `/v1/tasks/{id}/feedback` | 获取该已完成任务的反馈历史 |
| `POST` | `/v1/tasks/{id}/accept` | 提交工作台返回的 `report_revision` 确认报告，版本过期或覆盖不完整时返回 409 |
| `POST` | `/v1/tasks/{id}/findings/{finding_id}` | 提交 `state`（`pending`、`accepted`、`false_positive`、`fixed`）和可选的 `note` |
| `POST` | `/v1/tasks/{id}/fix` | 创建自动修复分支和提交 |
| `POST` | `/v1/tasks/{id}/feedback` | 回流误报、漏报或坏修复 |
| `POST` | `/v1/tasks/{id}/cancel` | 请求取消任务 |
| `POST` | `/v1/tasks/{id}/resume` | 从检查点续跑，预算暂停的任务需传入 `additional_tokens` |
| `POST` | `/webhooks/github` | 接收 GitHub PR webhook |
| `POST` | `/v1/skills/reload` | 动态重新加载 Skill |
| `POST` | `/v1/evolution/auto` | 从失败案例生成并评测提示词版本 |
| `POST` | `/v1/evolution/propose` | 评测指定提示词候选版本 |
| `GET/POST` | `/v1/evaluation/cases` | 查询或增加版本化评测样本 |
| `GET` | `/v1/evolution/status` | 查询模型与评测门禁就绪状态 |
| `GET` | `/v1/evolution/runs` | 查询持久化的新旧版本评测记录 |
| `POST` | `/v1/skills/{name}/versions/{version}/activate` | 激活或回滚版本 |
| `POST` | `/v1/skill-evolution/auto` | 从确认反馈生成、回放并门禁 Skill 候选 |
| `POST` | `/v1/skill-evolution/propose` | 评测指定 Agent Skill `SKILL.md` artifact |
| `GET` | `/v1/skill-evolution/status?skill_name={name}` | 查询 Skill 门禁与激活版本 |
| `GET` | `/v1/skill-evolution/runs` | 查询 Skill 进化运行与指标 |
| `GET` | `/v1/skill-evolution/{name}/versions` | 查询 Skill artifact 版本链 |
| `POST` | `/v1/skill-evolution/{name}/versions/{version}/activate` | 激活或回滚 Skill artifact |
| `GET` | `/metrics` | Prometheus 文本指标 |
| `GET` | `/api/alerts` | 查询租户告警 |
| `GET` | `/api/audit` | 查询租户审计日志 |
| `GET` | `/api/queue/dead-letters` | 查询死信任务 |
| `POST` | `/v1/queue/dead-letters/replay` | 重放死信任务 |
| `GET/POST` | `/api/deployments/llm-review`、`/v1/deployments/llm-review` | 查询或配置灰度/影子发布 |

`POST /v1/reviews` 的 `diff` 最大默认 1 MiB；单任务默认最多 8 步、120 秒。可通过环境变量调整，详见 `.env.example`。

## 核心模块关系

```text
HTTP / GitHub Webhook
        │
        ▼
 ReviewService ── TaskStore(SQLite / PostgreSQL)
        │
        ▼
        ReviewHarness (EvoAgent Runtime / checkpoint / resume / budget / trace)
        │
        ├── DiffParser
        ├── Redis Streams / ACK / lease / retry / DLQ
        └── Agentic Lead/Workers
              ├── Lead：一次任务分配并判定风险；高风险时最多请求一轮返工；最终综合
              ├── Security Worker：输入/权限/敏感数据/危险调用链
              ├── Correctness/Reliability Worker：状态/异常/并发/资源/兼容性
              ├── Critic Worker：一次性盲审、反例与证据挑战
              └── Gates：格式、证据、置信度和发布门禁
```

## Skills 的定位与编写方式

`skills/` 下的目录是 Agent Skill 包，不是工具连接器目录。它们目前以审查领域为中心，是因为本项目的产品目标是代码审查；Skill 的职责是把某个领域的判断标准、调查步骤和输出约束注入模型，而不是自己执行 SQL、调用 GitHub 或创建网络连接。

一个 Skill 包至少包含一个 `SKILL.md`：

```text
skills/<skill-name>/
└── SKILL.md                 # YAML 元数据 + 完整运行指令
```

`SKILL.md` 的 frontmatter 由运行时读取：

- `name`：必须与目录名一致，且只使用小写字母、数字和连字符；
- `description`：只用于目录发现和路由，应该短而明确地说明何时启用；
- `allowed-tools`：该 Skill 允许 worker 使用的工具名集合。它是权限声明，不会安装或连接工具；最终权限还会与角色权限取交集；

frontmatter 后的 Markdown 正文才是 Skill 的核心。正文会在 Lead 选中 Skill 后注入对应 worker 的上下文，因此应写成可执行的审查协议，而不是几条标签式提示词。推荐至少包含：任务边界、适用/不适用范围、逐步调查流程、边界条件清单、证据与严重性标准、误报排除规则、修复与验证要求，以及稳定的输出字段。

Skill 可以附带文本资源（例如规范摘录、查询模板或测试清单）。运行时会把资源列入 Skill 包，并仅为已选中的 Skill 注册 `read_skill_resource`；资源不能通过路径穿越或符号链接逃逸出包目录。真正的工具连接由运行时的 `RepositoryToolSuite`、外部集成或插件提供，Skill 只声明“可以使用哪些已经存在的工具”。

运行时流程如下：

```text
磁盘扫描 SKILL.md
        ↓ 只暴露 name/description 给 Lead
Lead 选择相关 Skill
        ↓ 注入 instructions，并收窄 allowed-tools
Worker 使用仓库工具取证
        ↓
Finding gate 校验格式、证据、置信度和发布条件
```

因此，把 Skill 内容直接硬编码到全局上下文并不能完全等价：那会让每个任务都携带全部领域规则，增加上下文长度和相互干扰；Skill 机制可以按任务选择、限制工具权限、热加载版本，并通过 `/v1/skill-evolution/*` 做候选评测、门禁和回滚。对于只有一两句、没有独立选择价值的规则，直接放在全局 prompt 更合适；只有当一组规则有清晰边界、需要按场景启用或需要独立演进时，才应该做成 Skill。

本仓库的内置 Skill 已按上述结构补充了完整的 Mission、Review procedure、Checklist、Evidence/severity、Remediation/verification 和 Output contract。新增 Skill 时可复制其中一个目录，再根据领域替换这些章节，并用 `POST /v1/skills/reload` 让新任务加载最新版本。
