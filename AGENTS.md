# AGENTS.md

本文件是本仓库给 Codex/通用代码 Agent 使用的工作规则。若与用户当前明确要求冲突，以用户要求为准。

## 基本协作

- 始终使用简体中文回复。
- 先读当前代码和文档，再改文件；不要基于旧记忆假设项目状态。
- 优先做窄范围、可验证的修改，避免顺手重构。
- 工作区可能有用户未提交改动；不要还原、覆盖或清理与任务无关的变更。
- 不要删除会议数据、项目数据、音频、转写稿、纪要或记忆文件，除非用户明确要求。

## 项目事实

- Web 应用入口是 Flask：`run.py` -> `app/__init__.py` -> `app/routes.py`。
- 控制台入口是 `/`，实时会议室是 `/live/<room>`，由 `/realtime` 创建。
- 全系统只用 OpenAI 一家模型供应商。OpenRouter、智谱、VibeVoice 的代码已于 2026-07-31 全部删除，本地 Qwen3-ASR 已于 2026-11-04 移除，不要重新引入。
- 实时字幕：每个音源 1 路 `gpt-live-transcribe`（WebRTC），后端统一去重和翻译（默认 `gpt-6-luna`），经 SSE 分发给所有观看者。不要换回 `gpt-realtime-translate`，原因见 `docs/AUDIO_ARCHITECTURE.md`。
- Realtime client secret 由 `/api/live/rooms/<id>/sources/<sid>/secret` 签发。
- 前端不保存 OpenAI 标准 API Key。
- 离线会议处理由 `meeting_agent` CLI 完成，ASR 用 `gpt-transcribe`（`/v1/audio/transcriptions`）。

## 常用命令

```bash
source venv/bin/activate
python run.py
gunicorn run:app  # 读取 gunicorn.conf.py；实时房间只能单进程，不要加 -w 2
python -m meeting_agent status --project <项目名>
python -m meeting_agent run --project <项目名> --meeting <会议目录名>
yapf -ir meeting_agent/ app/
pylint meeting_agent/ app/
python3 -m py_compile app/routes.py
python -m unittest tests.test_live_core tests.test_asr_pipeline
node tests/test_live_client.mjs
python tests/e2e/run_live_e2e.py --audio speech.wav  # 真实浏览器 + 假 OpenAI
python tools/live_smoke.py  # 真实 API，确认模型权限和延迟
```

项目没有前端构建步骤。

## 关键文件

- `app/routes.py`：控制台路由、后台处理触发。
- `app/live/`：实时字幕后端（`room.py` 状态机与 Hub、`chunker.py`、`dedupe.py`、`translator.py`、`routes.py` 等）。
- `app/workspace_service.py`：项目、会议、上下文包、术语和文件管理服务。
- `app/static/js/live/`：实时字幕前端（`transcriber.js` 单音源管线、`endpointer.js` 断句、`vad.js`、`main.js` 页面）。
- `app/static/js/workspace/`：控制台 SPA 原生 JS 模块。
- `meeting_agent/asr/router.py`：离线 ASR 状态编排（只剩 OpenAI 一个 provider）。
- `meeting_agent/asr/engine.py`：`OpenAIASREngine`，gpt-transcribe 分块转写。
- `meeting_agent/config.py`：Pydantic settings 与目录配置。
- `meeting_agent/llm/client.py` 和 `meeting_agent/llm/prompts.py`：纪要生成。
- `meeting_agent/memory/`：项目记忆写入。

## 修改实时字幕时

- 先读 `docs/AUDIO_ARCHITECTURE.md`，里面记录了每个设计的原因和不能放宽的约束。
- 同步检查 `app/live/settings.py`、`env.example` 和当前文档。
- 保持 session 类型为 `transcription`，不要改成对话模式；不发送 `turn_detection`。
- 保持后端签发 client secret，不要把 API Key 暴露给浏览器。
- `prompt` / `keywords` 里含 `<`、`>`、换行会让整个 session 被拒，走 `normalize_keyword_list`。
- 别名是已知的识别错误，不能作为 keywords 下发。
- 改连接、断句、轮换逻辑后跑 `tests/e2e/`，这些问题单元测试测不全。

## 修改离线 Agent 时

- 区分“转写”与“纪要”：`transcript.json` 是转写，`minutes.md` 是纪要。
- 实时用 `gpt-live-transcribe`，离线用 `gpt-transcribe`，两者端点和参数都不同，不要互换。
- `gpt-transcribe` 不返回时间戳；transcript 的时间戳是按分块边界和字符数估算的。
- `/v1/audio/transcriptions` 不校验未知字段，参数拼错会静默忽略，必须用真实音频 A/B 验证。
- ASR 状态写在 `_asr_state.json`，中间进度写在 `transcript.json.progress`（带 signature 校验）。
- 处理流程锁和错误文件用于 Web 轮询，修改时要保持兼容。

## 文档规则

- 当前事实优先更新 `README.md`、`docs/API.md`、`docs/AUDIO_ARCHITECTURE.md`、`docs/USAGE.md`、`docs/realtime-transcription-best-practices.md`。
- `docs/FEATURE_*.md` 和旧设计文档可能记录历史方案，不要因为局部代码变更而大规模重写。
- 修改模型或 API 用法时，如果信息可能过期，先核对官方文档。

## 验证建议

- Python 路由改动：至少运行 `python3 -m py_compile app/routes.py`。
- CLI Agent 改动：优先运行相关 `python -m meeting_agent ...` 命令做烟测。
- 前端改动：实时字幕跑 `node tests/test_live_client.mjs` 和 `tests/e2e/`；控制台检查浏览器控制台相关路径、事件名、DOM id 是否一致。
- 文档改动：至少用 `rg` 搜索旧模型名、旧 endpoint 或旧流程描述，确认当前文档没有明显矛盾。
