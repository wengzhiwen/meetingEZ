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
  实时原文转写模型，默认 `gpt-live-transcribe`。
- `TRANSCRIPTION_DELAY`
  实时转写延迟/准确率档位，默认 `medium`。
- `REALTIME_TRANSLATION_MODEL`
  实时翻译模型，默认 `gpt-realtime-translate`。
- `REALTIME_TRANSLATION_INPUT_MODEL`
  Realtime Translation 的输入转写模型，默认 `gpt-live-transcribe`。
- `OPENAI_ASR_MODEL`
  离线文件转写模型，默认 `gpt-transcribe`。
- `OPENAI_ASR_MAX_RETRIES`
  离线 ASR 对超时、429 和 5xx 的重试次数，默认 `3`。
- `ASR_CHUNK_SECONDS`
  离线转写分块时长，默认 120 秒。越小时间戳越细、请求越多。

参考：[`env.example`](/home/wengzhiwen/meetingEZ/env.example)

## 页面操作

### 1. 登录

如果配置了 `ACCESS_CODE`：

- 访问首页会先跳到登录页
- 输入访问码后进入控制台首页

### 2. 选择入口

首页控制台提供两条流程：

- `快速转写`
  不关联项目，直接进入实时页
- `项目模式`
  先选项目、建立会议，再进入实时页

如果从项目模式进入：

- 会先创建会议目录
- 同时写入 `_meeting.json`
- 实时页会自动带上项目、会议、语言画像信息

### 3. 打开设置

点击底部工具栏中的 `设`：

- 测试后端 OpenAI 连接
- 查看当前连接状态
- 查看当前项目模式 / 快速模式
- 选择音频输入源
- 选择麦克风设备
- 配置两种不同的目标语言
- 配置语言模式
- 在项目模式下选择项目增强来源
- 调整字体大小

### 4. 开始会议

点击底部工具栏最右侧按钮 `开始`。

当前按钮是单一切换按钮：

- 未开始时：显示 `开始`
- 会议进行中：显示 `结束`

### 5. 字幕显示

实时翻译过程中：

- 独立 `gpt-live-transcribe` session 的 transcript 进入原文栏，是唯一权威原文
- 双语模式下，两路 Translation output transcript 分别进入第一语言、第二语言栏
- 单语模式下仅运行原文转写，不创建 Translation session
- 双语模式为了让权威原文获得项目背景和术语提示，会比旧的两路
  Translation 架构多运行一路 `gpt-live-transcribe`，需要纳入使用成本评估
- 收到 delta 后逐字更新，收到 done/completed 后写入最终字幕
- 本地 ASR 每约 500ms 流式发送一包音频；请求期间的新音频会排队续发，积压时自动合并较大音频包追赶进度。字幕会把最多 6 个短服务分段缓冲到约 64 字后再定格，并修复分段边界的重叠字和词中断句
- 本地 ASR 会把「主要语言/第二语言」以 `language` / `secondary_language`（Qwen3-ASR 英文语言名，如 `Japanese`）query 参数随 `/api/start` 下发，供服务端锁定转写语言，避免纯自动检测把日语等整段错检成英语；旧版服务端会忽略这两个参数
- 启用本地翻译后，本地模型会先在原语言内译校 ASR 的错词、重复和错误断句，再以译校稿生成各目标语言；同语目标栏显示译校稿，不再直接复制原始 ASR

- 底部 `原` 按钮可在当前页面隐藏或恢复原文栏；每次打开实时页默认显示原文
- 宽屏隐藏原文后，两种译文左右排列；竖屏下保持上下排列

### 6. 其他工具

底部工具栏还包括：

- `测`
  麦克风测试
- `滚`
  自动滚动开关
- `下`
  下载 TXT 记录
- `空`
  清空当前记录

## 音频输入源

### 麦克风

适用于本机说话场景。

### 标签页音频

适用于转写浏览器中的远程会议。

操作要点：

1. 在设置里切换到“使用标签页音频”
2. 点击 `开始`
3. 浏览器弹窗里选择正确的标签页
4. 勾选“共享标签页音频”

### 应用 / 系统音频（macOS 采集器）

适用于转写本机其他应用（Zoom/Teams 等会议客户端）或整个系统的音频输出。

前置条件：本机运行 MeetingEZ Capture（菜单栏程序，构建与安装见 `native-capture/README.md`），
并在 系统设置 → 隐私与安全性 → 屏幕录制 中授权（macOS 将采集其他应用音频归为屏幕录制）。

操作要点：

1. 设置里切换到「应用 / 系统音频（macOS 采集器）」，状态行显示「已连接」
2. 勾选要采集的应用；或勾选「采集整个系统音频」
3. 需要转写自己的声音时勾选「同时录制本地麦克风」——会议 App 的输出里没有你自己
4. 点击 `开始`；首次使用如未授权，点「申请权限」触发系统弹窗

## 当前体验说明

### 状态显示

- 页面顶部显示当前模式：
  - `项目模式`
  - `快速模式`
- 未开始时，底部计时区显示状态文字
- 会议进行中，显示累计时长
- 音量条与计时在同一工具栏内
- 连接状态仅在设置浮层内显示

### 项目模式与快速模式

- 项目模式
  会加载项目术语、背景说明和近期会议来增强实时转写与后置处理
- 快速模式
  不关联项目，不加载项目增强包，但仍可使用实时转写、智能修正和翻译

### 本地存储

浏览器会保存：

- 字幕记录
- 音频输入源
- 设备选择
- 主要语言 / 第二语言
- 语言模式
- 最近选择的项目
- 字体大小
- 自动滚动开关

## 导出

点击 `下` 会导出 TXT：

- 导出时间
- 条目顺序
- 每条字幕内容

## 常见问题

### 没配置 `ACCESS_CODE` 会怎样？

应用直接开放，不显示登录页。

### 为什么点击开始后浏览器弹出权限请求？

因为页面需要：

- 麦克风权限
- 或屏幕/标签页共享权限

### 翻译慢怎么排查？

看两处日志：

- 浏览器 console：`UI [perf]`
- 后端日志：`[perf]`

### 连续讲话为什么以前会卡到说完才出字？

当前默认实时模型为 `gpt-live-transcribe`，并发送 `delay: "medium"`
平衡会议字幕延迟和准确率。不发送 `turn_detection`，由浏览器侧能量 VAD
在静音后发送 `input_audio_buffer.commit`。`delay` 可选
`minimal` / `low` / `medium` / `high` / `xhigh`，值越低首个 delta 越快、准确率略降。

## 浏览器要求

建议使用：

- Chrome / Edge 最新版

依赖能力：

- WebRTC
- MediaDevices
- Local Storage
- HTTPS 或 localhost
