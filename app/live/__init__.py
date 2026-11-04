"""实时双语字幕房间（live room）。

一场会议是一个房间：任意台设备上的任意个音源把转写文本送进来，服务端合并、去重、
翻译，再把两种语言的字幕广播给所有观看者。音频不经过本服务——每个音源直接通过
WebRTC 连 OpenAI，后端只签发短期 client secret。

模块划分：

- ``settings``    环境变量配置
- ``langs``       语言表、脚本分析、按语种归栏
- ``chunker``     把流式转写切成可翻译的子句
- ``dedupe``      同一句话被多个音源同时收到时的去重
- ``glossary``    术语表：别名确定性替换 + 翻译提示
- ``translator``  OpenAI Responses API 调用（子句流式翻译、整轮定稿、术语校正）
- ``room``        房间与 segment 状态机
- ``hub``         本进程内所有房间、后台时钟
- ``export``      导出 txt / vtt / json
- ``openai_session``  transcription session 配置、client secret 签发、SDP 交换
- ``routes``      Flask 蓝图
"""
