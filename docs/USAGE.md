# MeetingEZ 使用指南

## 启动

```bash
source venv/bin/activate
pip install -r requirements.txt
python run.py
```

打开：`http://localhost:5090`

## 环境变量

至少需要：

- `OPENAI_API_KEY`

可选：

- `ACCESS_CODE`
  配置后启用登录页；为空则直接进入应用。
- `TRANSCRIPTION_MODEL`
  每个音源的实时转写模型，默认 `gpt-live-transcribe`。
- `TRANSCRIPTION_DELAY`
  实时转写延迟/准确率档位，默认 `medium`。
- `LIVE_TRANSLATE_MODEL`
  字幕翻译模型，默认 `gpt-6-luna`。
- `LIVE_TRANSLATE_SERVICE_TIER`
  翻译服务档位，默认 `fast`，账号不支持时自动退回默认档。
- `LIVE_DATA_DIR`
  房间数据目录，默认 `./data/live`。
- `OPENAI_ASR_MODEL`
  离线文件转写模型，默认 `gpt-transcribe`。
- `OPENAI_ASR_MAX_RETRIES`
  离线 ASR 对超时、429 和 5xx 的重试次数，默认 `3`。
- `ASR_CHUNK_SECONDS`
  离线转写分块时长，默认 120 秒。越小时间戳越细、请求越多。

参考：[`env.example`](/home/wengzhiwen/meetingEZ/env.example)

## 开一场实时会议

### 1. 进入会议室

控制台选择“快速转写”（不关联项目）或从项目会议进入。确认会议名称和两种语言后点“进入会议室”。

- 第二种语言选“不翻译”就是单语言会议。
- 关联项目后自动使用项目的术语表、成员名和背景；也可以临时填术语，一行一条：`MeetingEZ | Meeting EZ | 迷听易`，竖线后面是常被听错的写法。

### 2. 接入音源

“音源”面板里选类型，填一个字幕上显示的名字，点“接入”。可以接入多个。

| 会议形式 | 建议 |
|---|---|
| 一间会议室 | 一台电脑接会议室麦克风，选“会议室 / 桌面麦克风” |
| 大会议室 | 多支麦分散摆放，每支一个音源。同一句话被多支麦听到只显示一次 |
| 两间会议室连线 | 每间一台电脑各接自己的麦克风，第二台用“共享”里的音源链接加入 |
| 线下 + 线上 | 会议室麦克风 + 会议软件的声音（网页版用“标签页音频”，客户端用“应用 / 系统音频”）。这样线上的人和线下的人都有字幕 |
| 全员线上 | 主持人接入会议软件的声音，再加自己的麦克风（会议软件输出里没有自己的声音） |

其他设备使用麦克风必须通过 HTTPS 访问。

### 3. 让所有人看到字幕

“共享”面板里有观看二维码和链接。放到投影上，大家扫码打开；配置了 `ACCESS_CODE` 时要先输入访问码，输完回到这场会议。每个人可以切换“双语”或只看一种语言，字号各自调整。投影用“显示”里的全屏和大字号。

字幕颜色：白色是说话人的原话，淡蓝色是翻译。灰色是还在识别中的文字。

### 4. 结束

点“结束”。所有音源停止，字幕仍可查看，在“共享”里导出文本、WebVTT 或 JSON。项目会议的字幕同时写入会议目录的 `realtime_transcript.json`。

关掉音源设备的页面会让它离线，但不会结束会议。

## macOS 应用 / 系统音频

转写会议客户端（Zoom、Teams 等）或整个系统的声音，需要在这台 Mac 上运行 MeetingEZ Capture（菜单栏程序，构建与安装见 `native-capture/README.md`），并在 系统设置 → 隐私与安全性 → 屏幕录制 中授权。

会议客户端的输出里没有你自己的声音。需要转写自己时，再接入一个麦克风音源，不需要混音。

## 常见问题

**字幕有重复。** 两个音源听到同一句话但文本差异很大时，去重可能漏判。把麦克风靠近说话人，或者减少重叠拾音的音源。

**字幕把一句话切得太碎。** 断句依据是约 650ms 的停顿，见 `app/static/js/live/endpointer.js` 的 `endSilenceMs`。

**音源状态显示“说话检测已降级”。** Silero VAD 没有加载成功，退回了能量检测，字幕仍可用但断句差一些。检查 `/static/vendor/vad/` 能否访问。

**启动后接口返回 503。** 实时房间只能跑在单进程里。用 `gunicorn run:app`，不要加 `-w 2`。

**没配置 `ACCESS_CODE` 会怎样？** 应用直接开放，不显示登录页，有链接的人都能看字幕。配置后所有页面都要访问码，包括观看字幕。目前只有这一个访问码，拿到它的参会者也能进控制台。

**字幕慢怎么排查？** 先跑 `python tools/live_smoke.py`，它会打印翻译的首字延迟。再看浏览器 console 和服务端日志（`logs/meetingez.log`），翻译失败时字幕上也会标“翻译失败”，原文不受影响。

## 浏览器要求

建议使用：

- Chrome / Edge 最新版

依赖能力：

- WebRTC
- MediaDevices
- Local Storage
- HTTPS 或 localhost
