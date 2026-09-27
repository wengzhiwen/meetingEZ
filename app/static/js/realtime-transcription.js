/**
 * Realtime Transcription - OpenAI Realtime API WebRTC 客户端
 *
 * 基于最佳实践：
 * - 使用 WebRTC（浏览器推荐方式）连接 OpenAI Realtime API
 * - transcription-only session（不需要模型回答）
 * - 后端签发短期 client secret（不暴露 API key）
 * - gpt-live-transcribe 使用 delay 控制 transcript delta 延迟
 * - gpt-live-transcribe 支持 prompt（录音场景）/ keywords（术语、人名）/ languages（语言提示）
 * - 按 item_id 管理 live/final 状态
 */
console.log('realtime-transcription.js loaded, build: 20260926a');

const REALTIME_STATUS = {
    IDLE: 'idle',
    CONNECTING: 'connecting',
    LISTENING: 'listening',
    RECONNECTING: 'reconnecting',
    ERROR: 'error'
};

function inferRealtimeErrorCode(error) {
    const name = error?.name || '';
    const message = String(error?.message || error?.error?.message || error || '').toLowerCase();
    if (name === 'NotAllowedError') {
        return message.includes('secure') || message.includes('https') ? 'insecure_context' : 'permission_denied';
    }
    if (['NotFoundError', 'NotReadableError', 'OverconstrainedError'].includes(name)) {
        return 'device_unavailable';
    }
    if (name === 'NotSupportedError' || message.includes('rtcpeerconnection') || message.includes('mediadevices')) {
        return 'unsupported_browser';
    }
    if (message.includes('client secret') || message.includes('401') || message.includes('403')) {
        return 'auth_error';
    }
    if (message.includes('sdp') || message.includes('realtime/calls') || message.includes('failed to fetch')) {
        return 'network_error';
    }
    if (message.includes('超时') || message.includes('timed out') || message.includes('timeout')) {
        return 'timeout';
    }
    return 'unknown';
}

function normalizeRealtimeError(error) {
    const rawMessage = error?.message || error?.error?.message || String(error || '未知 Realtime 错误');
    return {
        code: error?.code || inferRealtimeErrorCode(error),
        message: rawMessage,
        cause: error
    };
}

class RealtimeTranscription {
    constructor(options = {}) {
        this.pc = null; // RTCPeerConnection
        this.dc = null; // RTCDataChannel
        this.localStream = null;
        this.isConnected = false;
        this.isConnecting = false;
        this.reconnectAttempts = 0;
        this.maxReconnectAttempts = 3;
        this.reconnectDelay = 2000;
        this._intentionalClose = false;
        this._reconnectTimer = null;
        this.status = REALTIME_STATUS.IDLE;
        this.lastError = null;
        this._turnCounter = 0;
        this._statsTimer = null;
        this._vadContext = null;
        this._vadAnalyser = null;
        this._vadTimer = null;
        this._vadSpeechActive = false;
        this._vadSpeechStartedAt = 0;
        this._vadSilenceStartedAt = 0;
        this._flushWaiters = [];
        // commit 请求与服务端 committed 事件按发送顺序对齐，用于
        // 精确等待会议停止时创建的那个 item，而不是任意旧 item。
        this._pendingCommitRequests = [];

        // 配置。model 由后端 TRANSCRIPTION_MODEL 决定，前端不再硬编码模型名。
        // keywords / prompt / languages 只在 gpt-live-transcribe 上生效，后端按模型能力过滤。
        this.options = {
            language: options.language || null,
            languages: options.languages || null,
            prompt: options.prompt || '',
            keywords: options.keywords || null,

            // 事件回调
            onTranscriptDelta: options.onTranscriptDelta || null,
            onTranscriptComplete: options.onTranscriptComplete || null,
            onSpeechStarted: options.onSpeechStarted || null,
            onSpeechStopped: options.onSpeechStopped || null,
            onError: options.onError || null,
            onConnected: options.onConnected || null,
            onDisconnected: options.onDisconnected || null,
            onStatusChange: options.onStatusChange || null
        };

        // gpt-live-transcribe 不支持 server_vad。浏览器侧用轻量能量 VAD 判断
        // turn 结束，并通过 DataChannel 发送 input_audio_buffer.commit。
        this.vad = {
            threshold: Number(options.vadThreshold) || 0.018,
            silenceMs: Number(options.vadSilenceMs) || 850,
            minSpeechMs: Number(options.vadMinSpeechMs) || 250,
            intervalMs: 50
        };

        // 按 item_id 管理的转写条目
        // { [item_id]: { live: string, final: string|null, timestamp: number, order: number|null } }
        this.items = {};
        this.metrics = {};
    }

    _setStatus(status, detail = {}) {
        if (this.status === status && !detail.force) {
            return;
        }
        this.status = status;
        if (this.options.onStatusChange) {
            this.options.onStatusChange({ status, ...detail });
        }
    }

    _emitError(error) {
        const normalized = normalizeRealtimeError(error);
        this.lastError = normalized;
        this._setStatus(REALTIME_STATUS.ERROR, { error: normalized, force: true });
        if (this.options.onError) {
            this.options.onError(normalized);
        }
    }

    /**
     * 使用 WebRTC 建立连接
     * @param {MediaStream} mediaStream - 已获取的音频流
     */
    async connect(mediaStream) {
        if (this.isConnected || this.isConnecting) {
            console.log('Realtime: 已连接或正在连接中');
            return;
        }

        this._intentionalClose = false;
        this.localStream = mediaStream;
        this._clearReconnectTimer();
        this._cleanup(true);
        this.isConnecting = true;
        this._setStatus(REALTIME_STATUS.CONNECTING, { attempt: this.reconnectAttempts + 1 });

        try {
            // 1. 从后端获取 ephemeral client secret（API Key 由后端环境变量提供）
            console.log('Realtime: 正在获取 client secret...');
            const sessionResp = await fetch('/api/realtime-session', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    language: this.options.language,
                    languages: this.options.languages,
                    prompt: this.options.prompt,
                    keywords: this.options.keywords
                })
            });

            if (sessionResp.status === 401) {
                window.location.href = '/login';
                throw { code: 'auth_error', message: '登录已失效，请重新登录' };
            }
            if (!sessionResp.ok) {
                const errText = await sessionResp.text();
                throw new Error(`获取 client secret 失败: ${sessionResp.status} ${errText}`);
            }

            const sessionData = await sessionResp.json();
            const clientSecret = sessionData.clientSecret;
            if (!clientSecret) {
                throw new Error('后端未返回有效的 client secret');
            }
            console.log('Realtime [perf] client secret ready', {
                expiresAt: sessionData.expiresAt || null
            });

            // 2. 创建 RTCPeerConnection
            this.pc = new RTCPeerConnection();

            // DEBUG: 监听连接状态变化
            this.pc.onconnectionstatechange = () => {
                console.log('Realtime [PC] connectionState:', this.pc.connectionState);
                if (!this._intentionalClose && ['failed', 'disconnected', 'closed'].includes(this.pc.connectionState)) {
                    const wasConnected = this.isConnected;
                    this.isConnected = false;
                    this.isConnecting = false;
                    this._cleanup(true);
                    if (wasConnected) {
                        this._attemptReconnect();
                    }
                }
            };
            this.pc.oniceconnectionstatechange = () => {
                console.log('Realtime [PC] iceConnectionState:', this.pc.iceConnectionState);
            };
            this.pc.ontrack = (event) => {
                console.log('Realtime [PC] ontrack:', event.track.kind, event.track.readyState);
            };

            // 3. 添加音频轨道
            this.localStream = mediaStream;
            const audioTracks = mediaStream.getAudioTracks();
            console.log('Realtime: 音频轨道数:', audioTracks.length, audioTracks.map(t => ({
                label: t.label, readyState: t.readyState, enabled: t.enabled,
                settings: t.getSettings ? t.getSettings() : {}
            })));
            audioTracks.forEach(track => {
                this.pc.addTrack(track, mediaStream);
            });

            // 4. 创建 data channel 接收转写事件
            this.dc = this.pc.createDataChannel('oai-events');
            this._setupDataChannel();

            // 5. 创建 offer
            const offer = await this.pc.createOffer();
            await this.pc.setLocalDescription(offer);
            await this._waitForIceGatheringComplete();

            // 6. 发送 offer 到 OpenAI，获取 answer
            const sdpResp = await fetch(
                '/api/realtime-call',
                {
                    method: 'POST',
                    headers: {
                        'X-OpenAI-Client-Secret': clientSecret,
                        'Content-Type': 'application/sdp'
                    },
                    body: this.pc.localDescription?.sdp || offer.sdp
                }
            );

            if (!sdpResp.ok) {
                const errText = await sdpResp.text();
                throw new Error(`WebRTC SDP 交换失败: ${sdpResp.status} ${errText}`);
            }

            const answerSdp = await sdpResp.text();
            console.log('Realtime: SDP answer 长度:', answerSdp.length);
            await this.pc.setRemoteDescription({
                type: 'answer',
                sdp: answerSdp
            });
            await this._waitForDataChannelOpen();

            console.log('Realtime: WebRTC 连接已就绪');
            this._startOutboundAudioStats();
            this._startClientVad();
        } catch (error) {
            console.error('Realtime: 连接失败', error);
            this.isConnecting = false;
            this._cleanup(true);
            this._emitError(error);
            throw normalizeRealtimeError(error);
        }
    }

    /**
     * 设置 DataChannel 事件处理
     */
    _setupDataChannel() {
        this.dc.onopen = () => {
            console.log('Realtime: DataChannel 已打开');
            this.isConnected = true;
            this.isConnecting = false;
            this.reconnectAttempts = 0;
            this._setStatus(REALTIME_STATUS.LISTENING);

            if (this.options.onConnected) {
                this.options.onConnected();
            }
        };

        this.dc.onclose = () => {
            console.log('Realtime: DataChannel 已关闭');
            const wasConnected = this.isConnected;
            this.isConnected = false;
            this.isConnecting = false;

            if (this.options.onDisconnected) {
                this.options.onDisconnected();
            }

            if (wasConnected && !this._intentionalClose) {
                this._cleanup(true);
                this._attemptReconnect();
            }
        };

        this.dc.onerror = (event) => {
            console.error('Realtime: DataChannel 错误', event);
            this._emitError(new Error('Realtime DataChannel 发生错误'));
        };

        this.dc.onmessage = (event) => {
            this._handleMessage(event);
        };
    }

    /**
     * 处理来自 DataChannel 的消息
     */
    _handleMessage(event) {
        try {
            const data = JSON.parse(event.data);
            const type = data.type;

            // delta 事件高频，只打印状态和完成事件，避免长会议刷屏。
            if (type !== 'conversation.item.input_audio_transcription.delta') {
                console.log('Realtime [recv]:', type, data);
            }

            switch (type) {
                case 'session.created':
                case 'transcription_session.created':
                    console.log('Realtime: Session 创建成功', JSON.stringify(data.session, null, 2));
                    break;

                case 'transcription_session.updated':
                    console.log('Realtime: Session 更新成功', JSON.stringify(data.session, null, 2));
                    break;

                case 'session.updated':
                    console.log('Realtime: Session 更新成功');
                    break;

                case 'input_audio_buffer.speech_started':
                    if (data.item_id && !this.metrics[data.item_id]) {
                        this.metrics[data.item_id] = {};
                    }
                    if (data.item_id) {
                        this.metrics[data.item_id].speechStartedAt = performance.now();
                        if (!this.items[data.item_id]) {
                            this.items[data.item_id] = { live: '', final: null, timestamp: Date.now(), order: null };
                        }
                    }
                    if (this.options.onSpeechStarted) {
                        this.options.onSpeechStarted(data.item_id);
                    }
                    break;

                case 'input_audio_buffer.committed': {
                    const itemId = data.item_id;
                    const commitRequest = this._pendingCommitRequests.shift();
                    if (commitRequest?.waiter) {
                        commitRequest.waiter.itemId = itemId || null;
                    }
                    if (itemId) {
                        if (!this.items[itemId]) {
                            this.items[itemId] = { live: '', final: null, timestamp: Date.now(), order: null };
                        }
                        this.items[itemId].previousItemId = data.previous_item_id || null;
                        this.items[itemId].order = this.items[itemId].order ?? this._turnCounter++;
                    }
                    break;
                }

                case 'input_audio_buffer.speech_stopped':
                    if (this.options.onSpeechStopped) {
                        this.options.onSpeechStopped(data.item_id);
                    }
                    break;

                case 'conversation.item.input_audio_transcription.delta': {
                    const itemId = data.item_id;
                    const delta = data.delta || '';
                    if (!this.items[itemId]) {
                        this.items[itemId] = { live: '', final: null, timestamp: Date.now(), order: this._turnCounter++ };
                    }
                    this.items[itemId].live += delta;
                    if (!this.metrics[itemId]) {
                        this.metrics[itemId] = {};
                    }
                    if (!this.metrics[itemId].firstDeltaAt) {
                        this.metrics[itemId].firstDeltaAt = performance.now();
                        console.log('Realtime [perf] first delta', {
                            itemId,
                            msFromSpeechStart: this.metrics[itemId].speechStartedAt
                                ? Math.round(this.metrics[itemId].firstDeltaAt - this.metrics[itemId].speechStartedAt)
                                : null
                        });
                    }

                    if (this.options.onTranscriptDelta) {
                        this.options.onTranscriptDelta(delta, itemId, this.items[itemId].live, this.items[itemId]);
                    }
                    break;
                }

                case 'conversation.item.input_audio_transcription.completed': {
                    const itemId = data.item_id;
                    const transcript = data.transcript || '';
                    if (!this.items[itemId]) {
                        this.items[itemId] = { live: '', final: null, timestamp: Date.now(), order: this._turnCounter++ };
                    }
                    this.items[itemId].final = transcript;
                    if (!this.metrics[itemId]) {
                        this.metrics[itemId] = {};
                    }
                    this.metrics[itemId].completedAt = performance.now();
                    console.log('Realtime [perf] transcript completed', {
                        itemId,
                        chars: transcript.length,
                        msFromSpeechStart: this.metrics[itemId].speechStartedAt
                            ? Math.round(this.metrics[itemId].completedAt - this.metrics[itemId].speechStartedAt)
                            : null,
                        msFromFirstDelta: this.metrics[itemId].firstDeltaAt
                            ? Math.round(this.metrics[itemId].completedAt - this.metrics[itemId].firstDeltaAt)
                            : null,
                        detectedLanguages: data.languages || []
                    });

                    if (this.options.onTranscriptComplete) {
                        this.options.onTranscriptComplete(transcript, itemId, this.items[itemId]);
                    }
                    this._resolveFlushWaiter(itemId);
                    break;
                }

                case 'error':
                    console.error('Realtime: API 错误', data.error);
                    this._emitError(data.error || data);
                    break;

                default:
                    break;
            }
        } catch (error) {
            console.error('Realtime: 解析消息失败', error);
        }
    }

    /**
     * 断开连接
     */
    disconnect() {
        this._intentionalClose = true;
        this._clearReconnectTimer();
        this._cleanup(false);
        this._setStatus(REALTIME_STATUS.IDLE);
        console.log('Realtime: 已断开连接');
    }

    /**
     * 清理资源（不释放外部传入的 mediaStream）
     */
    _cleanup(preserveStream = false) {
        this._stopClientVad();
        if (this.dc) {
            this.dc.onopen = null;
            this.dc.onclose = null;
            this.dc.onmessage = null;
            this.dc.onerror = null;
            try { this.dc.close(); } catch (e) {}
            this.dc = null;
        }
        if (this.pc) {
            this.pc.onconnectionstatechange = null;
            this.pc.oniceconnectionstatechange = null;
            this.pc.ontrack = null;
            try { this.pc.getSenders().forEach(sender => this.pc.removeTrack(sender)); } catch (e) {}
            try { this.pc.close(); } catch (e) {}
            this.pc = null;
        }
        if (this._statsTimer) {
            clearInterval(this._statsTimer);
            this._statsTimer = null;
        }
        this.isConnected = false;
        this.isConnecting = false;
        this._pendingCommitRequests = [];
        if (!preserveStream) {
            this.localStream = null;
        }
        this._resolveFlushWaiters();
    }

    _sendEvent(payload) {
        if (!this.dc || this.dc.readyState !== 'open') return false;
        this.dc.send(JSON.stringify(payload));
        return true;
    }

    _commitAudioTurn(reason = 'client_vad', waiter = null) {
        if (!this._vadSpeechActive) return false;
        const sent = this._sendEvent({ type: 'input_audio_buffer.commit' });
        if (sent) {
            this._pendingCommitRequests.push({ reason, waiter });
            console.log('Realtime: committed audio turn', { reason });
        }
        this._vadSpeechActive = false;
        this._vadSpeechStartedAt = 0;
        this._vadSilenceStartedAt = 0;
        return sent;
    }

    _startClientVad() {
        this._stopClientVad();
        if (!this.localStream || !this.localStream.getAudioTracks().length) return;
        try {
            const AudioContextClass = window.AudioContext || window.webkitAudioContext;
            this._vadContext = new AudioContextClass();
            if (this._vadContext.state === 'suspended') {
                void this._vadContext.resume();
            }
            const source = this._vadContext.createMediaStreamSource(this.localStream);
            this._vadAnalyser = this._vadContext.createAnalyser();
            this._vadAnalyser.fftSize = 1024;
            source.connect(this._vadAnalyser);
            const samples = new Uint8Array(this._vadAnalyser.fftSize);

            this._vadTimer = setInterval(() => {
                if (!this._vadAnalyser || !this.isConnected) return;
                this._vadAnalyser.getByteTimeDomainData(samples);
                let sumSquares = 0;
                for (const sample of samples) {
                    const normalized = (sample - 128) / 128;
                    sumSquares += normalized * normalized;
                }
                const rms = Math.sqrt(sumSquares / samples.length);
                const now = performance.now();
                if (rms >= this.vad.threshold) {
                    if (!this._vadSpeechActive) {
                        this._vadSpeechActive = true;
                        this._vadSpeechStartedAt = now;
                        if (this.options.onSpeechStarted) this.options.onSpeechStarted(null);
                    }
                    this._vadSilenceStartedAt = 0;
                    return;
                }
                if (!this._vadSpeechActive) return;
                if (!this._vadSilenceStartedAt) this._vadSilenceStartedAt = now;
                const speechMs = now - this._vadSpeechStartedAt;
                const silenceMs = now - this._vadSilenceStartedAt;
                if (speechMs >= this.vad.minSpeechMs && silenceMs >= this.vad.silenceMs) {
                    if (this.options.onSpeechStopped) this.options.onSpeechStopped(null);
                    this._commitAudioTurn('client_vad');
                }
            }, this.vad.intervalMs);
        } catch (error) {
            console.warn('Realtime: 客户端 VAD 初始化失败', error);
        }
    }

    _stopClientVad() {
        if (this._vadTimer) {
            clearInterval(this._vadTimer);
            this._vadTimer = null;
        }
        if (this._vadContext) {
            try { this._vadContext.close(); } catch (error) {}
            this._vadContext = null;
        }
        this._vadAnalyser = null;
        this._vadSpeechActive = false;
        this._vadSpeechStartedAt = 0;
        this._vadSilenceStartedAt = 0;
    }

    _resolveFlushWaiters() {
        const waiters = this._flushWaiters.splice(0);
        waiters.forEach(waiter => waiter.finish());
    }

    _resolveFlushWaiter(itemId) {
        if (!itemId) return;
        const waiter = this._flushWaiters.find(candidate => candidate.itemId === itemId);
        if (waiter) waiter.finish();
    }

    async flushAndWait(timeoutMs = 5000) {
        if (!this._vadSpeechActive || !this.dc || this.dc.readyState !== 'open') return;
        await new Promise((resolve) => {
            let settled = false;
            const waiter = { itemId: null, finish: null };
            const finish = () => {
                if (settled) return;
                settled = true;
                clearTimeout(timer);
                this._flushWaiters = this._flushWaiters.filter(candidate => candidate !== waiter);
                resolve();
            };
            waiter.finish = finish;
            const timer = setTimeout(finish, timeoutMs);
            this._flushWaiters.push(waiter);
            if (!this._commitAudioTurn('meeting_stop', waiter)) {
                finish();
                return;
            }
            // 停止按钮后不再创建新 turn，只等待刚刚 commit 的 item。
            this._stopClientVad();
        });
    }

    /**
     * 尝试重连
     */
    _attemptReconnect() {
        if (this.reconnectAttempts >= this.maxReconnectAttempts) {
            console.log('Realtime: 达到最大重连次数');
            this._emitError(new Error('Realtime 连接已断开，自动重连次数已用尽'));
            return;
        }

        this.reconnectAttempts++;
        const delay = this.reconnectDelay * Math.pow(2, this.reconnectAttempts - 1);

        console.log(`Realtime: ${delay}ms 后重连 (${this.reconnectAttempts}/${this.maxReconnectAttempts})`);
        this._setStatus(REALTIME_STATUS.RECONNECTING, {
            attempt: this.reconnectAttempts,
            maxAttempts: this.maxReconnectAttempts,
            delay
        });

        this._reconnectTimer = setTimeout(async () => {
            if (!this.isConnected && !this._intentionalClose && this.localStream) {
                try {
                    await this.connect(this.localStream);
                } catch (err) {
                    console.error('Realtime: 重连失败', err);
                    if (this.reconnectAttempts < this.maxReconnectAttempts) {
                        this._attemptReconnect();
                    }
                }
            }
        }, delay);
    }

    _clearReconnectTimer() {
        if (this._reconnectTimer) {
            clearTimeout(this._reconnectTimer);
            this._reconnectTimer = null;
        }
    }

    async _waitForIceGatheringComplete() {
        if (!this.pc || this.pc.iceGatheringState === 'complete') {
            return;
        }

        await new Promise((resolve) => {
            const handleStateChange = () => {
                if (!this.pc || this.pc.iceGatheringState === 'complete') {
                    if (this.pc) {
                        this.pc.removeEventListener('icegatheringstatechange', handleStateChange);
                    }
                    resolve();
                }
            };

            this.pc.addEventListener('icegatheringstatechange', handleStateChange);
            setTimeout(() => {
                if (this.pc) {
                    this.pc.removeEventListener('icegatheringstatechange', handleStateChange);
                }
                resolve();
            }, 5000);
        });
    }

    _startOutboundAudioStats() {
        if (!this.pc || this._statsTimer) return;
        let lastPacketsSent = 0;
        let lastBytesSent = 0;
        let sampleCount = 0;
        const MAX_SAMPLES = 10; // 采集约 30s 的启动数据后停止，避免长时间会议持续轮询
        this._statsTimer = setInterval(async () => {
            if (!this.pc || this.pc.connectionState === 'closed') return;
            try {
                const stats = await this.pc.getStats();
                stats.forEach(report => {
                    if (report.type === 'outbound-rtp' && report.kind === 'audio') {
                        const packetsDelta = report.packetsSent - lastPacketsSent;
                        const bytesDelta = report.bytesSent - lastBytesSent;
                        lastPacketsSent = report.packetsSent;
                        lastBytesSent = report.bytesSent;
                        console.log('Realtime [stats] outbound audio', {
                            packetsSent: report.packetsSent,
                            bytesSent: report.bytesSent,
                            packetsDelta,
                            bytesDelta
                        });
                    }
                });
            } catch (error) {
                console.warn('Realtime [stats] getStats failed:', error);
            }
            sampleCount++;
            if (sampleCount >= MAX_SAMPLES) {
                clearInterval(this._statsTimer);
                this._statsTimer = null;
            }
        }, 3000);
    }

    async _waitForDataChannelOpen(timeoutMs = 10000) {
        if (!this.dc) {
            throw new Error('DataChannel 未创建');
        }
        if (this.dc.readyState === 'open') {
            return;
        }

        await new Promise((resolve, reject) => {
            const onOpen = () => {
                cleanup();
                resolve();
            };
            const onClose = () => {
                cleanup();
                reject(new Error('DataChannel 在就绪前关闭'));
            };
            const timer = setTimeout(() => {
                cleanup();
                reject(new Error('等待 DataChannel 就绪超时'));
            }, timeoutMs);
            const cleanup = () => {
                clearTimeout(timer);
                if (this.dc) {
                    this.dc.removeEventListener('open', onOpen);
                    this.dc.removeEventListener('close', onClose);
                }
            };

            this.dc.addEventListener('open', onOpen);
            this.dc.addEventListener('close', onClose);
        });
    }

    /**
     * 获取所有已完成的转写文本（按时间排序）
     */
    getFinalTranscripts() {
        return Object.entries(this.items)
            .filter(([, item]) => item.final !== null)
            .sort(([, a], [, b]) => (a.order ?? a.timestamp) - (b.order ?? b.timestamp))
            .map(([itemId, item]) => ({
                itemId,
                text: item.final,
                timestamp: item.timestamp,
                order: item.order,
                confidence: null
            }));
    }

    /**
     * 清空已管理的 items
     */
    clearItems() {
        this.items = {};
    }
}

if (typeof module !== 'undefined' && module.exports) {
    module.exports = RealtimeTranscription;
}

if (typeof window !== 'undefined') {
    window.RealtimeTranscription = RealtimeTranscription;
}
