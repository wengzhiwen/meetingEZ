// 实时字幕前端纯逻辑测试：node tests/test_live_client.mjs
import assert from 'node:assert/strict';
import { EnergyProbability, TurnEndpointer } from '../app/static/js/live/endpointer.js';
import { EventBatcher, RoomClient } from '../app/static/js/live/room-client.js';
import { RealtimeLink, SourcePipeline } from '../app/static/js/live/transcriber.js';

const FRAME = 32;
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function feed(endpointer, probability, ms) {
    const events = [];
    for (let elapsed = 0; elapsed < ms; elapsed += FRAME) {
        events.push(...endpointer.push(probability, FRAME));
    }
    return events;
}

/** 假的浏览器环境：EventSource、fetch、location。 */
function fakeBrowser(respond) {
    const streams = [];
    const navigations = [];
    class FakeEventSource {
        static CLOSED = 2;
        constructor(url) {
            this.url = url;
            this.readyState = 1;
            streams.push(this);
        }
        close() {
            this.readyState = FakeEventSource.CLOSED;
        }
    }
    globalThis.EventSource = FakeEventSource;
    globalThis.location = {
        pathname: '/live/r1',
        search: '',
        assign: (url) => navigations.push(url)
    };
    globalThis.fetch = async () => respond();
    const client = new RoomClient('r1');
    client._resubscribeDelayMs = 1;
    return { client, streams, navigations };
}

const jsonResponse = (status, body) => ({
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
    text: async () => JSON.stringify(body)
});

const tests = {
    subscribeLeavesNetworkDropsToTheBrowser() {
        const { client, streams } = fakeBrowser(() => jsonResponse(200, { rev: 1 }));
        const connection = [];
        client.subscribe(0, () => {}, (connected) => connection.push(connected));
        streams[0].readyState = 0;
        streams[0].onerror();
        assert.deepEqual(connection, [false]);
        client.unsubscribe();
        assert.equal(streams.length, 1);
    },

    async subscribeRecoversWhenServerRefusesTheStream() {
        const { client, streams } = fakeBrowser(() => jsonResponse(200, { rev: 7 }));
        const updates = [];
        client.subscribe(3, (payload) => updates.push(payload.rev), null);
        streams[0].readyState = EventSource.CLOSED;
        streams[0].onerror();
        await sleep(30);
        assert.equal(streams.length, 2);
        assert.match(streams[1].url, /since=7$/);
        assert.deepEqual(updates, [7]);
        client.unsubscribe();
    },

    async subscribeKeepsRetryingThroughTemporaryFailures() {
        let calls = 0;
        const { client, streams } = fakeBrowser(() => {
            calls += 1;
            return calls < 3 ? jsonResponse(502, {}) : jsonResponse(200, { rev: 9 });
        });
        client.subscribe(0, () => {}, null);
        streams[0].readyState = EventSource.CLOSED;
        streams[0].onerror();
        await sleep(60);
        assert.equal(calls, 3);
        assert.equal(streams.length, 2);
        client.unsubscribe();
    },

    async subscribeStopsAtTheLoginPageWhenLoggedOut() {
        const { client, streams, navigations } = fakeBrowser(
            () => jsonResponse(401, { error: 'Unauthorized' }));
        client.subscribe(0, () => {}, null);
        streams[0].readyState = EventSource.CLOSED;
        streams[0].onerror();
        await sleep(30);
        assert.deepEqual(navigations, ['/login?next=%2Flive%2Fr1']);
        assert.equal(streams.length, 1);
    },

    async sendingEventsAfterLogoutGoesToTheLoginPage() {
        const { client, navigations } = fakeBrowser(
            () => jsonResponse(401, { error: 'Unauthorized' }));
        await assert.rejects(client.sendEvents('s1', []), (error) => error.fatal === true);
        assert.deepEqual(navigations, ['/login?next=%2Flive%2Fr1']);
    },

    async unsubscribeCancelsPendingRecovery() {
        const { client, streams } = fakeBrowser(() => jsonResponse(200, { rev: 1 }));
        client._resubscribeDelayMs = 20;
        client.subscribe(0, () => {}, null);
        streams[0].readyState = EventSource.CLOSED;
        streams[0].onerror();
        client.unsubscribe();
        await sleep(50);
        assert.equal(streams.length, 1);
    },

    endpointerNormalTurn() {
        const ep = new TurnEndpointer();
        assert.deepEqual(feed(ep, 0.0, 300), []);
        assert.deepEqual(feed(ep, 0.9, 100), [{ type: 'speech_start' }]);
        assert.equal(ep.inSpeech, true);
        assert.deepEqual(feed(ep, 0.9, 1000), []);
        assert.deepEqual(feed(ep, 0.1, 700), [{ type: 'commit', reason: 'end' }]);
        assert.equal(ep.inSpeech, false);
    },

    endpointerToleratesNaturalPauses() {
        const ep = new TurnEndpointer();
        feed(ep, 0.9, 500);
        assert.deepEqual(feed(ep, 0.1, 400), []);
        assert.deepEqual(feed(ep, 0.9, 500), []);
        assert.equal(ep.inSpeech, true);
    },

    endpointerHysteresisKeepsTurnOpen() {
        const ep = new TurnEndpointer();
        feed(ep, 0.9, 500);
        // 高于 negative、低于 positive：不算静音。
        assert.deepEqual(feed(ep, 0.35, 2000), []);
        assert.equal(ep.inSpeech, true);
    },

    endpointerDiscardsDoorSlam() {
        const ep = new TurnEndpointer();
        const events = [...feed(ep, 0.9, 96), ...feed(ep, 0.0, 700)];
        assert.deepEqual(events.map((event) => event.type), ['speech_start', 'discard']);
    },

    endpointerIgnoresClickBelowOnset() {
        const ep = new TurnEndpointer();
        assert.deepEqual(ep.push(0.9, FRAME), []);
        assert.deepEqual(ep.push(0.0, FRAME), []);
        assert.equal(ep.inSpeech, false);
    },

    endpointerSplitsMonologueAtPause() {
        const ep = new TurnEndpointer();
        feed(ep, 0.9, 15000);
        const events = feed(ep, 0.1, 250);
        assert.deepEqual(events, [{ type: 'commit', reason: 'soft' }]);
        assert.equal(ep.inSpeech, true, '切分后这一轮还在继续');
    },

    endpointerForcesSplitWithoutPause() {
        const ep = new TurnEndpointer();
        const events = feed(ep, 0.9, 29000);
        assert.ok(events.some((event) => event.reason === 'hard'));
    },

    endpointerReportsIdle() {
        const ep = new TurnEndpointer({ idleClearMs: 1000 });
        assert.deepEqual(feed(ep, 0, 1100), [{ type: 'idle' }]);
    },

    energyTracksNoiseFloor() {
        const energy = new EnergyProbability();
        for (let index = 0; index < 2000; index += 1) energy.push(0.01);
        assert.ok(energy.push(0.01) < 0.3, '恒定噪声应被视为背景');
        assert.ok(energy.push(0.08) > 0.8, '明显高于噪声底的是语音');
    },

    async batcherCoalescesPartials() {
        const sent = [];
        const batcher = new EventBatcher(async (events) => { sent.push(events); }, { intervalMs: 5 });
        batcher.push({ t: 'partial', item: 'a', text: '1' });
        batcher.push({ t: 'partial', item: 'a', text: '12' });
        batcher.push({ t: 'partial', item: 'a', text: '123' });
        await batcher.drain();
        const [event] = sent.flat();
        assert.equal(sent.flat().length, 1);
        assert.equal(event.text, '123');
    },

    async batcherKeepsOrderAcrossItems() {
        const sent = [];
        const batcher = new EventBatcher(async (events) => { sent.push(...events); }, { intervalMs: 5 });
        batcher.push({ t: 'partial', item: 'a', text: '1' });
        batcher.push({ t: 'final', item: 'a', text: '1!' });
        batcher.push({ t: 'partial', item: 'b', text: '2' });
        await batcher.drain();
        assert.deepEqual(sent.map((event) => event.t + event.item), ['partiala', 'finala', 'partialb']);
    },

    async batcherReportsEventAgeFromTheFirstPartial() {
        let now = 1000;
        const sent = [];
        const batcher = new EventBatcher(async (events) => { sent.push(...events); }, {
            intervalMs: 100, clock: () => now
        });
        batcher.push({ t: 'partial', item: 'a', text: '1' });
        now += 300;
        batcher.push({ t: 'partial', item: 'a', text: '12' });
        now += 200;
        batcher.poke();
        assert.equal(sent[0].age, 500, '这一轮开始后过了多久');
        assert.equal(sent[0].ago, 200, '这条快照产生后过了多久');
        now += 100;
        batcher.push({ t: 'final', item: 'a', text: '12!' });
        await batcher.drain();
        assert.equal(sent[1].age, 600);
        batcher.push({ t: 'partial', item: 'a', text: '新的' });
        assert.equal(batcher.itemStartedAt.get('a'), now, '定稿后计时重新开始');
    },

    async batcherFinalDoesNotWaitForATimer() {
        // 后台标签页的定时器被限到 1 秒一次，final 不能等它。
        const sent = [];
        const batcher = new EventBatcher(async (events) => { sent.push(...events); }, {
            intervalMs: 100000
        });
        batcher.push({ t: 'final', item: 'a', text: 'x' });
        assert.equal(sent.length, 1);
        await batcher.drain();
    },

    async batcherPokeRespectsIntervalAndBackoff() {
        let now = 0;
        let calls = 0;
        const batcher = new EventBatcher(async () => {
            calls += 1;
            throw new Error('network');
        }, { intervalMs: 200, clock: () => now });
        batcher.push({ t: 'partial', item: 'a', text: '1' });
        now = 100;
        batcher.poke();
        assert.equal(calls, 0, '还没到间隔');
        now = 300;
        batcher.poke();
        assert.equal(calls, 1);
        await sleep(0);
        now = 310;
        batcher.poke();
        assert.equal(calls, 1, '失败后要退避');
        clearTimeout(batcher.timer);
        batcher.dead = true;
    },

    async batcherRetriesTransientFailures() {
        const sent = [];
        let failures = 2;
        const batcher = new EventBatcher(async (events) => {
            if (failures > 0) {
                failures -= 1;
                throw new Error('network');
            }
            sent.push(...events);
        }, { intervalMs: 1 });
        batcher.push({ t: 'final', item: 'a', text: 'x' });
        for (let index = 0; index < 100 && !sent.length; index += 1) await sleep(20);
        assert.equal(sent.length, 1, 'final 不能丢');
    },

    async batcherStopsOnFatal() {
        let fatal = null;
        const batcher = new EventBatcher(async () => {
            const error = new Error('gone');
            error.fatal = true;
            throw error;
        }, { intervalMs: 1, onFatal: (error) => { fatal = error; } });
        batcher.push({ t: 'final', item: 'a', text: 'x' });
        await sleep(30);
        assert.equal(fatal?.message, 'gone');
        assert.equal(batcher.dead, true);
    }
};

// ---- 假 WebRTC ----

class FakeChannel {
    constructor() {
        this.readyState = 'connecting';
        this.sent = [];
    }

    send(data) {
        this.sent.push(JSON.parse(data));
    }

    close() {
        this.readyState = 'closed';
    }

    open() {
        this.readyState = 'open';
        this.onopen?.();
    }

    emit(event) {
        this.onmessage?.({ data: JSON.stringify(event) });
    }

    drop() {
        this.readyState = 'closed';
        this.onclose?.();
    }
}

class FakePeer {
    static instances = [];

    constructor() {
        FakePeer.instances.push(this);
        this.iceGatheringState = 'complete';
        this.connectionState = 'connected';
        this.tracks = [];
        this.channel = new FakeChannel();
        this.closed = false;
    }

    addTrack(track) {
        this.tracks.push(track);
    }

    getSenders() {
        return [{ replaceTrack: async (track) => { this.sendingAudio = Boolean(track); } }];
    }

    createDataChannel() {
        return this.channel;
    }

    async createOffer() {
        return { sdp: 'offer' };
    }

    async setLocalDescription(description) {
        this.localDescription = description;
    }

    async setRemoteDescription() {
        this.channel.open();
    }

    close() {
        this.closed = true;
    }
}

function makeSink() {
    const log = { partial: [], final: [], speech: [], status: [], drop: [] };
    return {
        log,
        partial: (item, text) => log.partial.push([item, text]),
        final: (item, text) => log.final.push([item, text]),
        drop: (item) => log.drop.push(item),
        speech: (on) => log.speech.push(on),
        status: (state, detail) => log.status.push([state, detail]),
        heartbeat: () => {}
    };
}

async function makePipeline({ timings = {}, api = {}, withVad = true } = {}) {
    FakePeer.instances = [];
    const sink = makeSink();
    let frame = null;
    const pipeline = new SourcePipeline({
        stream: { getAudioTracks: () => [{ id: 'track' }] },
        api: {
            getSecret: async () => ({ clientSecret: 'ek' }),
            exchangeSdp: async () => 'answer',
            ...api
        },
        sink,
        createPeer: () => new FakePeer(),
        startVad: async (onFrame) => {
            frame = onFrame;
            if (!withVad) throw new Error('no vad');
            return { engine: 'fake', stop: async () => {} };
        },
        timings: { tickMs: 5, commitTimeoutMs: 80, asrIdleCommitMs: 40, drainMs: 100, ...timings }
    });
    await pipeline.start();
    const channel = () => pipeline.link.dc;
    const speak = (ms) => {
        for (let elapsed = 0; elapsed < ms; elapsed += FRAME) frame(0.9, 0.1, FRAME);
    };
    const quiet = (ms) => {
        for (let elapsed = 0; elapsed < ms; elapsed += FRAME) frame(0.0, 0.0, FRAME);
    };
    return { pipeline, sink, channel, speak, quiet };
}

const DELTA = 'conversation.item.input_audio_transcription.delta';
const COMPLETED = 'conversation.item.input_audio_transcription.completed';
const COMMITTED = 'input_audio_buffer.committed';
const types = (channel) => channel.sent.map((event) => event.type);

Object.assign(tests, {
    async pipelineCommitsAtEndOfSpeech() {
        const { pipeline, sink, channel, speak, quiet } = await makePipeline();
        speak(500);
        channel().emit({ type: DELTA, item_id: 'i1', delta: '你好' });
        channel().emit({ type: DELTA, item_id: 'i1', delta: '世界' });
        quiet(700);
        assert.deepEqual(types(channel()), ['input_audio_buffer.commit']);
        assert.deepEqual(sink.log.partial.at(-1), ['i1', '你好世界']);
        assert.deepEqual(sink.log.speech, [true, false]);
        channel().emit({ type: COMMITTED, item_id: 'i1' });
        channel().emit({ type: COMPLETED, item_id: 'i1', transcript: '你好，世界。' });
        assert.deepEqual(sink.log.final, [['i1', '你好，世界。']]);
        await pipeline.stop();
    },

    async pipelineOutOfOrderCompletionsKeyedByItem() {
        const { pipeline, sink, channel } = await makePipeline();
        channel().emit({ type: DELTA, item_id: 'a', delta: 'A' });
        channel().emit({ type: COMMITTED, item_id: 'a' });
        channel().emit({ type: DELTA, item_id: 'b', delta: 'B' });
        channel().emit({ type: COMMITTED, item_id: 'b' });
        channel().emit({ type: COMPLETED, item_id: 'b', transcript: 'B.' });
        channel().emit({ type: COMPLETED, item_id: 'a', transcript: 'A.' });
        assert.deepEqual(sink.log.final, [['b', 'B.'], ['a', 'A.']]);
        await pipeline.stop();
    },

    async pipelineDiscardsNoiseButKeepsRealShortWords() {
        const { pipeline, channel, speak, quiet } = await makePipeline();
        speak(96);
        quiet(700);
        assert.deepEqual(types(channel()), ['input_audio_buffer.clear']);
        channel().sent.length = 0;
        speak(96);
        channel().emit({ type: DELTA, item_id: 'i1', delta: '好' });
        quiet(700);
        assert.deepEqual(types(channel()), ['input_audio_buffer.commit']);
        await pipeline.stop();
    },

    async pipelineCommitsOnAsrIdleWhenVadHearsNothing() {
        // 人离麦太远，VAD 没触发，但转写在出字：不能永远不断句。
        const { pipeline, channel } = await makePipeline();
        channel().emit({ type: DELTA, item_id: 'i1', delta: '很小声的话' });
        await sleep(80);
        assert.deepEqual(types(channel()), ['input_audio_buffer.commit']);
        await pipeline.stop();
    },

    async pipelineWorksWithoutVad() {
        const { pipeline, sink, channel } = await makePipeline({ withVad: false });
        assert.deepEqual(sink.log.status.at(-1), ['listening', 'no-vad']);
        channel().emit({ type: DELTA, item_id: 'i1', delta: '还能用' });
        await sleep(80);
        assert.deepEqual(types(channel()), ['input_audio_buffer.commit']);
        await pipeline.stop();
    },

    async pipelineFinalizesWhenCompletionNeverArrives() {
        const { pipeline, sink, channel } = await makePipeline();
        channel().emit({ type: DELTA, item_id: 'i1', delta: '等不到定稿' });
        channel().emit({ type: COMMITTED, item_id: 'i1' });
        await sleep(150);
        assert.deepEqual(sink.log.final, [['i1', '等不到定稿']]);
        await pipeline.stop();
    },

    async pipelineJoinsMismatchedItemIds() {
        // 如果 committed 的 item_id 和 delta 的不同，也不能变成两行。
        const { pipeline, sink, channel } = await makePipeline();
        channel().emit({ type: DELTA, item_id: 'live', delta: '同一句话' });
        channel().emit({ type: COMMITTED, item_id: 'committed' });
        channel().emit({ type: COMPLETED, item_id: 'committed', transcript: '同一句话。' });
        assert.deepEqual(sink.log.final, [['live', '同一句话。']]);
        await pipeline.stop();
    },

    async pipelineIgnoresEmptyBufferCommitError() {
        const { pipeline, sink, channel } = await makePipeline();
        const before = sink.log.status.length;
        channel().emit({ type: 'error', error: { code: 'input_audio_buffer_commit_empty', message: 'x' } });
        assert.equal(sink.log.status.length, before);
        await pipeline.stop();
    },

    async pipelineReconnectsForeverAndFinalizesInterrupted() {
        let failures = 3;
        const { pipeline, sink, channel } = await makePipeline({
            timings: { reconnectBaseMs: 1, reconnectMaxMs: 5 },
            api: {
                getSecret: async () => {
                    if (FakePeer.instances.length >= 1 && failures > 0) {
                        failures -= 1;
                        throw new Error('network');
                    }
                    return { clientSecret: 'ek' };
                }
            }
        });
        channel().emit({ type: DELTA, item_id: 'i1', delta: '说到一半' });
        channel().drop();
        assert.deepEqual(sink.log.final, [['i1', '说到一半']], '断线前的内容不能丢');
        for (let index = 0; index < 100 && !pipeline.link; index += 1) await sleep(5);
        assert.ok(pipeline.link?.ready, '应当重连成功');
        assert.deepEqual(sink.log.status.at(-1)[0], 'listening');
        assert.ok(sink.log.status.some(([state]) => state === 'reconnecting'));
        await pipeline.stop();
    },

    async pipelineStopsRetryingOnFatal() {
        let allow = true;
        const { pipeline, sink, channel } = await makePipeline({
            timings: { reconnectBaseMs: 1 },
            api: {
                getSecret: async () => {
                    if (allow) return { clientSecret: 'ek' };
                    const error = new Error('会议已结束');
                    error.fatal = true;
                    throw error;
                }
            }
        });
        allow = false;
        channel().drop();
        await sleep(30);
        assert.deepEqual(sink.log.status.at(-1), ['error', '会议已结束']);
        await pipeline.stop();
    },

    async pipelineRotatesWithoutLosingOrDuplicating() {
        const { pipeline, sink, channel, speak, quiet } = await makePipeline({
            timings: { fallbackMaxAgeMs: 30, drainLinkMs: 30, promoteTimeoutMs: 100000 }
        });
        const first = pipeline.link;
        speak(500);
        channel().emit({ type: DELTA, item_id: 'old', delta: '切换前的' });
        for (let index = 0; index < 50 && !pipeline.standby; index += 1) await sleep(5);
        const standby = pipeline.standby;
        assert.ok(standby?.ready, '应当先建好备用连接');
        assert.equal(pipeline.link, first, '说话中不切换');

        // 备用连接也听到了这句话，这些输出必须被忽略。
        standby.dc.emit({ type: DELTA, item_id: 'dup', delta: '切换前的' });
        assert.equal(sink.log.partial.filter(([item]) => item === 'dup').length, 0);

        quiet(700); // 说完：旧连接 commit，切到新连接
        assert.deepEqual(types(first.dc), ['input_audio_buffer.commit']);
        assert.equal(pipeline.link, standby);
        assert.deepEqual(types(standby.dc), ['input_audio_buffer.clear']);

        // 旧连接还能把最后一句送达。
        first.dc.emit({ type: COMMITTED, item_id: 'old' });
        first.dc.emit({ type: COMPLETED, item_id: 'old', transcript: '切换前的话。' });
        assert.deepEqual(sink.log.final, [['old', '切换前的话。']]);

        // 新连接上迟到的预览被忽略，新发言正常。
        standby.dc.emit({ type: DELTA, item_id: 'dup', delta: '迟到' });
        standby.dc.emit({ type: DELTA, item_id: 'new', delta: '切换后的话' });
        assert.deepEqual(sink.log.partial.at(-1), ['new', '切换后的话']);
        await sleep(50);
        assert.equal(first.closed, true, '旧连接排空后关闭');
        assert.equal(FakePeer.instances[0].closed, true);
        await pipeline.stop();
    },

    async pipelineDrainingLinkCannotProduceNewSpeech() {
        // 旧连接排空期间还会有在路上的音频。它产生的新内容和新连接重复，必须丢弃。
        const { pipeline, sink, channel, speak, quiet } = await makePipeline({
            timings: { fallbackMaxAgeMs: 10, drainLinkMs: 200, promoteTimeoutMs: 100000 }
        });
        const first = pipeline.link;
        speak(500);
        channel().emit({ type: DELTA, item_id: 'old', delta: '切换前' });
        for (let index = 0; index < 50 && !pipeline.standby; index += 1) await sleep(5);
        quiet(700);
        assert.notEqual(pipeline.link, first);
        assert.equal(FakePeer.instances[0].sendingAudio, false, '切换后不再给旧连接送音频');

        first.dc.emit({ type: DELTA, item_id: 'old-new', delta: '切换后的话' });
        first.dc.emit({ type: COMMITTED, item_id: 'old-new-2' });
        first.dc.emit({ type: COMMITTED, item_id: 'old' });
        first.dc.emit({ type: COMPLETED, item_id: 'old', transcript: '切换前。' });
        first.dc.emit({ type: COMPLETED, item_id: 'old-new', transcript: '切换后的话。' });
        assert.deepEqual(sink.log.final, [['old', '切换前。']]);
        assert.equal(sink.log.partial.some(([item]) => item === 'old-new'), false);
        await pipeline.stop();
    },

    async pipelineDrainStillDeliversCommittedTurnWithoutDeltas() {
        // 刚提交的这一轮还没来得及出字：不能因为“不认识这个 item”就丢掉。
        const { pipeline, sink, channel, speak, quiet } = await makePipeline({
            timings: { fallbackMaxAgeMs: 10, drainLinkMs: 200, promoteTimeoutMs: 100000 }
        });
        const first = pipeline.link;
        speak(500);
        for (let index = 0; index < 50 && !pipeline.standby; index += 1) await sleep(5);
        quiet(700);
        assert.notEqual(pipeline.link, first);
        first.dc.emit({ type: COMMITTED, item_id: 'late' });
        first.dc.emit({ type: COMPLETED, item_id: 'late', transcript: '来得晚的一句。' });
        assert.deepEqual(sink.log.final, [['late', '来得晚的一句。']]);
        channel();
        await pipeline.stop();
    },

    async pipelineRotationForcedWhenSomeoneNeverStops() {
        const { pipeline, channel, speak } = await makePipeline({
            timings: { fallbackMaxAgeMs: 10, promoteTimeoutMs: 20, drainLinkMs: 5 }
        });
        const first = pipeline.link;
        speak(500);
        channel().emit({ type: DELTA, item_id: 'long', delta: '一直在说' });
        for (let index = 0; index < 100 && pipeline.link === first; index += 1) {
            speak(32);
            await sleep(5);
        }
        assert.notEqual(pipeline.link, first);
        assert.ok(types(first.dc).includes('input_audio_buffer.commit'));
        await pipeline.stop();
    },

    async pipelineUsesExpiryFromSessionCreated() {
        const { pipeline, channel } = await makePipeline({
            timings: { rotateLeadMs: 1000, fallbackMaxAgeMs: 1e9 }
        });
        assert.equal(pipeline.standby, null);
        channel().emit({
            type: 'session.created',
            session: { expires_at: Math.floor(Date.now() / 1000) }
        });
        for (let index = 0; index < 50 && !pipeline.standby && !FakePeer.instances[1]; index += 1) {
            await sleep(5);
        }
        assert.ok(FakePeer.instances[1], '接近到期应当准备新连接');
        await pipeline.stop();
    },

    async pipelineRebuildsOnStallButBacksOff() {
        const { pipeline, speak } = await makePipeline({
            timings: { stallMs: 20, stallMaxMs: 80, reconnectBaseMs: 1 }
        });
        const first = pipeline.link;
        speak(200);
        for (let index = 0; index < 40 && pipeline.link === first; index += 1) {
            speak(32);
            await sleep(5);
        }
        assert.notEqual(pipeline.link, first, '卡死的连接应当被重建');
        assert.ok(pipeline.stallMs > 20, '可能只是音乐，要退避');
        await pipeline.stop();
    },

    async pipelineChecksRunFromAudioFramesWhenTimersAreThrottled() {
        // 后台标签页的定时器被限流：用音频帧驱动，断句和超时照样工作。
        const { pipeline, channel, speak } = await makePipeline({
            timings: { tickMs: 1, asrIdleCommitMs: 5 }
        });
        clearInterval(pipeline._ticker);
        channel().emit({ type: DELTA, item_id: 'i1', delta: '后台也要断句' });
        await sleep(10);
        pipeline.endpointer.reset();
        pipeline._onFrame(0, 0, FRAME);
        assert.deepEqual(types(channel()), ['input_audio_buffer.commit']);
        speak(0);
        await pipeline.stop();
    },

    async pipelineDrainsTailOnStop() {
        const { pipeline, sink, channel, speak } = await makePipeline();
        const link = pipeline.link;
        speak(500);
        channel().emit({ type: DELTA, item_id: 'tail', delta: '最后一句' });
        const stopping = pipeline.stop();
        await sleep(10);
        assert.ok(types(link.dc).includes('input_audio_buffer.commit'));
        link.dc.emit({ type: COMMITTED, item_id: 'tail' });
        link.dc.emit({ type: COMPLETED, item_id: 'tail', transcript: '最后一句。' });
        await stopping;
        assert.deepEqual(sink.log.final, [['tail', '最后一句。']]);
        assert.deepEqual(sink.log.status.at(-1)[0], 'stopped');
    },

    async pipelineStopDoesNotHangWithoutCompletion() {
        const { pipeline, sink, channel, speak } = await makePipeline();
        speak(500);
        channel().emit({ type: DELTA, item_id: 'tail', delta: '收不到定稿' });
        await pipeline.stop();
        assert.deepEqual(sink.log.final, [['tail', '收不到定稿']]);
    },

    async linkTreatsDisconnectedAsTransient() {
        let downs = 0;
        const peer = new FakePeer();
        const link = new RealtimeLink({
            stream: { getAudioTracks: () => [] },
            api: { getSecret: async () => ({ clientSecret: 'ek' }), exchangeSdp: async () => 'a' },
            createPeer: () => peer,
            onEvent: () => {},
            onDown: () => { downs += 1; },
            timings: { disconnectGraceMs: 20, iceGatherMs: 1, openTimeoutMs: 100 },
            clock: () => Date.now()
        });
        await link.open();
        peer.connectionState = 'disconnected';
        peer.onconnectionstatechange();
        await sleep(5);
        peer.connectionState = 'connected';
        peer.onconnectionstatechange();
        await sleep(30);
        assert.equal(downs, 0, '能自愈的抖动不重连');
        peer.connectionState = 'disconnected';
        peer.onconnectionstatechange();
        await sleep(40);
        assert.equal(downs, 1);
        link.close();
    }
});

let failed = 0;
for (const [name, test] of Object.entries(tests)) {
    try {
        await test();
        console.log(`ok   ${name}`);
    } catch (error) {
        failed += 1;
        console.error(`FAIL ${name}\n${error.stack}`);
    }
}
console.log(`\n${Object.keys(tests).length - failed}/${Object.keys(tests).length} passed`);
process.exit(failed ? 1 : 0);
