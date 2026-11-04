"""假的 OpenAI 服务：真实的 WebRTC 对端 + 假的转写和翻译结果。

浏览器走的是和线上完全相同的代码路径（真实的 RTCPeerConnection、Opus 音频、
DataChannel、Silero VAD），只是对端换成这里。转写内容是脚本化的：听到声音就开始按
脚本出 delta，收到 commit 就定稿当前这一句。
"""
import asyncio
import json
import threading
import time

from aiortc import RTCPeerConnection, RTCSessionDescription
from flask import Flask, Response, jsonify, request
import numpy as np


class Session:
    """一路 transcription session。"""

    def __init__(self, fake, secret, config):
        self.fake = fake
        self.secret = secret
        self.config = config
        self.created_at = time.time()
        self.pc = None
        self.channel = None
        self.events = []
        self.audio_frames = 0
        self.last_voice_at = 0.0
        self.line_index = 0
        self.item_counter = 0
        self.item_started_at = 0.0
        self.current_item = None
        self.current_text = ''
        self.emitted = 0
        self.closed = False
        self.expires_at = 0

    def send(self, payload):
        if self.channel is not None and self.channel.readyState == 'open':
            self.channel.send(json.dumps(payload))

    def on_message(self, raw):
        event = json.loads(raw)
        self.events.append(event['type'])
        if event['type'] == 'input_audio_buffer.commit':
            self.on_commit()
        elif event['type'] == 'input_audio_buffer.clear':
            # 这句话旧连接也听到了，会由它定稿，这里不能再说一遍。
            if self.current_item is not None:
                self.fake.line_cursor = max(self.fake.line_cursor, self.line_index + 1)
            self.current_item = None
            self.current_text = ''
            self.emitted = 0

    def next_item(self):
        self.item_counter += 1
        self.current_item = f'{self.secret}_item_{self.item_counter}'
        self.item_started_at = time.time()
        self.line_index = self.fake.line_cursor
        lines = self.fake.script
        self.current_text = lines[self.line_index % len(lines)]
        self.emitted = 0

    def on_commit(self):
        if self.fake.cross_talk:
            return  # 串音模式下由时钟统一定稿，见 pump_deltas
        if self.current_item is None:
            self.send({
                'type': 'error',
                'error': {
                    'code': 'input_audio_buffer_commit_empty',
                    'message': 'buffer is empty'
                }
            })
            return
        self.finish_item()

    def finish_item(self):
        item, text = self.current_item, self.current_text
        self.current_item = None
        # 同一句话可能被多个音源同时听到，只有第一个 commit 推进台词。
        self.fake.line_cursor = max(self.fake.line_cursor, self.line_index + 1)
        self.fake.commits.append((self.secret, item, text))
        self.send({'type': 'input_audio_buffer.committed', 'item_id': item})
        self.send({
            'type': 'conversation.item.input_audio_transcription.completed',
            'item_id': item,
            'content_index': 0,
            'transcript': text,
        })

    def pump_deltas(self):
        """听到声音就按脚本出字。"""
        heard_at = self.last_voice_at
        if self.fake.cross_talk:
            # 两个浏览器的假麦克风无法对齐时间。这里让所有音源“同时听到”同一句话，每句
            # 说 2.5 秒，真实的 VAD 提交在第一个场景里覆盖。
            heard_at = max((s.last_voice_at for s in self.fake.active_sessions()),
                           default=0.0)
            if self.current_item and time.time() - self.item_started_at >= 2.5:
                self.finish_item()
        voiced = time.time() - heard_at < 0.5
        if voiced and self.current_item is None:
            self.next_item()
        if self.current_item and self.emitted < len(self.current_text):
            piece = self.current_text[self.emitted:self.emitted + self.fake.delta_chars]
            self.emitted += len(piece)
            self.send({
                'type': 'conversation.item.input_audio_transcription.delta',
                'item_id': self.current_item,
                'content_index': 0,
                'delta': piece,
            })


class FakeOpenAI:
    """HTTP + WebRTC 的假服务。"""

    def __init__(self,
                 script,
                 translations=None,
                 translate_latency=0.15,
                 delta_chars=3):
        self.script = script
        self.translations = translations or {}
        self.translate_latency = translate_latency
        self.delta_chars = delta_chars
        self.sessions = {}
        self.secret_configs = []
        self.response_requests = []
        self.commits = []
        self.session_lifetime = 3000
        self.secret_counter = 0
        self.line_cursor = 0
        self.cross_talk = False
        self.lock = threading.Lock()
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        asyncio.run_coroutine_threadsafe(self._delta_ticker(), self.loop)
        self.app = self._build_app()

    # ---- 测试控制 ----

    def active_sessions(self):
        return [s for s in self.sessions.values() if not s.closed]

    def kill_session(self, secret):
        """模拟网络断开或服务端关闭。"""
        session = self.sessions[secret]
        asyncio.run_coroutine_threadsafe(session.pc.close(), self.loop).result(5)
        session.closed = True

    # ---- WebRTC ----

    async def _delta_ticker(self):
        while True:
            await asyncio.sleep(0.12)
            for session in list(self.sessions.values()):
                if not session.closed:
                    session.pump_deltas()

    async def _answer(self, session, offer_sdp):
        pc = RTCPeerConnection()
        session.pc = pc

        @pc.on('datachannel')
        def on_datachannel(channel):
            session.channel = channel

            @channel.on('message')
            def on_message(raw):
                session.on_message(raw)

            session.send({
                'type': 'session.created',
                'session': {
                    'id': session.secret,
                    'type': 'transcription',
                    'expires_at': int(session.expires_at),
                },
            })

        @pc.on('track')
        def on_track(track):
            asyncio.ensure_future(self._consume_audio(session, track))

        @pc.on('connectionstatechange')
        async def on_state():
            if pc.connectionState in ('failed', 'closed'):
                session.closed = True

        await pc.setRemoteDescription(RTCSessionDescription(sdp=offer_sdp,
                                                            type='offer'))
        await pc.setLocalDescription(await pc.createAnswer())
        return pc.localDescription.sdp

    async def _consume_audio(self, session, track):
        try:
            while True:
                frame = await track.recv()
                session.audio_frames += 1
                samples = frame.to_ndarray().astype(np.float32) / 32768.0
                if np.sqrt(np.mean(samples**2)) > 0.01:
                    session.last_voice_at = time.time()
        except Exception:  # pylint: disable=broad-exception-caught
            session.closed = True

    # ---- HTTP ----

    def _translate(self, instructions, text):
        target = 'English' if 'in English as it arrives' in instructions else 'Chinese'
        return self.translations.get(text.strip()) or f'⟦{target}⟧ {text.strip()}'

    def _build_app(self):
        app = Flask('fake-openai')

        @app.post('/v1/realtime/client_secrets')
        def client_secrets():
            with self.lock:
                self.secret_counter += 1
                secret = f'ek_{self.secret_counter}'
            config = request.get_json()['session']
            self.secret_configs.append(config)
            session = Session(self, secret, config)
            session.expires_at = time.time() + self.session_lifetime
            self.sessions[secret] = session
            return jsonify({'value': secret, 'expires_at': int(time.time()) + 600})

        @app.post('/v1/realtime/calls')
        def calls():
            secret = request.headers['Authorization'].split()[1]
            session = self.sessions[secret]
            answer = asyncio.run_coroutine_threadsafe(
                self._answer(session, request.get_data(as_text=True)),
                self.loop).result(20)
            return Response(answer, mimetype='application/sdp')

        @app.post('/v1/responses')
        def responses():
            body = request.get_json()
            self.response_requests.append(body)
            time.sleep(self.translate_latency)
            if body.get('stream'):
                return self._stream_translation(body)
            return self._json_response(body)

        return app

    def _stream_translation(self, body):
        fragment = body['input'].split('<new_fragment>')[1].split('</new_fragment>')[0]
        output = self._translate(body['instructions'], fragment)

        def events():
            step = max(len(output) // 4, 1)
            for start in range(0, len(output), step):
                payload = {
                    'type': 'response.output_text.delta',
                    'delta': output[start:start + step],
                    'item_id': 'm',
                    'output_index': 0,
                    'content_index': 0,
                    'sequence_number': start,
                    'logprobs': [],
                }
                yield f'event: {payload["type"]}\ndata: {json.dumps(payload)}\n\n'
                time.sleep(0.03)
            done = {
                'type': 'response.completed',
                'sequence_number': 9999,
                'response': None
            }
            yield f'event: response.completed\ndata: {json.dumps(done)}\n\n'

        return Response(events(), mimetype='text/event-stream')

    def _json_response(self, body):
        text = body['input'].split('<transcript>')[1].split('</transcript>')[0]
        if body['text']['format']['name'] == 'polished_caption':
            content = json.dumps({'text': text}, ensure_ascii=False)
        else:
            content = json.dumps(
                {
                    'lane_a': self.translations.get(text, text),
                    'lane_b': self.translations.get(text, text),
                },
                ensure_ascii=False)
        return jsonify({
            'id':
            'resp_1',
            'object':
            'response',
            'created_at':
            int(time.time()),
            'status':
            'completed',
            'model':
            body['model'],
            'output': [{
                'id':
                'm',
                'type':
                'message',
                'role':
                'assistant',
                'status':
                'completed',
                'content': [{
                    'type': 'output_text',
                    'text': content,
                    'annotations': []
                }],
            }],
            'parallel_tool_calls':
            False,
            'tool_choice':
            'auto',
            'tools': [],
        })
