"""Gunicorn 配置。`gunicorn run:app` 会自动读取本文件。

实时房间的状态在进程内存里，所以只能有一个 worker；并发靠线程。每个观看字幕的设备
占用一个线程（SSE 长连接），threads 决定了一场会议能容纳多少人。多个 worker 会让
音源和观看者落到不同的进程、彼此看不见，服务端检测到这种情况会直接报错。
"""
import os

bind = f"{os.getenv('HOST', '0.0.0.0')}:{os.getenv('PORT', '5090')}"
workers = 1
worker_class = 'gthread'
threads = int(os.getenv('LIVE_THREADS', '100'))
# gthread 的 timeout 只针对 worker 心跳，不限制 SSE 请求时长。
timeout = 120
# SSE 线程要等到下一次心跳才能发现要退出。不值得等：观看者会自动重连，房间能从磁盘恢复。
graceful_timeout = 5
