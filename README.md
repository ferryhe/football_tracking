# Football Tracking Workspace

[![CI](https://github.com/ferryhe/football_tracking/actions/workflows/ci.yml/badge.svg)](https://github.com/ferryhe/football_tracking/actions/workflows/ci.yml)

[English](#english) | [中文](#中文)

A responsive React/Vite workspace UI for the **football video tracking** pipeline, running on Replit. The Python tracking pipeline is preserved as-is from the upstream project; this repo replaces the original Windows desktop UI with a path-routed multi-artifact web workspace, reverse-proxied through a Node.js API server.

> Upstream pipeline: [`github.com/ferryhe/football_tracking`](https://github.com/ferryhe/football_tracking) — see [`python_backend/README.md`](./python_backend/README.md) for the original docs (configs, detector weights, output formats).

## English

Use Python 3.14 locally. CI tests the Python backend on 3.13 and 3.14.
Run `uv sync --locked` from the repository root. The lock selects CUDA 13.0
on Windows x64 and CPU wheels on Linux x64. Run `uv run ruff check python_backend`
and `uv run python python_backend/scripts/project.py test --python-only`.
Use `uv run ruff format` on edited Python files.

### Architecture

```
Browser
  │
  ▼  HTTPS via $REPLIT_DOMAINS
[ shared Replit proxy (port 80) ]
  │
  ├─ /        → artifacts/web         (React + Vite + shadcn/ui frontend)
  └─ /api/*   → artifacts/api-server  (Node.js Express reverse proxy)
                  │
                  ▼  pathRewrite ^/ → /api/v1/
                python_backend          (FastAPI tracking service, port 8000)
```

- The **Node API server** proxies `/api/*` to the Python FastAPI service. It uses `fixRequestBody` so JSON request bodies survive the round-trip through `express.json()`.
- The **Python backend** lives in `python_backend/` and is **not** part of the pnpm workspace; it's a standalone Python project with its own `pyproject.toml`. The tracking pipeline remains compatible with upstream, while the local FastAPI surface adds workspace endpoints for metrics, review reports, renders, and highlights.
- All paths are routed by the shared Replit proxy — never call service ports directly.

### Repository layout

```
.
├── artifacts/
│   ├── web/                 React frontend (6 pages, shadcn/ui, i18n, dark mode)
│   ├── api-server/          Express reverse proxy to Python backend
│   └── mockup-sandbox/      Component preview sandbox (unused for this app)
├── python_backend/          FastAPI tracking pipeline (standalone Python project)
│   ├── football_tracking/   Pipeline + API code
│   ├── config/              YAML tracking configs
│   ├── data/                Source videos (drop your videos here)
│   ├── outputs/             Run artifacts and rendered videos
│   └── weights/             Detector model checkpoints (.pt)
├── lib/                     Shared TS libs (workspace)
├── scripts/                 Workspace utility scripts
├── pnpm-workspace.yaml
└── replit.md                Project context for the Replit Agent
```

### Frontend pages (artifacts/web)

| Path | Page | Purpose |
| --- | --- | --- |
| `/` or `/production` | Production | Sequential original-video, three-frame calibration, trial/tuning, full tracking/review, and verified-product workspace |
| `/history` | Production History | Grouped source history with exact-run/product deep links and contextual advanced actions |

`/baseline` and `/broadcast` migrate into the appropriate Production/History step. `/ai` and `/deliverable` remain unlisted compatibility routes for one release. See the [cutover operator guide](./docs/operations/production-workflow-cutover.md) and the fail-closed [release validation template](./docs/operations/production-workflow-release-validation.md).

Production trial and calibration highlights:

- **Field Setup card** — captures a sample frame from the chosen video, requests an AI suggestion that marks the playing field, and forwards the accepted `config_patch` to the run. Suggestion is auto-invalidated when the source video or config changes.
- **Frame Range** — optional `start_frame` and `max_frames` inputs let you do quick partial-clip tests (leave both empty to process the full video).
- **Auto-redirect** — after a run is queued, the user is sent to `/history` to watch progress.

Review, improvement, and highlight outputs:

- **Run metrics and manifest** — each run writes reproducible summaries for raw/cleaned tracks, audit reports, AI review triggers, player-track artifacts when available, event candidates, and generated renders. `player_tracks.json` is an artifact, not a guarantee that stable continuous player tracking is fully productized.
- **Detector candidate contract** — normal runs write `tracking_contract.v2.json` with content-scoped deterministic IDs for every pre-filter detector candidate. Temporal runs expose only stitched core frames at the top level; offline classification and selective review remain evidence-bound batch workflows.
- **Camera motion audit** — follow-cam renders also write `camera_motion_audit.json`, a standalone review report for abrupt pan, acceleration, or zoom changes in the final camera path.
- **Event candidates** — completed runs can expose `event_candidates.json` with shot and goal candidates. These are review candidates, not confirmed football events.
- **Highlight clips** — the Deliverable page can render a short `highlight.mp4` from a selected event candidate; the child run writes `highlight_report.json` and appears in History as a highlight job.
- **Stable AI improvement workflow** — use [`docs/operations/ai-improvement-workflow.md`](./docs/operations/ai-improvement-workflow.md) to rerun review/improvement checks against an existing output directory. AI audit explains issues; AI improvement creates bounded candidates for missing balls, dense noise, follow-cam motion, or highlight boundaries and then compares them before final selection. The recipe favors temporal chunks for full-video speed, reserves SAHI/ROI for explicit bounded approvals, and never executes approval files just because they exist.
- **Real-video validation record** — use [`docs/operations/real-video-ai-improvement-validation.md`](./docs/operations/real-video-ai-improvement-validation.md) to record the exact command, video, output directory, model/mode, timing, produced artifacts, visual checks, and final playable tracking/follow-cam/highlight outputs.

### Official repository commands

Run these commands from the repository root. They select the root virtual environment, set the backend import path, and keep the working directory consistent; callers must not set `PYTHONPATH` manually.

```bash
pnpm start
pnpm test
pnpm train -- --help
pnpm validate:full-video -- --run-dir python_backend/outputs/runs/<video>/<run-id> --resume
```

Use `pnpm check`, `pnpm status`, and `pnpm stop` for the managed local UI lifecycle. The browser URL printed by `pnpm start` is the only local URL operators need. The low-level Python and workspace commands below are implementation details, not alternate operator entrypoints. See the [operation guide](./python_backend/docs/operation-guide.en.md) for recovery and delivery checks.

### Workflows (managed automatically on Replit)

The Replit base module supplies uv. The backend uses Python 3.14 in the repository root `.venv` and keeps `python_backend` as its working directory.

| Workflow                                       | Command                                                                          |
| ---------------------------------------------- | -------------------------------------------------------------------------------- |
| `Python FastAPI Backend`                       | `cd python_backend && UV_PROJECT_ENVIRONMENT=.venv uv run --project .. --locked --python 3.14 python -m uvicorn football_tracking.api.app:app --host 0.0.0.0 --port 8000 --reload` |
| `artifacts/api-server: API Server`             | `pnpm --filter @workspace/api-server run dev`                                    |
| `artifacts/web: web`                           | `pnpm --filter @workspace/web run dev`                                           |
| `artifacts/mockup-sandbox: Component Preview`  | `pnpm --filter @workspace/mockup-sandbox run dev`                                |

### Verification

```bash
pnpm test
```

This official gate checks the backend suite and OpenAPI contract without a caller-managed import path, then runs the broadcast UI tests, workspace type-check, and production build. Full-match media is intentionally outside ordinary CI; validate a completed P3 run with `pnpm validate:full-video`.

### Environment variables

| Name                      | Required | Purpose                                                                       |
| ------------------------- | -------- | ----------------------------------------------------------------------------- |
| `SESSION_SECRET`          | yes      | Express session secret                                                        |
| `PYTHON_API_URL`          | no       | Python backend URL — defaults to `http://localhost:8000`                      |
| `PROVIDER_OPENAI_API_KEY` | no       | OpenAI key for richer AI recommendations; if unset, local heuristics are used |
| `PROVIDER_OPENAI_BASE_URL`| no       | Override OpenAI-compatible base URL                                           |
| `PROVIDER_OPENAI_CHAT_MODEL` | no    | Override chat model name                                                      |

These are stored as Replit Secrets. **Do not** create `.env` files for them.

### Drop-in usage

1. Put one or more `.mp4` videos under `python_backend/data/`.
2. Make sure a YOLO detector checkpoint is available at `python_backend/weights/football_ball_yolo.pt` (or update `detector.model_path` in your YAML).
3. Run `pnpm start`, open the printed URL, and use **Production** for the full-match delivery flow.
4. Confirm three real frames and the field, review every candidate (or explicitly continue a zero-candidate queue), then recompute and render.
5. After the UI reports `ready`, run `pnpm validate:full-video -- --run-dir <run-directory> --resume`; `ready` proves immutable lineage, while this separate gate proves media integrity and records the declared audio limitation.

### What changed vs. upstream

- The original React/Vite UI in `python_backend/frontend/` has been **replaced** by `artifacts/web/`; the archived copy was removed to keep this repo layout minimal.
- A Node.js Express **reverse proxy** sits in front of FastAPI to fit Replit's path-routed proxy and to simplify local dev URLs.
- The frontend now has two primary destinations: the sequential Production workspace and grouped Production History, with dark/light mode, EN/中文 i18n, and mobile responsive navigation.
- Frame-range partial-clip runs (`start_frame` / `max_frames`) were added to the baseline UI; the backend already accepted these fields.
- The backend now writes review artifacts (`ball_audit.json`, `ai_review_triggers.json`, `camera_motion_audit.json`, `event_candidates.json`, and player artifacts such as `player_tracks.json` when available) and supports child render jobs for follow-cam deliverables and highlight clips.

### Offline global ball trajectory (P2)

After a detector run and candidate-classifier inference, solve an evidence-bound full-video trajectory in a dedicated output directory:

```powershell
python python_backend/scripts/solve_global_ball_trajectory.py `
  --source-video python_backend/data/match.mp4 `
  --contract python_backend/outputs/run/tracking_contract.v2.json `
  --predictions python_backend/outputs/candidate_inference/candidate_predictions.v1.json `
  --output-dir python_backend/outputs/global_ball_trajectory_v1
```

The solver independently rebinds the source-video SHA-256, video metadata, candidate-v1 identities, the exact contract snapshot, and the full classifier probability population. It streams JSON into a temporary SQLite index and uses a bounded second-order candidate graph. If candidate or beam limits prune the graph, the report says `beam_approximation`; it never claims an exact unconstrained optimum. Optional `--pitch-report` and `--player-tracks` priors are used only when they carry matching source-video lineage. Otherwise they degrade to a neutral, audited prior.

The generation contains `ball_track.v2.csv`, `global_ball_trajectory_decisions.v1.jsonl`, and `global_ball_trajectory_report.v1.json`. The report is the atomic commit marker and appears only after final source verification; readers must treat a directory without it as incomplete. Short evidence-bounded gaps may be `interpolated`; longer gaps are `unknown`. `out_of_view` requires explicit upstream evidence. The target directory must not already exist: each run commits a new immutable generation by atomically publishing that report marker, so failures cannot overwrite an earlier generation.

### Hybrid broadcast camera path (P2)

Bind that trajectory back to the same source video and solve a cut-aware virtual camera path:

```powershell
python python_backend/scripts/solve_hybrid_broadcast_camera.py `
  --source-video python_backend/data/match.mp4 `
  --ball-track python_backend/outputs/global_ball_trajectory_v1/ball_track.v2.csv `
  --trajectory-report python_backend/outputs/global_ball_trajectory_v1/global_ball_trajectory_report.v1.json `
  --output-dir python_backend/outputs/hybrid_camera_v1
```

The solver estimates bounded source-camera pan/zoom evidence from adjacent frames, starts a new shot at an evidence-backed hard cut, and fuses that evidence with the global ball track. `detected` targets have the strongest weight; `interpolated` targets stay explicitly interpolated and are down-weighted. `unknown` and `out_of_view` frames never receive ball coordinates or ball-derived targets: they use audited source motion, a bounded hold, or a wide/home fallback. A cut resets pan velocity, zoom state, and cross-shot fusion history.

Each immutable generation contains `camera_path.v2.csv`, `camera_motion_evidence.v1.jsonl`, `hybrid_broadcast_camera_decisions.v1.jsonl`, `camera_motion_audit.json`, and the report-last commit marker `hybrid_broadcast_camera_report.v1.json`. The path keeps the standard crop columns used by the existing camera audit and renderer, while adding shot, cut, motion, target-source, confidence, and fallback provenance. Render a verified path with:

```powershell
python python_backend/scripts/render_hybrid_camera_path.py `
  --source-video python_backend/data/match.mp4 `
  --camera-path python_backend/outputs/hybrid_camera_v1/camera_path.v2.csv `
  --hybrid-report python_backend/outputs/hybrid_camera_v1/hybrid_broadcast_camera_report.v1.json `
  --output-video python_backend/outputs/hybrid_camera_v1.mp4
```

---

## 中文

本地开发使用 Python 3.14，最低支持 3.13。仓库根目录执行 `uv sync --locked`。
Windows x64 使用 CUDA 13.0，Linux x64 使用 CPU。用 Ruff 检查和格式化改动的 Python 文件。

一个跑在 Replit 上的足球视频追踪 Workspace UI。Python 追踪流水线沿用上游项目；本仓库把原来的 Windows 桌面 UI 替换成了一套路径路由的多 artifact 网页工作台，前面挂着一个 Node.js API 反向代理。

> 上游：[`github.com/ferryhe/football_tracking`](https://github.com/ferryhe/football_tracking) — 配置、检测权重、输出格式等原始文档见 [`python_backend/README.md`](./python_backend/README.md)。

### 架构

```
浏览器
  │
  ▼  HTTPS（$REPLIT_DOMAINS）
[ Replit 共享代理（80 端口） ]
  │
  ├─ /        → artifacts/web         （React + Vite + shadcn/ui 前端）
  └─ /api/*   → artifacts/api-server  （Node.js Express 反向代理）
                  │
                  ▼  路径重写 ^/ → /api/v1/
                python_backend          （FastAPI 追踪服务，8000 端口）
```

- **Node API server** 把 `/api/*` 转发到 FastAPI；通过 `fixRequestBody` 让 JSON 请求体能完整穿过 `express.json()`。
- **Python 后端** 是独立 Python 项目，**不在** pnpm workspace 里；追踪主流程保持与上游兼容，本地 FastAPI 额外提供指标、审核报告、渲染和集锦相关的工作台接口。
- 所有访问都走 Replit 共享代理，**别直接打服务端口**。

### 目录结构

```
.
├── artifacts/
│   ├── web/                 React 前端（6 个页面、shadcn/ui、国际化、暗黑模式）
│   ├── api-server/          Express 反向代理
│   └── mockup-sandbox/      组件预览沙箱（本项目暂未使用）
├── python_backend/          FastAPI 追踪流水线（独立 Python 项目）
│   ├── football_tracking/   流水线与 API 代码
│   ├── config/              YAML 追踪配置
│   ├── data/                源视频（把你的视频放这里）
│   ├── outputs/             任务产物与渲染视频
│   └── weights/             检测器权重（.pt）
├── lib/                     共享 TS 库（workspace）
├── scripts/                 Workspace 工具脚本
├── pnpm-workspace.yaml
└── replit.md                给 Replit Agent 的项目说明
```

### 前端页面（artifacts/web）

| 路径 | 页面 | 用途 |
| --- | --- | --- |
| `/` 或 `/production` | 比赛制作 | 按原片、三帧校准、试跑调参、全量追踪复核、已验证成品依次推进 |
| `/history` | 成品历史 | 按原片分组并通过精确任务链接查看任务、成品证据和上下文高级操作 |

`/baseline` 与 `/broadcast` 会迁移到比赛制作或精确成品历史；`/ai` 与 `/deliverable` 作为不展示在主导航中的兼容入口保留一个版本。操作说明见[切换指南](./docs/operations/production-workflow-cutover.md)，发布前必须填写[发布验证模板](./docs/operations/production-workflow-release-validation.md)。

「比赛制作」中的试跑与校准要点：

- **球场设置卡片** —— 抽取一帧预览，让 AI 自动识别球场区域；接受后建议的 `config_patch` 会随任务提交。源视频或配置变更时建议自动失效。
- **帧范围** —— 可选 `start_frame` / `max_frames`，便于快速试跑一小段（留空则处理整段）。
- **自动跳转** —— 任务排队后自动跳到「历史」页让你看进度。

审核、改进与集锦输出：

- **指标与运行清单** —— 每次任务都会写出 raw/cleaned 轨迹、审核报告、AI 审核触发、可用时的球员轨迹产物、事件候选和渲染结果摘要。`player_tracks.json` 是产物记录，不等同于已经完成稳定连续追人能力。
- **镜头运动审核** —— follow-cam 渲染会额外写出 `camera_motion_audit.json`，专门复核最终镜头路径里的突然平移、突然加速或突然缩放。
- **事件候选** —— 已完成任务可生成 `event_candidates.json`，其中包含射门和进球候选；这些是待复核候选，不是已确认事件。
- **集锦短片** —— 「成品任务」页可以从某个事件候选渲染 `highlight.mp4`；子任务会写 `highlight_report.json`，并在「历史」页显示为集锦任务。
- **稳定 AI improvement 工作流** —— 见 [`docs/operations/ai-improvement-workflow.md`](./docs/operations/ai-improvement-workflow.md)。AI audit 只解释问题；AI improvement 会为丢球、密集噪声、follow-cam 抖动或集锦边界创建有界候选，并在最终选择前比较质量。整视频提速默认走 temporal chunk；SAHI/ROI 只用于显式批准的有界恢复窗口；approval 文件不会因为存在就自动执行。
- **真实视频验证记录** —— 见 [`docs/operations/real-video-ai-improvement-validation.md`](./docs/operations/real-video-ai-improvement-validation.md)，记录命令、视频、输出目录、模型/模式、耗时、关键产物、视觉检查和最终 tracking/follow-cam/highlight 是否可播放。

### 仓库唯一正式命令

以下命令都从仓库根目录运行。入口会自行选择根 `.venv`、设置后端导入路径并固定工作目录，不要再手工设置 `PYTHONPATH`。

```powershell
pnpm start
pnpm test
pnpm train -- --help
pnpm validate:full-video -- --run-dir python_backend/outputs/runs/<视频>/<run-id> --resume
```

托管界面的环境检查、状态查看和停止分别使用 `pnpm check`、`pnpm status`、`pnpm stop`。`pnpm start` 打印的浏览器地址是本地操作唯一需要打开的地址。底层 Python 与 workspace 命令仅供内部实现，不是第二套操作入口。恢复、故障处理和交付清单见[中文操作指南](./python_backend/docs/operation-guide.zh.md)。

### Replit 工作流（自动管理）

| 工作流                                     | 命令                                                                                |
| ------------------------------------------ | ----------------------------------------------------------------------------------- |
| `Python FastAPI Backend`                   | `cd python_backend && UV_PROJECT_ENVIRONMENT=.venv uv run --project .. --locked --python 3.14 python -m uvicorn football_tracking.api.app:app --host 0.0.0.0 --port 8000 --reload` |
| `artifacts/api-server: API Server`         | `pnpm --filter @workspace/api-server run dev`                                       |
| `artifacts/web: web`                       | `pnpm --filter @workspace/web run dev`                                              |
| `artifacts/mockup-sandbox: Component Preview` | `pnpm --filter @workspace/mockup-sandbox run dev`                                |

### 验证命令

```powershell
pnpm test
```

这个正式检查会在无需手工导入路径的情况下验证后端全量测试和 OpenAPI，再执行广播页测试、整库类型检查和生产构建。普通 CI 不处理整场媒体；已完成的 P3 run 必须另用 `pnpm validate:full-video` 验收。

### 环境变量

| 名称                       | 必需 | 用途                                                                |
| -------------------------- | ---- | ------------------------------------------------------------------- |
| `SESSION_SECRET`           | 是   | Express session 密钥                                                |
| `PYTHON_API_URL`           | 否   | Python 后端地址，默认 `http://localhost:8000`                       |
| `PROVIDER_OPENAI_API_KEY`  | 否   | OpenAI key；不设则使用本地启发式建议                                |
| `PROVIDER_OPENAI_BASE_URL` | 否   | 自定义 OpenAI 兼容 base URL                                         |
| `PROVIDER_OPENAI_CHAT_MODEL` | 否 | 自定义对话模型名                                                    |

这些都通过 Replit Secrets 配置，**不要**写到 `.env` 里。

### 上手流程

1. 把你的 `.mp4` 视频放进 `python_backend/data/`。
2. 确认 `python_backend/weights/football_ball_yolo.pt` 存在（或在 YAML 里改 `detector.model_path`）。
3. 运行 `pnpm start`，打开命令打印的地址，全场交付统一进入「比赛制作」。
4. 确认三个真实帧和球场区域；逐个复核候选（零候选时也要明确确认继续），再重算并渲染。
5. 页面进入 `ready` 后运行 `pnpm validate:full-video -- --run-dir <run 目录> --resume`。`ready` 证明不可变血缘完整，独立验收才证明媒体可解码、时长一致并记录音频限制。

### 与上游的差异

- 上游 `python_backend/frontend/` 的旧 UI 已被 `artifacts/web/` 取代；归档副本已移除，以保持仓库目录精简。
- 在 FastAPI 前面加了一个 Node.js Express **反向代理**，匹配 Replit 的路径路由模型，也方便本地调用。
- 前端主导航整合为「比赛制作」与「成品历史」，并保留暗黑/明亮主题、中英切换和移动端响应式导航。
- 「跑基线」UI 增加了 `start_frame` / `max_frames` 帧范围（后端早已支持，只是 UI 没暴露）。
- 后端新增审核产物（`ball_audit.json`、`ai_review_triggers.json`、`camera_motion_audit.json`、`event_candidates.json`，以及可用时的 `player_tracks.json` 等球员产物），并支持跟随镜头成品和集锦短片两类子渲染任务。

### P2 离线全局球轨迹

检测器运行并完成候选分类后，可在独立目录求解整段视频的证据绑定轨迹：

```powershell
python python_backend/scripts/solve_global_ball_trajectory.py `
  --source-video python_backend/data/match.mp4 `
  --contract python_backend/outputs/run/tracking_contract.v2.json `
  --predictions python_backend/outputs/candidate_inference/candidate_predictions.v1.json `
  --output-dir python_backend/outputs/global_ball_trajectory_v1
```

求解器会重新校验视频完整 SHA-256、FPS/尺寸/帧数、candidate-v1 身份、精确契约快照和完整分类概率集合；大 JSON 会流式落入临时 SQLite，再以有界二阶候选图求解。候选上限或 beam 发生剪枝时，报告会明确标记 `beam_approximation`，不会宣称得到无约束精确最优解。`--pitch-report` 与 `--player-tracks` 只有携带匹配的视频血缘时才参与成本，否则以中性先验降级并留下审计原因。

输出目录固定包含 `ball_track.v2.csv`、`global_ball_trajectory_decisions.v1.jsonl` 和 `global_ball_trajectory_report.v1.json`。报告是原子提交标记，仅在最终来源复验通过后出现；读取方必须把缺少报告的目录视为未完成。短且有两端证据的缺口可标记为 `interpolated`；超过上限必须为 `unknown`；只有明确的上游离场证据才可标记 `out_of_view`。目标目录必须尚不存在；每次运行都通过原子发布报告标记来提交新的不可变 generation，因此绑定失败、取消或写盘失败不可能覆盖历史成功目录。

### P2 混合广播镜头路径

将全局轨迹与同一个源视频重新绑定后，可生成识别平移、缩放与切镜的虚拟镜头路径：

```powershell
python python_backend/scripts/solve_hybrid_broadcast_camera.py `
  --source-video python_backend/data/match.mp4 `
  --ball-track python_backend/outputs/global_ball_trajectory_v1/ball_track.v2.csv `
  --trajectory-report python_backend/outputs/global_ball_trajectory_v1/global_ball_trajectory_report.v1.json `
  --output-dir python_backend/outputs/hybrid_camera_v1
```

`detected` 球目标权重最高，`interpolated` 保留原状态并降权；`unknown/out_of_view` 永远不写球坐标或球派生目标，只允许使用有审计记录的源镜头运动、有界保持或宽景/home 回退。硬切镜会开启新 shot，并清空平移速度、缩放状态和跨镜头融合历史。输出包含 `camera_path.v2.csv`、逐帧镜头运动证据、逐帧融合决策、cut-aware 镜头审计，以及最后写入的 `hybrid_broadcast_camera_report.v1.json` 提交标记。可用 `render_hybrid_camera_path.py` 对路径与报告重新验签后逐帧渲染。
