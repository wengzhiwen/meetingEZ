# MeetingEZ

面向**多人、多个共用音源、两种语言来回切换**的会议：不管会议怎么开，所有人打开一个链接就能看到两种语言逐句对齐的准实时字幕。

- 一场会议是一个房间：任意台设备接入任意个音源（麦克风、Chrome 标签页、macOS 应用 / 系统音频，见 [`native-capture/`](native-capture/README.md)）
- 所有人扫码或打开链接观看，手机、笔记本、投影都可以
- 每一句话都同时出现在两栏：说的是哪种语言，原文就进哪一栏，译文补在另一栏；同一句话里夹杂两种语言也能处理
- 同一句话被多个音源同时听到（两支麦、外放的远端声音），只显示一次
- 术语表在识别、上屏、翻译三个环节都起作用
- 音频由浏览器直连 OpenAI，服务端只签发短期 `client secret`，API Key 不进浏览器

全部模型来自 OpenAI：实时转写 `gpt-live-transcribe`、字幕翻译 `gpt-6-luna`、离线转写 `gpt-transcribe`、纪要 `gpt-5.6-sol`。

## 快速开始

```bash
source venv/bin/activate
pip install -r requirements.txt
python run.py
```

默认地址 `http://localhost:5090`，核心配置见 [`env.example`](env.example)。

生产环境用 `gunicorn run:app`（读取仓库里的 `gunicorn.conf.py`）。**实时房间只能跑在单个进程里**，不要加 `-w 2`；并发靠线程。其他设备要用麦克风必须走 HTTPS，放在 nginx 后面时 SSE 已通过响应头关闭了缓冲。

第一次部署后，用 `python tools/live_smoke.py` 确认账号的模型权限和实际延迟。

## 环境变量

- `OPENAI_API_KEY` — 全系统唯一模型凭据
- `ACCESS_CODE` — 可选，保护所有页面和接口，包括观看字幕
- `TRANSCRIPTION_MODEL` — 每个音源的实时转写模型，默认 `gpt-live-transcribe`
- `TRANSCRIPTION_DELAY` — 转写延迟/准确率档位，默认 `medium`
- `LIVE_TRANSLATE_MODEL` — 字幕翻译模型，默认 `gpt-6-luna`
- `LIVE_TRANSLATE_SERVICE_TIER` — 翻译服务档位，默认 `fast`，账号不支持时自动退回
- `LIVE_DATA_DIR` — 房间数据目录，默认 `./data/live`
- `OPENAI_ASR_MODEL` — 离线文件转写模型，默认 `gpt-transcribe`
- `OPENAI_ASR_MAX_RETRIES` — 离线 ASR 的超时、限流和服务端错误重试次数，默认 `3`
- `SECRET_KEY` — Flask session 密钥

## 使用方式

1. 控制台选择快速转写或项目会议，确认两种语言，进入会议室；
2. 在“音源”里接入麦克风或会议软件的声音。其他会议室的电脑用“共享”里的音源链接加入；
3. 把“共享”里的观看二维码放到投影上，大家扫码看字幕，可以只看自己的语言；
4. 点“结束”。字幕仍可查看和导出，项目会议会自动写入会议目录。

## 测试

```bash
python -m unittest tests.test_live_core tests.test_asr_pipeline
node tests/test_live_client.mjs
python tests/e2e/run_live_e2e.py --audio speech.wav   # 真实浏览器 + 假 OpenAI，依赖见文件头
```

## 文档索引

- 实现接口：[docs/API.md](docs/API.md)
- 实时字幕架构：[docs/AUDIO_ARCHITECTURE.md](docs/AUDIO_ARCHITECTURE.md)
- 使用说明：[docs/USAGE.md](docs/USAGE.md)
- 变更记录：[docs/CHANGELOG.md](docs/CHANGELOG.md)
- 术语约定：[docs/TERMINOLOGY.md](docs/TERMINOLOGY.md)
- Realtime 实践笔记：[docs/realtime-transcription-best-practices.md](docs/realtime-transcription-best-practices.md)
- 会议纪要 Agent：[docs/meeting_minutes_agent.md](docs/meeting_minutes_agent.md)
- macOS 本地采集器：[native-capture/README.md](native-capture/README.md)

## 会议纪要 Agent

仓库含离线会议录音处理的命令行 Agent（转写、纪要生成、项目记忆维护），
详见 [docs/meeting_minutes_agent.md](docs/meeting_minutes_agent.md)。

## 许可证

MIT
