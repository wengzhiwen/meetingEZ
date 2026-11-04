# CLAUDE.md

本文件为 Claude Code 在本仓库中工作时提供指引。

**沟通语言约定：始终使用简体中文与用户交流。**

## 项目现状

MeetingEZ 是一个轻量的会议实时字幕和会后纪要工具。核心场景：多人通过数个共用音源，在一场会议里用两种语言来回沟通，所有人都能看到两种语言的准实时字幕。

- 控制台 `/`：项目选择、会议创建、会议文件/音频/术语/背景管理。
- 会议室 `/live/<room>`：任意设备接入任意个音源（麦克风、标签页、macOS 应用/系统音频），所有人打开链接或扫码看字幕。`/realtime` 是创建房间的入口。
- 音频由浏览器经 WebRTC 直连 OpenAI，后端只签发短期 Realtime `client secret`，浏览器不保存标准 API Key。
- 后端接收转写文本，负责跨音源去重、翻译和分发。翻译用文本模型（默认 `gpt-6-luna`），**不要换回 `gpt-realtime-translate`**，原因见 `docs/AUDIO_ARCHITECTURE.md`。
- 仓库仍保留 CLI 会议纪要 Agent，用于离线音频转写、纪要生成和项目记忆维护。

**全系统只用 OpenAI 一家模型供应商。** 不要重新引入 OpenRouter、智谱或 VibeVoice——
这些供应商的代码已在 2026-07-31 全部删除，不是"暂时屏蔽"。本地 Qwen3-ASR 引擎也已在
2026-11-04 随实时字幕重写移除。

## 常用命令

```bash
# 开发启动
source venv/bin/activate
python run.py

# 生产启动（读取 gunicorn.conf.py：1 worker + 多线程。实时房间只能单进程，不要加 -w 2）
gunicorn run:app

# CLI Agent
python -m meeting_agent status --project <项目名>
python -m meeting_agent run --project <项目名> --meeting <会议目录名>

# 格式化与检查
yapf -ir meeting_agent/ app/
pylint meeting_agent/ app/

# 测试
python -m unittest tests.test_live_core tests.test_asr_pipeline
node tests/test_live_client.mjs
python tests/e2e/run_live_e2e.py --audio speech.wav  # 真实浏览器 + 假 OpenAI，依赖见文件头

# 真实 OpenAI API 验证（模型权限、参数、延迟）
python tools/live_smoke.py [--audio speech.wav]

# 基础语法校验
python3 -m py_compile app/routes.py
```

默认 Web 地址：`http://localhost:5090`。虚拟环境通常位于 `venv/`。

## 运行时关键配置

配置来自 `.env`，主要入口在 `meeting_agent/config.py` 和 `app/live/settings.py`。

- `OPENAI_API_KEY`：唯一凭据。Realtime client secret 签发、字幕翻译、离线 ASR、纪要生成都用它。
- `OPENAI_BASE_URL`：可选，代理地址。端到端测试也靠它指向假服务。
- `TRANSCRIPTION_MODEL`：每个音源的实时转写模型，默认 `gpt-live-transcribe`。
- `TRANSCRIPTION_DELAY`：实时转写延迟档位 minimal/low/medium/high/xhigh，默认 `medium`。
- `LIVE_TRANSLATE_MODEL`：字幕翻译模型，默认 `gpt-6-luna`。
- `LIVE_TRANSLATE_REASONING_EFFORT`：默认 `none`，短句翻译不需要推理。
- `LIVE_TRANSLATE_SERVICE_TIER`：默认 `fast`，账号不支持时自动退回默认档。
- `LIVE_DATA_DIR`：房间数据目录，默认 `./data/live`。
- `OPENAI_ASR_MODEL`：离线文件 ASR 模型，默认 `gpt-transcribe`。
- `OPENAI_ASR_LANGUAGES`：离线 ASR 的预期输入语言（逗号分隔短码），留空自动检测。
- `ASR_CHUNK_SECONDS`：离线 ASR 分块时长，默认 120 秒。
- `ACCESS_CODE`：可选访问码，保护所有页面和接口（包括观看字幕）；为空时不启用登录保护。

## 架构概览

```
控制台
  app/routes.py
  app/workspace_service.py
  templates/workspace*.html
  app/static/js/workspace/*.js

实时字幕后端
  app/live/routes.py          Flask 蓝图
  app/live/room.py            房间与 segment 状态机、Hub（单进程）
  app/live/chunker.py         流式转写切成子句
  app/live/dedupe.py          跨音源去重
  app/live/langs.py           语言表、按语种归栏
  app/live/glossary.py        术语表
  app/live/translator.py      Responses API 翻译
  app/live/openai_session.py  transcription session 配置、client secret、SDP

实时字幕前端
  templates/live.html、live_setup.html
  app/static/js/live/main.js          页面
  app/static/js/live/transcriber.js   单音源转写管线（连接、断句、轮换、重连）
  app/static/js/live/endpointer.js    断句状态机
  app/static/js/live/vad.js           Silero VAD（资产在 app/static/vendor/vad/）
  app/static/js/live/capture.js       音频采集
  app/static/js/live/room-client.js   REST、SSE、事件批量上报
  app/static/js/live/caption-view.js  字幕渲染

macOS 本地采集器（音源之一：其他应用/系统音频）
  native-capture/                     SwiftPM，无第三方依赖，详见其 README
  app/static/js/local-collector-client.js    浏览器侧 WS 客户端 + PCM→MediaStream 管线
  app/static/js/collector-pcm-worklet.js      AudioWorklet 环形缓冲

CLI Agent
  meeting_agent/__main__.py
  meeting_agent/asr/router.py
  meeting_agent/llm/client.py
  meeting_agent/memory/*.py

共享模型与配置
  meeting_agent/models.py
  meeting_agent/config.py
  meeting_agent/glossary/*.py
```

## 实时字幕链路

完整设计和决策依据在 `docs/AUDIO_ARCHITECTURE.md`，改动前先读。

```
每个音源：浏览器采集 -> WebRTC -> gpt-live-transcribe -> delta/completed
                        Silero VAD -> commit
音源端把文本 POST 给房间 -> 去重 -> 别名替换 -> 切子句 -> gpt-6-luna 流式翻译
                         -> 整轮定稿 -> SSE 推给所有观看者
```

几条容易踩的约束：

- `gpt-live-transcribe` 不支持服务端 VAD，不要下发 `turn_detection`；轮次边界完全由客户端 commit 决定。
- `delta` 只是预览，`completed` 才是权威文本；一切按 `item_id` 建模，不同轮次的 completed 不保证按序到达。
- session 有 60 分钟上限，`transcriber.js` 会提前建好新连接再切换。改连接逻辑时跑 `tests/e2e/`。
- 子句译文只追加、不回改，整轮结束只定稿一次。不要改成反复重译半句，会闪烁，还可能翻反。
- 去重必须同时满足时间重叠和文本重合。藏掉真话比多一行重复严重得多，放宽前想清楚。
- 原文栏以转写为准，模型只能改术语（`_accept_polish`）。
- Hub 状态在进程内存里，只能单进程；观看者一人占一个线程（gthread）。
- 配置了 `ACCESS_CODE` 时，会议室的页面和接口和控制台同受保护，**不做免登录观看**。room key 是登录之上的第二层，管的是能否接入音源。
- 不要把标准 API Key 放入浏览器端代码。不要回退到浏览器 WebSocket + Base64 PCM 推流。

### 音源之一：macOS 本地采集器（应用/系统音频）

`native-capture/` 是独立的 Swift 菜单栏程序（ScreenCaptureKit 纯音频采集），在
`127.0.0.1:17642` 提供 WebSocket：文本帧 JSON 控制协议 + 二进制帧 16kHz 单声道
Float32 PCM。浏览器端 `local-collector-client.js` 经 AudioWorklet 把 PCM 重建成
MediaStream，作为一个音源接入，下游链路与麦克风/标签页完全相同。

- 采集器只解决采集：除只读状态面板（服务/权限/电平/帧统计）外无任何 GUI——
  应用选择、权限引导等配置 UI 全在 web 端，web 端改版不需要更新采集器。
- WS 握手校验 Origin（默认只放行 localhost/127.0.0.1/[::1] 任意端口），
  Origin 缺失即拒绝，防恶意网页连本机端口窃听音频。
- 应用选择合同是 bundleId（不是 pid），容忍应用重启；连接模型 last-wins；
  无客户端时立即停止 SCK 采集。
- 协议 v1 已冻结（见 `native-capture/README.md`），改动需两侧同步并 bump 版本。
- 浏览器 WebSocket 的 `binaryType` 必须设为 `arraybuffer`（默认 Blob 会导致 PCM 静默丢弃）。

### 术语表

术语在三个环节起作用（`app/live/glossary.py`）：

- 识别时：canonical 和人员名作为 `keywords` 下发，项目背景作为 `prompt`。
- 上屏前：已知别名确定性替换。别名是已知的识别错误，**不能**作为 keywords 下发。
- 翻译和定稿时：术语进提示，处理音译类的未知错误。

## 离线会议处理链路

CLI Agent 处理项目/会议目录中的录音文件：

```
音频文件
  -> ASRRouter -> OpenAIASREngine (gpt-transcribe)
  -> transcript.json
  -> GPT 纪要生成
  -> minutes.md / actions.md / timeline.md / context.md
```

`OpenAIASREngine` 从项目、会议、人员与已确认术语生成识别上下文。小于 25MB
的支持格式直接上传，大文件按静音分块；超时、429 和 5xx 做有界重试。
`transcript.json.progress` 的签名覆盖音频内容、模型、分块和上下文参数，只有全部
分块成功才原子替换正式 `transcript.json`。

`meeting_agent/asr/engine.py`（`OpenAIASREngine`）的几个约束来自模型能力：

- `gpt-transcribe` 只支持 `response_format=json|text`，**不返回时间戳**
  （`verbose_json` 会被 400 拒绝）。时间戳由分块边界推导，块内再按字符数把
  时长摊到句子上——这是估算值，够纪要和 timeline 用，不能做逐词对齐。
- 分块**不重叠**：没有时间戳就无法对重叠文本去重。跨块连贯性靠把上一块结尾
  文本放进下一块的 `prompt`。
- `prompt` / `keywords` / `languages` 从 `meeting_dir.parent` 推导项目目录后，
  自动读 `_context.json`、`_glossary.json`、`_people.json` 构造。
  CLI 多项目模式下 ASRRouter 拿到的是全局 Config，不能直接用 `config.meetings_dir`。
- `transcript.json.progress` 的每条记录带 `signature`（模型@分块长度），
  换模型或改分块长度后旧进度会被丢弃，避免复用出错位的转写稿。
- `/v1/audio/transcriptions` 是 multipart 端点，**不做未知字段校验**——参数拼错
  会静默忽略而不是报错。改这里的参数要用真实音频 A/B 验证，不能只看 HTTP 200。

## 数据与状态文件

项目和会议状态以文件形式持久化：

- `data/live/<room>/`：实时房间（`meta.json`、`segments.jsonl`）。meta 里有 room key，不要外泄。
- `realtime_transcript.json`：项目会议结束时写入会议目录的实时字幕，已存在时不覆盖。
- `_project.json`：项目配置。
- `_people.json`：项目成员。
- `_meeting.json`：会议元数据。
- `transcript.json`：正式转写稿。
- `transcript.json.progress`：ASR 中间进度。
- `_asr_state.json`：ASR provider、状态、错误。
- `_processing.lock` / `_processing.error` / `_processing.progress`：后台处理状态。
- `_glossary.json` / `_glossary.pending.json`：术语表。
- `minutes.md` / `actions.md` / `timeline.md` / `context.md`：纪要与项目记忆。

术语约定见 `docs/TERMINOLOGY.md`：`transcription` 是转写，`minutes` 是 AI 生成的纪要。

## 前端约定

- 无构建步骤，直接使用原生 JS 和 ES modules。
- 实时字幕：`app/static/js/live/`，样式 `app/static/css/live.css`。
- 控制台 SPA：`app/static/js/workspace/`，样式 `app/static/css/workspace-spa.css`。

修改前端时保持现有原生 JS 模块风格，不引入打包器或框架。

## 文档维护约定

优先更新这些当前文档：

- `README.md`
- `docs/API.md`
- `docs/AUDIO_ARCHITECTURE.md`
- `docs/USAGE.md`
- `docs/realtime-transcription-best-practices.md`
- `docs/meeting_minutes_agent.md`

`docs/FEATURE_*.md` 和旧设计文档可能包含历史方案，除非用户明确要求，不要把一次运行时改动扩大为大规模历史文档重写。

## 代码风格

- Python：遵循 `pyproject.toml` 中 yapf 配置，88 列，4 空格。
- JavaScript：保持当前原生模块风格，少做全局状态扩散。
- 变更运行时模型时，同时检查 `app/live/settings.py`、`env.example` 和当前文档。
- 不要删除或覆盖用户数据目录、会议目录、项目目录和生成的纪要文件，除非用户明确要求。
