/**
 * 轮次端点检测：把逐帧的语音概率变成“这一轮说完了”的判断。
 *
 * gpt-live-transcribe 不支持服务端 VAD，转写的轮次边界完全由客户端的 commit 决定。
 * 这里是纯状态机，不碰任何音频 API，Silero 和能量兜底都输出同样的概率帧。
 *
 * 事件：
 *   speech_start           开始说话
 *   commit {reason}        该提交了。reason=end 说完；soft/hard 独白太长，切一刀但人还在说
 *   discard                太短，多半是噪声（门响、敲桌）。提交它可能幻觉出一个词
 *   idle                   持续静音，可以清空服务端缓冲
 */
const DEFAULTS = {
    positive: 0.45,
    negative: 0.3,
    onsetMs: 64,
    minSpeechMs: 200,
    // 来回对话时希望尽快断句；过短又会把人说话时的自然停顿切开。
    endSilenceMs: 650,
    softMaxMs: 14000,
    softSilenceMs: 200,
    hardMaxMs: 28000,
    idleClearMs: 15000
};

export class TurnEndpointer {
    constructor(options = {}) {
        this.options = { ...DEFAULTS, ...options };
        this.reset();
    }

    reset() {
        this._active = false;
        this._onsetMs = 0;
        this._idleMs = 0;
        this._turnMs = 0;
        this._voicedMs = 0;
        this._silenceMs = 0;
    }

    get inSpeech() {
        return this._active;
    }

    /** 喂入一帧，返回本帧触发的事件列表。 */
    push(probability, frameMs) {
        return this._active
            ? this._pushActive(probability, frameMs)
            : this._pushIdle(probability, frameMs);
    }

    _pushIdle(probability, frameMs) {
        const { positive, onsetMs, idleClearMs } = this.options;
        if (probability >= positive) {
            this._onsetMs += frameMs;
            if (this._onsetMs >= onsetMs) {
                this._active = true;
                this._onsetMs = 0;
                this._idleMs = 0;
                this._turnMs = 0;
                this._voicedMs = 0;
                this._silenceMs = 0;
                return [{ type: 'speech_start' }];
            }
            return [];
        }
        this._onsetMs = 0;
        this._idleMs += frameMs;
        if (this._idleMs >= idleClearMs) {
            this._idleMs = 0;
            return [{ type: 'idle' }];
        }
        return [];
    }

    _pushActive(probability, frameMs) {
        const {
            positive, negative, minSpeechMs, endSilenceMs, softMaxMs, softSilenceMs, hardMaxMs
        } = this.options;
        this._turnMs += frameMs;
        // 滞回：进入语音要过 positive，退出要低于 negative，避免在阈值附近抖动。
        if (probability >= negative) {
            this._silenceMs = 0;
            if (probability >= positive) this._voicedMs += frameMs;
        } else {
            this._silenceMs += frameMs;
        }

        if (this._silenceMs >= endSilenceMs) {
            const enough = this._voicedMs >= minSpeechMs;
            this._active = false;
            this._idleMs = 0;
            return [enough ? { type: 'commit', reason: 'end' } : { type: 'discard' }];
        }
        if (this._turnMs >= softMaxMs && this._silenceMs >= softSilenceMs) {
            return this._split('soft');
        }
        if (this._turnMs >= hardMaxMs) {
            return this._split('hard');
        }
        return [];
    }

    _split(reason) {
        this._turnMs = 0;
        this._voicedMs = 0;
        return [{ type: 'commit', reason }];
    }
}

/**
 * 能量转概率：Silero 加载失败时的兜底。跟踪噪声底，按信噪比给出语音概率。
 * 固定阈值在会议室里不可靠——空调声可能一直高于它，远处的人声可能一直低于它。
 */
export class EnergyProbability {
    constructor({ floorRise = 0.002, floorFall = 0.1 } = {}) {
        this.floor = 0.002;
        this.floorRise = floorRise;
        this.floorFall = floorFall;
    }

    push(rms) {
        const level = Math.max(rms, 1e-5);
        const rate = level < this.floor ? this.floorFall : this.floorRise;
        this.floor += (level - this.floor) * rate;
        const snrDb = 20 * Math.log10(level / Math.max(this.floor, 1e-5));
        if (snrDb <= 6) return 0;
        if (snrDb >= 14) return 1;
        return (snrDb - 6) / 8;
    }
}
