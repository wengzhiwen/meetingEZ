/**
 * 一个音源的转写管线：WebRTC 连接 + VAD 断句 + 长会议不断流。
 *
 * RealtimeLink   一路 transcription session（一个 RTCPeerConnection + DataChannel）
 * SourcePipeline 管理 link 的整个生命周期，把转写事件交给 sink
 *
 * 会议可以开得比任何一条连接都久，所以这里的核心假设是“连接随时会没”：
 * - session 上限 60 分钟：到期前先建好新连接，在一轮说完的边界切过去（先通后断）。
 * - 网络抖动：disconnected 先等几秒，failed 才重连；重连不限次数，退避封顶 10 秒。
 * - 静默卡死：VAD 一直听到人说话、却长时间没有任何转写输出时，主动重建连接。
 * - VAD 听不到（人离麦太远）：只要转写还在出字，就以“出字停止”作为断句依据。
 */
import { TurnEndpointer } from './endpointer.js';

const DEFAULT_TIMINGS = {
    rotateLeadMs: 5 * 60 * 1000,
    fallbackMaxAgeMs: 50 * 60 * 1000,
    promoteTimeoutMs: 30 * 1000,
    standbyRetryMs: 30 * 1000,
    commitTimeoutMs: 8000,
    asrIdleCommitMs: 1500,
    stallMs: 25 * 1000,
    stallMaxMs: 120 * 1000,
    reconnectBaseMs: 500,
    reconnectMaxMs: 10 * 1000,
    drainMs: 4000,
    drainLinkMs: 8000,
    disconnectGraceMs: 4000,
    iceGatherMs: 2500,
    openTimeoutMs: 15 * 1000,
    tickMs: 200,
    heartbeatMs: 10 * 1000
};

const DELTA = 'conversation.item.input_audio_transcription.delta';
const COMPLETED = 'conversation.item.input_audio_transcription.completed';
const FAILED = 'conversation.item.input_audio_transcription.failed';
const COMMITTED = 'input_audio_buffer.committed';

function isBenignError(error) {
    const code = String(error?.code || '');
    const message = String(error?.message || '').toLowerCase();
    return code.includes('commit_empty')
        || code.includes('buffer_too_small')
        || message.includes('buffer too small')
        || message.includes('buffer is empty');
}

function isSessionEndedError(error) {
    const code = String(error?.code || '');
    return code.includes('session_expired') || code.includes('session_closed');
}

export class RealtimeLink {
    constructor({ stream, api, createPeer, onEvent, onDown, timings, clock }) {
        this.stream = stream;
        this.api = api;
        this.createPeer = createPeer;
        this.onEvent = onEvent;
        this.onDown = onDown;
        this.timings = timings;
        this.clock = clock;
        this.pc = null;
        this.dc = null;
        this.ready = false;
        this.closed = false;
        this.openedAt = 0;
        this.expiresAt = 0;
        this.preSeen = new Set();
        this.ignored = new Set();
        this.awaitingCommits = 0;
        this._downFired = false;
        this._graceTimer = null;
    }

    async open() {
        const secret = await this.api.getSecret();
        if (this.closed) throw new Error('连接已取消');

        const pc = this.createPeer();
        this.pc = pc;
        this.stream.getAudioTracks().forEach((track) => pc.addTrack(track, this.stream));
        const dc = pc.createDataChannel('oai-events');
        this.dc = dc;
        dc.onmessage = (event) => this._onMessage(event);
        dc.onclose = () => this._down('datachannel_closed');
        pc.onconnectionstatechange = () => this._onConnectionState();

        const opened = this._waitForOpen(dc);
        const offer = await pc.createOffer();
        await pc.setLocalDescription(offer);
        await this._waitForIceGathering(pc);
        const answer = await this.api.exchangeSdp(
            secret.clientSecret, pc.localDescription?.sdp || offer.sdp);
        if (this.closed) throw new Error('连接已取消');
        await pc.setRemoteDescription({ type: 'answer', sdp: answer });
        await opened;
        this.openedAt = this.clock();
        this.ready = true;
    }

    _waitForOpen(dc) {
        if (dc.readyState === 'open') return Promise.resolve();
        return new Promise((resolve, reject) => {
            const timer = setTimeout(
                () => reject(new Error('等待 DataChannel 超时')), this.timings.openTimeoutMs);
            dc.onopen = () => {
                clearTimeout(timer);
                resolve();
            };
        });
    }

    _waitForIceGathering(pc) {
        if (pc.iceGatheringState === 'complete') return Promise.resolve();
        return new Promise((resolve) => {
            const finish = () => {
                clearTimeout(timer);
                pc.removeEventListener?.('icegatheringstatechange', onChange);
                resolve();
            };
            const onChange = () => {
                if (pc.iceGatheringState === 'complete') finish();
            };
            // 拿不到全部候选也继续：host/srflx 候选通常早就够用了。
            const timer = setTimeout(finish, this.timings.iceGatherMs);
            pc.addEventListener?.('icegatheringstatechange', onChange);
        });
    }

    _onConnectionState() {
        const state = this.pc?.connectionState;
        if (state === 'failed' || state === 'closed') {
            this._down(`pc_${state}`);
        } else if (state === 'disconnected') {
            // disconnected 经常自愈，给它一点时间。
            clearTimeout(this._graceTimer);
            this._graceTimer = setTimeout(() => {
                if (this.pc?.connectionState === 'disconnected') {
                    this._down('pc_disconnected');
                }
            }, this.timings.disconnectGraceMs);
        } else {
            clearTimeout(this._graceTimer);
        }
    }

    _onMessage(message) {
        let event;
        try {
            event = JSON.parse(message.data);
        } catch (error) {
            return;
        }
        if (event.type === 'session.created' || event.type === 'session.updated') {
            const expires = event.session?.expires_at;
            if (expires) this.expiresAt = expires * 1000;
        }
        this.onEvent(this, event);
    }

    _down(reason) {
        if (this.closed || this._downFired) return;
        this._downFired = true;
        this.ready = false;
        this.onDown(this, reason);
    }

    send(payload) {
        if (!this.dc || this.dc.readyState !== 'open') return false;
        this.dc.send(JSON.stringify(payload));
        return true;
    }

    /** 停止向这条连接送音频。DataChannel 不受影响，已提交的内容还能收到。 */
    stopAudio() {
        try {
            this.pc?.getSenders?.().forEach((sender) => {
                void sender.replaceTrack?.(null);
            });
        } catch (error) {
            console.warn('停止送音频失败', error);
        }
    }

    close() {
        this.closed = true;
        this.ready = false;
        clearTimeout(this._graceTimer);
        if (this.dc) {
            this.dc.onmessage = null;
            this.dc.onclose = null;
            this.dc.onopen = null;
            try { this.dc.close(); } catch (error) { /* 已关闭 */ }
        }
        if (this.pc) {
            this.pc.onconnectionstatechange = null;
            // 音轨属于音源，不能跟着连接一起停。
            try { this.pc.close(); } catch (error) { /* 已关闭 */ }
        }
    }
}

export class SourcePipeline {
    /**
     * @param {Object} deps
     * @param {MediaStream} deps.stream
     * @param {{getSecret: Function, exchangeSdp: Function}} deps.api
     * @param {{partial, final, drop, speech, status, heartbeat}} deps.sink
     * @param {Function} deps.createPeer  () => RTCPeerConnection
     * @param {Function} deps.startVad    (onFrame) => Promise<{engine, stop}>
     */
    constructor({ stream, api, sink, createPeer, startVad, timings, endpointer, clock, onLevel }) {
        this.stream = stream;
        this.api = api;
        this.sink = sink;
        this.createPeer = createPeer;
        this.startVad = startVad;
        this.timings = { ...DEFAULT_TIMINGS, ...timings };
        this.clock = clock || (() => Date.now());
        this.onLevel = onLevel || null;
        this.endpointer = new TurnEndpointer(endpointer);

        this.link = null;
        this.standby = null;
        this.draining = new Set();
        this.vad = null;
        this.vadEngine = null;
        this.items = new Map();
        this.aliases = new Map();
        this.stopped = false;
        this.reconnecting = false;
        this.preparingStandby = false;
        this.standbyReadyAt = 0;
        this.nextStandbyAttemptAt = 0;
        this.lastDeltaAt = 0;
        this.speechSince = 0;
        this.stallMs = this.timings.stallMs;
        this.lastHeartbeatAt = 0;
        this.lastTickAt = 0;
        this._ticker = null;
    }

    async start() {
        this.sink.status('connecting');
        this.link = await this._openLink();
        this.sink.status('listening', this.vadEngine || '');
        this._ticker = setInterval(() => this._tick(), this.timings.tickMs);
        try {
            this.vad = await this.startVad((probability, rms, frameMs) => {
                this._onFrame(probability, rms, frameMs);
            });
            this.vadEngine = this.vad.engine;
            this.sink.status('listening', this.vadEngine);
        } catch (error) {
            // 没有 VAD 还能靠“出字停止”断句，只是慢一点。
            console.warn('VAD 启动失败，改用转写输出判断断句', error);
            this.sink.status('listening', 'no-vad');
        }
    }

    async stop() {
        if (this.stopped) return;
        this.stopped = true;
        clearInterval(this._ticker);
        if (this.vad) await this.vad.stop();
        if (this.standby) {
            this.standby.close();
            this.standby = null;
        }
        if (this.link?.ready && (this.endpointer.inSpeech || this._openItem())) {
            this._commit('stop');
        }
        await this._waitForOutstanding(this.timings.drainMs);
        this._finalizeAll();
        this.link?.close();
        this.link = null;
        this.draining.forEach((link) => link.close());
        this.draining.clear();
        this.sink.speech(false);
        this.sink.status('stopped');
    }

    _waitForOutstanding(timeoutMs) {
        const deadline = this.clock() + timeoutMs;
        return new Promise((resolve) => {
            const poll = () => {
                if (!this._hasOutstanding() || this.clock() >= deadline) {
                    resolve();
                    return;
                }
                setTimeout(poll, 50);
            };
            poll();
        });
    }

    _hasOutstanding() {
        for (const item of this.items.values()) {
            if (!item.finalSent && (item.text || item.committedAt)) return true;
        }
        return false;
    }

    async _openLink() {
        const link = new RealtimeLink({
            stream: this.stream,
            api: this.api,
            createPeer: this.createPeer,
            onEvent: (origin, event) => this._onEvent(origin, event),
            onDown: (origin, reason) => this._onDown(origin, reason),
            timings: this.timings,
            clock: this.clock
        });
        try {
            await link.open();
        } catch (error) {
            link.close();
            throw error;
        }
        return link;
    }

    // ---- 音频帧 ----

    _onFrame(probability, rms, frameMs) {
        if (this.onLevel) this.onLevel(rms, probability);
        // 页面在后台时定时器被限到 1 秒一次，音频帧不受影响。
        if (this.clock() - this.lastTickAt >= this.timings.tickMs) this._tick();
        const events = this.endpointer.push(probability, frameMs);
        for (const event of events) {
            if (event.type === 'speech_start') {
                this.speechSince = this.clock();
                this.sink.speech(true);
            } else if (event.type === 'commit') {
                this._commit(event.reason);
                if (event.reason === 'end') this._speechEnded();
            } else if (event.type === 'discard') {
                // VAD 觉得太短，但转写已经出字，那就是真话（“好”“嗯”）。
                if (this._openItem()) this._commit('short');
                else this.link?.send({ type: 'input_audio_buffer.clear' });
                this._speechEnded();
            } else if (event.type === 'idle') {
                if (!this._openItem()) this.link?.send({ type: 'input_audio_buffer.clear' });
            }
        }
    }

    _speechEnded() {
        this.speechSince = 0;
        this.sink.speech(false);
    }

    // ---- 转写事件 ----

    _onEvent(link, event) {
        if (link === this.standby) {
            // 备用连接已经在收音，但还没轮到它：记下这些 item，切换后忽略。
            if (event.type === DELTA && event.item_id) link.preSeen.add(event.item_id);
            return;
        }
        if (this.draining.has(link) && !this._drainAccepts(link, event)) return;
        switch (event.type) {
            case DELTA:
                this._onDelta(link, event);
                break;
            case COMMITTED:
                this._onCommitted(link, event);
                break;
            case COMPLETED:
                this._onCompleted(link, event);
                break;
            case FAILED:
                console.warn('转写失败', event.error);
                this._finish(this._resolve(event.item_id));
                break;
            case 'error':
                this._onServerError(link, event.error || event);
                break;
            default:
                break;
        }
    }

    /**
     * 正在排空的旧连接只用来收尾切换前的内容。切换之后的话由新连接负责，这里再出字
     * 就重复了（音频已经停了，但还有在路上的）。
     */
    _drainAccepts(link, event) {
        if (!event.item_id) return true;
        if (this.items.has(this._resolve(event.item_id))) return true;
        return event.type === COMMITTED && link.awaitingCommits > 0;
    }

    _resolve(itemId) {
        return this.aliases.get(itemId) || itemId;
    }

    _item(itemId, link) {
        let item = this.items.get(itemId);
        if (!item) {
            item = {
                id: itemId,
                link,
                text: '',
                lastDeltaAt: 0,
                commitRequestedAt: 0,
                committedAt: 0,
                finalSent: false
            };
            this.items.set(itemId, item);
        }
        return item;
    }

    _openItem() {
        for (const item of this.items.values()) {
            if (!item.finalSent && !item.commitRequestedAt && !item.committedAt && item.text) {
                return item;
            }
        }
        return null;
    }

    _onDelta(link, event) {
        const itemId = this._resolve(event.item_id);
        if (!itemId || link.ignored.has(itemId) || !event.delta) return;
        const item = this._item(itemId, link);
        if (item.finalSent) return;
        const now = this.clock();
        item.text += event.delta;
        item.lastDeltaAt = now;
        this.lastDeltaAt = now;
        this.stallMs = this.timings.stallMs;
        this.sink.partial(itemId, item.text);
    }

    _onCommitted(link, event) {
        let itemId = event.item_id;
        link.awaitingCommits = Math.max(0, link.awaitingCommits - 1);
        if (!itemId || link.ignored.has(itemId)) return;
        // 协议没有承诺 delta 与 committed 的 item_id 一定相同。不同的话，把它接到正在
        // 出字的那段上，否则同一句话会变成两行。
        if (!this.items.has(itemId)) {
            const open = this._oldestCommitPending(link);
            if (open) {
                this.aliases.set(itemId, open.id);
                itemId = open.id;
            }
        }
        const item = this._item(itemId, link);
        item.committedAt = this.clock();
    }

    _oldestCommitPending(link) {
        for (const item of this.items.values()) {
            if (item.link === link && !item.finalSent && !item.committedAt && item.text) {
                return item;
            }
        }
        return null;
    }

    _onCompleted(link, event) {
        if (!event.item_id || link.ignored.has(event.item_id)) return;
        const item = this._item(this._resolve(event.item_id), link);
        if (item.finalSent) return;
        item.finalSent = true;
        // completed 是权威文本；delta 只是预览。
        this.sink.final(item.id, event.transcript ?? item.text);
        this._forget(item);
    }

    _finish(itemId) {
        const item = this.items.get(itemId);
        if (!item || item.finalSent) return;
        item.finalSent = true;
        this.sink.final(item.id, item.text);
        this._forget(item);
    }

    _forget(item) {
        // 留一小段时间，防止迟到的事件把它当成新 item。
        setTimeout(() => {
            this.items.delete(item.id);
            for (const [alias, target] of this.aliases) {
                if (target === item.id) this.aliases.delete(alias);
            }
        }, 30 * 1000);
    }

    _onServerError(link, error) {
        if (isBenignError(error)) return;
        console.warn('Realtime 错误', error);
        if (isSessionEndedError(error)) {
            link._down('session_expired');
            return;
        }
        this.sink.status('listening', String(error?.message || '').slice(0, 120));
    }

    // ---- 提交 ----

    _commit(reason) {
        const link = this.link;
        if (!link?.ready) return;
        if (!link.send({ type: 'input_audio_buffer.commit' })) return;
        link.awaitingCommits += 1;
        const open = this._openItem();
        if (open) open.commitRequestedAt = this.clock();
        console.debug('commit', reason);
        if (this.standby?.ready) this._promote();
    }

    // ---- 定时检查 ----

    _tick() {
        if (this.stopped) return;
        const now = this.clock();
        this.lastTickAt = now;

        const open = this._openItem();
        if (open && !this.endpointer.inSpeech
                && now - open.lastDeltaAt >= this.timings.asrIdleCommitMs) {
            this._commit('asr_idle');
        }

        for (const item of this.items.values()) {
            const since = item.committedAt || item.commitRequestedAt;
            if (!item.finalSent && since && now - since >= this.timings.commitTimeoutMs) {
                console.warn('等待转写定稿超时，用现有文本定稿', item.id);
                this._finish(item.id);
            }
        }

        this._tickRotation(now);
        this._tickStall(now);

        if (now - this.lastHeartbeatAt >= this.timings.heartbeatMs) {
            this.lastHeartbeatAt = now;
            this.sink.heartbeat();
        }
    }

    _rotateDue(now) {
        const link = this.link;
        if (!link?.ready) return false;
        const byExpiry = link.expiresAt && link.expiresAt - now <= this.timings.rotateLeadMs;
        const byAge = now - link.openedAt >= this.timings.fallbackMaxAgeMs;
        return byExpiry || byAge;
    }

    _tickRotation(now) {
        if (this.standby?.ready) {
            const quiet = !this.endpointer.inSpeech && !this._openItem();
            const overdue = now - this.standbyReadyAt >= this.timings.promoteTimeoutMs;
            if (quiet) {
                this._promote();
            } else if (overdue) {
                // 有人一直在说，等不到自然边界了。在这里切一刀好过撞上 session 上限。
                this._commit('rotate');
            }
            return;
        }
        if (!this.standby && !this.preparingStandby && !this.reconnecting
                && now >= this.nextStandbyAttemptAt && this._rotateDue(now)) {
            void this._prepareStandby();
        }
    }

    async _prepareStandby() {
        this.preparingStandby = true;
        try {
            const link = await this._openLink();
            if (this.stopped) {
                link.close();
                return;
            }
            this.standby = link;
            this.standbyReadyAt = this.clock();
        } catch (error) {
            console.warn('备用连接建立失败，稍后重试', error);
            this.nextStandbyAttemptAt = this.clock() + this.timings.standbyRetryMs;
        } finally {
            this.preparingStandby = false;
        }
    }

    _promote() {
        const next = this.standby;
        const old = this.link;
        this.standby = null;
        // 切换前新连接已经听到的内容，旧连接也听到了。清掉，否则最后一句会重复。
        next.send({ type: 'input_audio_buffer.clear' });
        next.ignored = new Set(next.preSeen);
        this.link = next;
        if (old) {
            old.stopAudio();
            this.draining.add(old);
            setTimeout(() => {
                this.draining.delete(old);
                old.close();
            }, this.timings.drainLinkMs);
        }
    }

    _tickStall(now) {
        const link = this.link;
        if (!link?.ready || !this.endpointer.inSpeech || !this.speechSince) return;
        const silentFor = now - Math.max(this.lastDeltaAt, this.speechSince, link.openedAt);
        if (silentFor < this.stallMs) return;
        console.warn('持续有人说话但没有转写输出，重建连接');
        // 也可能只是音乐或噪声。退避，避免在这种情况下不停重连。
        this.stallMs = Math.min(this.stallMs * 2, this.timings.stallMaxMs);
        this.speechSince = now;
        link._down('stalled');
    }

    // ---- 断线 ----

    _onDown(link, reason) {
        console.warn('连接断开', reason);
        if (this.stopped) return;
        if (link === this.standby) {
            this.standby = null;
            link.close();
            this.nextStandbyAttemptAt = this.clock() + this.timings.standbyRetryMs;
            return;
        }
        if (this.draining.has(link)) {
            this.draining.delete(link);
            link.close();
            this._finalizeLink(link);
            return;
        }
        if (link !== this.link) return;

        this.link = null;
        link.close();
        // 这条连接上还没定稿的内容再也等不到 completed 了。
        this._finalizeLink(link);
        if (this.standby?.ready) {
            const next = this.standby;
            this.standby = null;
            next.send({ type: 'input_audio_buffer.clear' });
            next.ignored = new Set(next.preSeen);
            this.link = next;
            return;
        }
        void this._reconnect();
    }

    _finalizeLink(link) {
        for (const item of this.items.values()) {
            if (item.link === link && !item.finalSent) this._finish(item.id);
        }
    }

    _finalizeAll() {
        for (const item of this.items.values()) {
            if (!item.finalSent) this._finish(item.id);
        }
    }

    async _reconnect() {
        if (this.reconnecting) return;
        this.reconnecting = true;
        let attempt = 0;
        while (!this.stopped && !this.link) {
            attempt += 1;
            this.sink.status('reconnecting', `第 ${attempt} 次`);
            try {
                const link = await this._openLink();
                if (this.stopped) {
                    link.close();
                    break;
                }
                this.link = link;
                this.sink.status('listening', this.vadEngine || '');
            } catch (error) {
                console.warn('重连失败', error);
                if (error?.fatal) {
                    this.sink.status('error', String(error.message || '').slice(0, 160));
                    break;
                }
                const delay = Math.min(
                    this.timings.reconnectBaseMs * 2 ** (attempt - 1),
                    this.timings.reconnectMaxMs);
                await new Promise((resolve) => setTimeout(resolve, delay));
            }
        }
        this.reconnecting = false;
    }
}
