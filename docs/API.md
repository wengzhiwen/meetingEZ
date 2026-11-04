# MeetingEZ API 文档

## 概述

Web 应用由控制台和实时会议室组成：

- 控制台负责项目选择、会议创建和流程分流
- 会议室（`/live/<room>`）接入音源、显示字幕；所有人都可以打开
- 后端签发 OpenAI Realtime `client secret`，音频由浏览器通过 WebRTC 直连 OpenAI
- 后端接收转写文本，统一去重、翻译，经 SSE 分发

## 页面与登录

### `GET /`

控制台首页。

默认入口。

提供两条流程：

- 项目模式：先选项目、创建会议，再进入实时页
- 快速模式：不关联项目，直接进入实时页

### `GET /realtime`

实时会议入口：确认语言和项目后创建房间，跳转到 `/live/<room>`。

常见 query 参数：

- `mode=project|quick`
- `project=<project_id>`
- `meeting=<meeting_dir>`
- `meetingTitle=<meeting_title>`
- `primaryLanguage=<lang>`
- `secondaryLanguage=<lang>`
- `languageMode=single_primary|bilingual`

### `GET /live/<room>`

会议室页面。配置了 `ACCESS_CODE` 时未登录会跳到 `/login?next=<原地址>`，登录后回到这里。带有效的 `?k=<key>` 时可以接入音源（key 随后从地址栏移除）。

### `GET|POST /login`

访问码登录页。`next` 只接受 `/live/` 开头的路径，其他值一律回控制台。

- 当 `ACCESS_CODE` 为空时，登录保护自动关闭。
- 当 `ACCESS_CODE` 已配置时，所有页面与 API 都受 session 保护。

### `GET /logout`

清除 session 并回到登录页。

### `GET /health`

健康检查。

返回示例：

```json
{
  "status": "healthy",
  "service": "MeetingEZ",
  "version": "0.2.0"
}
```

## 后端 API

### `POST /workspace/launch-project-meeting`

从控制台创建会议目录并跳转到实时页。

表单字段：

- `project_id`
- `meeting_title`
- `meeting_date`
- `meeting_type`
- `primary_language`
- `secondary_language`
- `language_mode`
- `notes`

效果：

- 在项目目录下创建会议文件夹
- 写入 `_meeting.json`
- 重定向到 `/realtime?mode=project...`

### `GET /api/workspace/projects`

返回工作区项目列表。

### `GET /api/workspace/context-pack`

返回项目增强包（`realtimePrompt`、`realtimeKeywords`、`glossaryEntries` 等）。创建项目会议房间时服务端直接使用同一份数据。

---

## 实时房间 API

配置了 `ACCESS_CODE` 时，下面所有接口都要先登录，未登录返回 `401`。在此之上：

| 能力 | 需要 |
|---|---|
| 创建房间 | 登录 |
| 观看、导出 | 登录 + room id（不可猜测） |
| 增删音源、签发 client secret、上报转写、结束会议 | 登录 + room key（`X-Live-Key` 请求头） |

### `POST /api/live/rooms`

```json
{
  "title": "产品周会",
  "languages": ["zh", "en"],
  "projectId": "demo",
  "meetingDir": "2026-11-04-weekly",
  "terms": "MeetingEZ | Meeting EZ | 迷听易\n张三"
}
```

`languages` 是 1~2 种语言，支持 `zh`、`zh-TW`、`en`、`ja`、`ko`、`es`、`fr`、`de`、`pt`、`ru`；一种语言时不翻译。`terms` 一行一条，`标准写法 | 别名 | 别名`，与项目术语表合并。

返回 `201`：`{ "id": "...", "key": "...", "state": { ... } }`。

### `GET /api/live/rooms/<id>`

全量快照：`{ "rev": 42, "state": {...}, "segs": [...], "canContribute": false }`。

### `GET /api/live/rooms/<id>/stream?since=<rev>`

SSE。每条消息 `id` 是版本号，断线后 `EventSource` 带 `Last-Event-ID` 自动续传。`data` 与快照同构，只含 `since` 之后的变化；`state` 仅在房间状态变化时出现。

```json
{
  "rev": 43,
  "segs": [{
    "id": "aB3d-7",
    "seq": 7,
    "source": "aB3d",
    "t": 1793500000.1,
    "final": true,
    "done": false,
    "origin": 0,
    "lanes": [
      { "text": "这个方案可以。", "tail": "", "wait": false, "err": false },
      { "text": "This plan works.", "tail": "", "wait": false, "err": false }
    ]
  }]
}
```

- `lanes` 与房间的语言一一对应。`tail` 是还没切成子句的原文，`wait` 表示译文在路上，`err` 表示这一段翻译失败。
- `origin` 是原文所在栏；同一轮混说两种语言时为 `null`。
- `{ "id": "...", "seq": 7, "hidden": true }` 表示这一行应当消失（噪声幻觉或跨音源重复）。

### `POST /api/live/rooms/<id>/sources`

注册音源。`{ "label": "北京会议室", "kind": "mic|tab|app", "preset": "room|headset|digital" }`。`preset` 决定 `noise_reduction`：`far_field`、`near_field`、关闭。返回 `{ "id": "...", "label": "..." }`。

### `DELETE /api/live/rooms/<id>/sources/<sid>`

移除音源，未定稿的发言按现有文本定稿。

### `POST /api/live/rooms/<id>/sources/<sid>/secret`

签发该音源的 client secret：`{ "clientSecret": "...", "expiresAt": 0 }`。session 配置（模型、语言、keywords、prompt、降噪）完全由服务端决定。

### `POST /api/live/rooms/<id>/sdp`

代理 SDP 交换到 `/v1/realtime/calls`。请求头 `X-OpenAI-Client-Secret`，请求体是 SDP offer，返回 answer。

### `POST /api/live/rooms/<id>/sources/<sid>/events`

音源批量上报，重复投递是安全的。

```json
{ "events": [
  { "t": "partial", "item": "item_1", "text": "到目前为止的全部文本" },
  { "t": "final", "item": "item_1", "text": "定稿文本" },
  { "t": "drop", "item": "item_2" },
  { "t": "speech", "on": true },
  { "t": "status", "state": "listening", "detail": "silero" }
] }
```

### `POST /api/live/rooms/<id>/end`

结束会议。之后上报返回 `409`，观看和导出不受影响。

### `GET /api/live/rooms/<id>/export.<txt|vtt|json>`

导出字幕。

### `GET /api/live/qr.svg?text=<url>`

把加入链接画成二维码。

## 浏览器与 OpenAI

每个音源独立一路 WebRTC，封装在 `app/static/js/live/transcriber.js`：

1. `.../secret` 取 client secret，`.../sdp` 完成 SDP 交换，打开 `oai-events` DataChannel
2. 消费 `conversation.item.input_audio_transcription.delta` / `.completed` / `.failed`、`input_audio_buffer.committed`、`error`
3. Silero VAD 判断说完后发 `input_audio_buffer.commit`；噪声发 `input_audio_buffer.clear`

事件一律按 `item_id` 建模。不同轮次的 completed 不保证按序到达，`delta` 只是预览，`completed` 才是权威文本。

## 认证与错误约定

- 控制台、会议室页面和 `/api/workspace/*`、`/api/live/*` 都受 `ACCESS_CODE` 保护，未登录时 API 返回 `401`，页面跳转登录
- 实时房间：key 错误 `403`，房间不存在 `404`，已结束 `409`，多进程部署 `503`
- 错误响应统一为 `{ "error": "..." }`
