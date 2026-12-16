# 实时字幕架构

目标场景：多人通过数个共用音源，在一场会议里用两种语言来回沟通。不管会议怎么开（一间会议室、两间会议室连线、线上加线下），所有人都能看到两种语言的准实时字幕，字幕能用上已有的术语表。

## 总览

```text
 设备 A：会议室麦克风 ──┐ WebRTC（音频不经过本服务）
 设备 A：Zoom 应用音频 ─┼──> OpenAI gpt-live-transcribe（每个音源一路）
 设备 B：另一间会议室 ──┘        │ DataChannel：delta / completed
        │  Silero VAD 断句        │
        │  commit                 ▼
        └────────────────  浏览器（音源端）
                                  │ POST 转写文本（批量）
                                  ▼
                     ┌──────── 房间 Hub（Flask 进程内）────────┐
                     │ 跨音源去重 → 术语别名替换 → 子句切分    │
                     │ → gpt-6-luna 翻译（流式）→ 整轮定稿     │
                     │ → segments.jsonl                        │
                     └──────────────┬──────────────────────────┘
                                    │ SSE
                    投影 / 手机 / 笔记本：两栏逐句对齐的字幕
```

## 为什么不用 gpt-realtime-translate

上一版架构是同一路混音喂给 1 路转写 + 2 路 `gpt-realtime-translate`。对“两种语言来回切换”这个核心场景，它有几个结构性问题，都来自官方文档：

| 需求 | gpt-realtime-translate | 现在的做法 |
|---|---|---|
| 每句话两种语言都有 | [已是目标语言的语音可能完全静默](https://developers.openai.com/cookbook/examples/voice_solutions/realtime_translation_guide)，所以每一栏都缺一半内容 | 原文进它自己那一栏，译文补另一栏 |
| 两栏逐句对齐 | [事件没有 `item_id`，也没有轮次边界](https://developers.openai.com/api/reference/resources/realtime/translation-server-events)，只能靠静音超时猜 | 两栏由同一个 segment 产出 |
| 术语表 | [不支持提示词、术语表，可能替换错名字和实体](https://developers.openai.com/cookbook/examples/voice_solutions/realtime_translation_guide) | 翻译提示里直接约束 |
| 混说两种语言 | [官方列为需要自测的场景，并提到可能断断续续](https://developers.openai.com/cookbook/examples/voice_solutions/realtime_translation_guide) | 按子句归栏，混说时两栏都由模型渲染 |
| 多音源 | [官方建议按“音源数 × 语言数”开 session，不要混音](https://developers.openai.com/api/docs/guides/realtime-translation) | 音源数量不影响翻译结构 |
| 费用（每小时，1 个音源） | $5.10（转写 $1.02 + 翻译 2 × $2.04） | 约 $1.3（转写 $1.02 + 翻译约 $0.3，翻译部分是估算） |

它的优势是延迟低，而且直接出语音。本项目只要字幕，要的是“准实时”，用这点延迟换逐句对齐和术语控制是值得的。

## 关键设计

### 一个音源一路转写，不混音

混音会让重叠发言糊在一起，也无法标注来源。[OpenAI 的建议](https://developers.openai.com/cookbook/examples/voice_solutions/realtime_translation_guide)同样是保持音轨分离。代价是转写费按音源数线性增长。

### 断句：Silero VAD + 转写输出双保险

`gpt-live-transcribe` [不支持服务端 VAD，要求客户端检测说话结束后 commit](https://developers.openai.com/api/docs/guides/realtime-transcription)。上一版用固定阈值的能量检测，放到共用麦上很脆弱：空调声可能一直高于阈值，离麦远的人可能一直低于阈值。

- `app/static/js/live/vad.js`：[Silero VAD v6](https://github.com/snakers4/silero-vad/wiki/Quality-Metrics)（通过 [vad-web](https://github.com/ricky0123/vad) 在 AudioWorklet 里跑 WASM）。资产放在仓库里（约 13MB），不依赖 CDN。
- `app/static/js/live/endpointer.js`：把概率帧变成断句事件。650ms 静音算说完；独白超过 14 秒在下一个小停顿切一刀，超过 28 秒强切。
- 太短的声音（门响、敲桌）不提交，提交了可能[幻觉出一个词](https://www.datacamp.com/tutorial/gpt-live-transcribe-api)。
- VAD 和转写互相兜底：VAD 没听到但转写在出字（人离麦太远），以出字停止作为断句依据；VAD 听到了却长时间没有输出，判定连接卡死并重建。Silero 加载失败退回自适应噪声底的能量检测；连能量检测都起不来时，只靠出字停止也能工作。

### 翻译：只追加的子句 + 整轮定稿

```text
“这个方案我们讨论了很久，” ──切分──> 翻译 ──> 追加到另一栏（流式）
“最后决定下周五发布。”     ──切分──> 翻译 ──> 接在后面，上文作为提示
一轮说完（completed）       ────────> 整轮定稿 ──> 原位替换译文
```

- **只追加**：[AlignAtt4LLM（IWSLT 2026）](https://arxiv.org/abs/2606.03967)指出实际部署偏好只追加输出，反复重译半句会闪烁，还可能产生幻觉；[rma131/live-captions](https://github.com/rma131/live-captions) 观察到半句译文可能和整句意思相反。所以子句送出后不回改，整轮结束只定稿一次。
- **切分优先级**（`chunker.py`）：句末标点 > 足够长时的逗号 > 太长强切 > 停顿太久。日语、韩语动词在句末，阈值更保守。
- **翻译不阻塞转写**：翻译在线程池里跑（[CaptionMesh](https://github.com/mtabo/captionmesh) 记录过在转写循环里等翻译会饿死转写）。同一轮同一栏串行，翻译比说话慢时把待译子句合并成一次调用，不会积压。
- **定稿按需**：只有一个子句且文本没变的短句不重译，来回对话里的“好的”不会闪一下。
- **原文栏受保护**：定稿结果里的原文只能改术语，改写幅度过大就丢弃（`_accept_polish`）。

### 按语种归栏

`gpt-live-transcribe` [不返回检测语言](https://developers.openai.com/api/docs/guides/realtime-transcription)。`langs.py` 用脚本特征做零延迟判断：跨脚本语对（中/英、日/英）基本不会错；同脚本语对（英/法）退回停用词统计；中文里夹一两个英文词不算混说；真正混说或判断不了时，标记 `mixed`，两栏都由模型渲染。

### 跨音源去重

多个共用音源几乎必然串音：同一间会议室的两支麦、外放远端声音的会议室麦和直接采集的会议 App。

判断依据是“时间重叠 + 文本高度重合”（`dedupe.py`）。**藏掉真话比多一行重复严重得多**，所以两条都要满足：复述对方的话发生在对方说完之后，不算串音；文本要求按序出现的连续匹配块，比词袋相似度更难被常用词骗过。判断一直持续到定稿，判错了还能翻回来。

多音源时新发言先攒约 1 秒再显示，够判断是否重复，避免重复行闪现。单音源时没有这个延迟。重复内容也不会花钱翻译。

### 术语表的三个作用点

1. **识别时**：canonical 和人员名作为 `keywords` 下发，项目背景作为 `prompt`。[官方建议和实测都显示二者结合效果最好](https://www.datacamp.com/tutorial/gpt-live-transcribe-api)。
2. **上屏前**：已知别名（历史识别错误）确定性替换，零延迟、零成本。别名绝不作为 keywords 下发，那会强化错误拼写。大小写归一只用于不可能是普通单词的写法（`MeetingEZ`、`GPT6`），术语表里的 `Go`、`REST` 不会把普通的 go、rest 改掉。
3. **翻译和定稿时**：术语进提示，处理音译类的未知错误，也保证译文写法一致。

### 长会议不断流

| 情况 | 处理 |
|---|---|
| session [60 分钟上限](https://developers.openai.com/api/docs/guides/realtime-conversations) | 到期前 5 分钟建好新连接，在一轮说完的边界切换，新连接清掉切换前听到的内容（不重复），旧连接排空最后一句（不丢失）。一直有人说话时最多等 30 秒，强制切一刀 |
| `connectionState=disconnected` | 经常自愈，等 4 秒 |
| `failed` / DataChannel 断开 | 立刻重连，不限次数，退避封顶 10 秒；断线时未定稿的内容按现有文本定稿 |
| 静默卡死 | 持续有人说话但 25 秒没有输出就重建连接，翻倍退避（也可能只是音乐） |
| key 失效、房间已结束 | 停止重试，显示错误 |
| 完全收不到 completed | commit 后 8 秒按现有文本定稿 |
| 服务重启 | 房间从 `data/live/<id>/` 恢复，观看者和音源端自动续上 |

### 观看者：版本号而不是消息队列

Hub 里每次变化递增 `rev`，SSE 连接只记住“我看到哪个版本了”，有变化就取最新状态。慢客户端不会积压，也不需要给每个观看者维护缓冲，断线重连也是同一条路径。

Hub 在进程内存里，所以**只能单进程**（`gunicorn.conf.py`：1 worker、100 线程）。多 worker 会让音源和观看者落到不同进程彼此看不见，所以用文件锁把这种错误变成明确的 503，而不是静默的“字幕没出来”。一个观看设备占一个线程。

### 权限

配置了 `ACCESS_CODE` 时，会议室的页面和接口都要先登录，和控制台同一道门，观看字幕也不例外。扫码进来的人输完访问码会回到原来的会议页。

在此之上，room id 不可猜测，用来观看；room key 单独生成，持有者才能接入音源，因为签发 client secret 会产生费用。key 进页面后立刻从地址栏去掉，直接分享地址栏就是只读链接。

## 音频采集

| 音源 | API | 降噪 | 说明 |
|---|---|---|---|
| 会议室 / 桌面麦 | `getUserMedia` | `far_field` | 开启自动增益，离麦远的人音量低 |
| 耳麦 | `getUserMedia` | `near_field` | 关闭自动增益 |
| 标签页 | `getDisplayMedia` | 关闭 | 已经是干净的数字信号。画面轨拿到就停；选完不跳到被采集的标签页（`CaptureController`），方便接着接麦克风 |
| 应用 / 系统音频 | macOS 采集器 | 关闭 | 见 `native-capture/README.md`，一台机器一条流 |

麦克风一律关闭浏览器降噪（服务端处理，避免处理两遍）。回声消除默认关闭，只在这台设备外放远端声音时打开。例外：同一台设备已经在采集标签页时，新接入的会议室麦克风默认打开回声消除——会议声音多半正从这台设备外放，Chrome 的回声消除能减掉浏览器自己播放的声音，麦克风只剩现场的人；漏掉的由去重兜底。用户手动改过就不再替他改。

## 成本

按 1 小时、持续有人说话估算：

| 项目 | 单价 | 用量 | 费用 |
|---|---|---|---|
| `gpt-live-transcribe` | $0.017/分钟 | 每个音源 60 分钟 | $1.02/音源 |
| `gpt-6-luna` Fast 档 | $0.20 / $1.00 每百万 token | 约 100 万输入、10 万输出（估算） | 约 $0.3 |

用默认档翻译费用减半。翻译费用基本不受音源数影响，因为重复内容不翻译。

## 已知限制

- **没有说话人标注。** [`gpt-live-transcribe` 不提供](https://developers.openai.com/api/docs/guides/realtime-transcription)。字幕只能标到音源，同一支麦下的不同人分不开。
- **同一支麦的重叠发言**只能依赖模型本身，分开收音才能真正解决。
- **去重是启发式的。** 串音质量很差时（远处的麦只听到只言片语）可能漏判，表现为多一行。
- **延迟**约等于转写延迟 + 子句积累 + 翻译首字，预计 3~5 秒（尚未用真实 API 实测，用 `tools/live_smoke.py` 测）。
- **其他设备用麦克风必须 HTTPS。** 观看不受限制。

## 文件

```text
app/live/               后端：room（状态机 + Hub）、chunker、dedupe、langs、glossary、
                        translator、openai_session、export、routes
app/static/js/live/     前端：main、transcriber、endpointer、vad、capture、room-client、caption-view
app/static/vendor/vad/  Silero VAD + onnxruntime-web
templates/live*.html    设置页和会议页
tests/                  test_live_core.py、test_live_client.mjs、e2e/
tools/live_smoke.py     真实 API 验证
```
