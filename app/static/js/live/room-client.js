/**
 * 房间接口：REST、SSE 推送，以及把转写事件批量上报给服务端。
 */

class ApiError extends Error {
    constructor(message, status) {
        super(message);
        this.status = status;
        // 这些错误重试也没用：key 失效、房间不存在或已结束。
        this.fatal = [401, 403, 404, 409].includes(status);
    }
}

async function readError(response) {
    const text = await response.text();
    try {
        return JSON.parse(text).error || text;
    } catch (error) {
        return text || `HTTP ${response.status}`;
    }
}

/** 登录失效时重试没有意义：回登录页，登录后回到这场会议。 */
function returnToLogin() {
    const next = location.pathname + location.search;
    location.assign(`/login?next=${encodeURIComponent(next)}`);
}

async function ensureOk(response) {
    if (response.ok) return response;
    if (response.status === 401) returnToLogin();
    throw new ApiError(await readError(response), response.status);
}

const RESUBSCRIBE_MIN_MS = 2000;
const RESUBSCRIBE_MAX_MS = 30000;

export class RoomClient {
    constructor(roomId, key = '') {
        this.roomId = roomId;
        this.key = key;
        this.base = `/api/live/rooms/${encodeURIComponent(roomId)}`;
        this._stream = null;
        this._resubscribeTimer = null;
        this._resubscribeDelayMs = RESUBSCRIBE_MIN_MS;
    }

    _headers(extra = {}) {
        return this.key ? { 'X-Live-Key': this.key, ...extra } : extra;
    }

    async _json(path, { method = 'POST', body = null, keepalive = false } = {}) {
        const response = await fetch(`${this.base}${path}`, {
            method,
            keepalive,
            headers: this._headers(body ? { 'Content-Type': 'application/json' } : {}),
            body: body ? JSON.stringify(body) : undefined
        });
        await ensureOk(response);
        return response.json();
    }

    snapshot() {
        return this._json('', { method: 'GET' });
    }

    addSource(payload) {
        return this._json('/sources', { body: payload });
    }

    removeSource(sourceId, { keepalive = false } = {}) {
        return this._json(`/sources/${encodeURIComponent(sourceId)}`, {
            method: 'DELETE',
            keepalive
        });
    }

    getSecret(sourceId) {
        return this._json(`/sources/${encodeURIComponent(sourceId)}/secret`);
    }

    async exchangeSdp(clientSecret, sdp) {
        const response = await fetch(`${this.base}/sdp`, {
            method: 'POST',
            headers: this._headers({
                'Content-Type': 'application/sdp',
                'X-OpenAI-Client-Secret': clientSecret
            }),
            body: sdp
        });
        await ensureOk(response);
        return response.text();
    }

    sendEvents(sourceId, events) {
        return this._json(`/sources/${encodeURIComponent(sourceId)}/events`, {
            body: { events }
        });
    }

    end() {
        return this._json('/end');
    }

    /**
     * 订阅推送。since 是快照的版本号：从那之后开始推，快照和推送之间不会漏事件。
     * 网络中断时 EventSource 自带 Last-Event-ID 续传，优先于 since。
     * 服务器回非 200（登录失效、代理的 502、观看人数已满）时它会直接放弃，要自己重连。
     */
    subscribe(since, onUpdate, onConnection) {
        this.unsubscribe();
        const stream = new EventSource(`${this.base}/stream?since=${since}`);
        this._stream = stream;
        stream.onopen = () => {
            this._resubscribeDelayMs = RESUBSCRIBE_MIN_MS;
            onConnection?.(true);
        };
        stream.onerror = () => {
            onConnection?.(false);
            if (stream.readyState === EventSource.CLOSED && this._stream === stream) {
                this._resubscribe(onUpdate, onConnection);
            }
        };
        stream.onmessage = (event) => {
            try {
                onUpdate(JSON.parse(event.data));
            } catch (error) {
                console.warn('无法解析推送', error);
            }
        };
    }

    _resubscribe(onUpdate, onConnection) {
        const delay = this._resubscribeDelayMs;
        this._resubscribeDelayMs = Math.min(delay * 2, RESUBSCRIBE_MAX_MS);
        this._resubscribeTimer = setTimeout(async () => {
            try {
                // 放弃的连接没有续传位置，先取快照再从它的版本号接上。
                const snapshot = await this.snapshot();
                onUpdate(snapshot);
                this.subscribe(snapshot.rev, onUpdate, onConnection);
            } catch (error) {
                if (!error?.fatal) this._resubscribe(onUpdate, onConnection);
            }
        }, delay);
    }

    unsubscribe() {
        clearTimeout(this._resubscribeTimer);
        this._resubscribeTimer = null;
        this._stream?.close();
        this._stream = null;
    }
}

/**
 * 把一个音源的转写事件批量发给服务端。
 *
 * - 同一 item 的 partial 只保留最新一条：文本是全量快照，丢中间版本没有影响。
 * - 同一时间只有一个请求在途，保证到达顺序。
 * - 发送失败就退避重试，final 不能丢；队列上限防止长时间断网撑爆内存。
 * - 每个事件带上 ago（产生后过了多久）和 age（这一轮开始后过了多久）。服务端用它们
 *   还原实际时间，判断两个音源是否“同时”听到一句话时，不受批量和网络延迟的影响。
 * - 页面在后台时 Chrome 把定时器限到 1 秒一次，而音频帧不受影响，所以调用方可以用
 *   poke() 代替定时器驱动发送。开着会议软件、把这个标签页切到后台是很常见的用法。
 */
export class EventBatcher {
    constructor(send, {
        intervalMs = 200, maxQueue = 2000, onFatal = null, clock = () => performance.now()
    } = {}) {
        this.send = send;
        this.intervalMs = intervalMs;
        this.maxQueue = maxQueue;
        this.onFatal = onFatal;
        this.clock = clock;
        this.queue = [];
        this.timer = null;
        this.inFlight = false;
        this.failures = 0;
        this.dead = false;
        this.retryAt = 0;
        this.lastSentAt = 0;
        this.itemStartedAt = new Map();
        this._idleWaiters = [];
    }

    push(event) {
        if (this.dead) return;
        const now = this.clock();
        const stamped = { ...event, _at: now };
        if (event.item && !this.itemStartedAt.has(event.item)) {
            this.itemStartedAt.set(event.item, now);
        }
        if (event.t === 'partial') {
            const last = this.queue[this.queue.length - 1];
            if (last && last.t === 'partial' && last.item === event.item) {
                this.queue[this.queue.length - 1] = stamped;
                this._schedule(this.intervalMs);
                return;
            }
        }
        this.queue.push(stamped);
        if (this.queue.length > this.maxQueue) {
            // 优先丢 partial：final 还会带上完整文本。
            const index = this.queue.findIndex((item) => item.t === 'partial');
            this.queue.splice(index >= 0 ? index : 0, 1);
        }
        if (event.t === 'partial') {
            this._schedule(this.intervalMs);
        } else if (now >= this.retryAt) {
            // final 和语音状态要尽快送达，不等节流，也不经过会被限流的定时器。
            void this._flush();
        } else {
            this._schedule(this.retryAt - now);
        }
    }

    /** 外部时钟（音频帧）驱动：到时间了就发。 */
    poke() {
        if (this.inFlight || this.dead || !this.queue.length) return;
        const now = this.clock();
        if (now >= this.retryAt && now - this.lastSentAt >= this.intervalMs) void this._flush();
    }

    _schedule(delay) {
        if (this.timer || this.inFlight) return;
        this.timer = setTimeout(() => {
            this.timer = null;
            void this._flush();
        }, delay);
    }

    _prepare(batch) {
        const now = this.clock();
        return batch.map(({ _at, ...event }) => {
            const output = { ...event, ago: Math.round(now - _at) };
            if (event.item && this.itemStartedAt.has(event.item)) {
                output.age = Math.round(now - this.itemStartedAt.get(event.item));
            }
            if (event.t === 'final' || event.t === 'drop') {
                this.itemStartedAt.delete(event.item);
            }
            return output;
        });
    }

    async _flush() {
        if (this.inFlight || !this.queue.length || this.dead) {
            this._notifyIdle();
            return;
        }
        if (this.timer) {
            clearTimeout(this.timer);
            this.timer = null;
        }
        this.inFlight = true;
        this.lastSentAt = this.clock();
        const batch = this.queue.splice(0, 100);
        try {
            await this.send(this._prepare(batch));
            this.failures = 0;
            this.retryAt = 0;
        } catch (error) {
            if (error?.fatal) {
                this.dead = true;
                this.queue = [];
                this.onFatal?.(error);
            } else {
                this.queue = batch.concat(this.queue);
                this.failures += 1;
                this.retryAt = this.clock() + Math.min(250 * 2 ** this.failures, 5000);
            }
        }
        this.inFlight = false;
        if (this.queue.length && !this.dead) {
            this._schedule(Math.max(this.retryAt - this.clock(), this.intervalMs));
        } else {
            this._notifyIdle();
        }
    }

    _notifyIdle() {
        if (this.queue.length || this.inFlight) return;
        this._idleWaiters.splice(0).forEach((resolve) => resolve());
    }

    /** 等队列发完（最多 timeoutMs），用于停止音源时。 */
    drain(timeoutMs = 3000) {
        if (!this.queue.length && !this.inFlight) return Promise.resolve();
        void this._flush();
        return new Promise((resolve) => {
            const timer = setTimeout(resolve, timeoutMs);
            this._idleWaiters.push(() => {
                clearTimeout(timer);
                resolve();
            });
        });
    }
}
