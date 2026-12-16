/**
 * 音频采集：麦克风、标签页音频、macOS 应用/系统音频。
 *
 * 一个音源一条流，不在浏览器里混音：分开的音轨才能各自断句、各自标注来源，
 * 重叠发言也不会糊在一起。
 */

function micConstraints({ deviceId, preset, echoCancellation }) {
    const audio = {
        channelCount: 1,
        noiseSuppression: false, // 降噪交给服务端 noise_reduction，避免处理两遍
        echoCancellation: Boolean(echoCancellation),
        // 会议室里离麦远的人音量很低，自动增益利大于弊；耳麦音量稳定，不需要。
        autoGainControl: preset === 'room'
    };
    if (deviceId) audio.deviceId = { exact: deviceId };
    return { audio };
}

function wrapStream(stream, stopExtra = null) {
    return {
        stream,
        async stop() {
            stream.getTracks().forEach((track) => track.stop());
            if (stopExtra) await stopExtra();
        }
    };
}

export async function listMicrophones() {
    const devices = await navigator.mediaDevices.enumerateDevices();
    return devices.filter((device) => device.kind === 'audioinput');
}

export async function captureMicrophone(options) {
    const stream = await navigator.mediaDevices.getUserMedia(micConstraints(options));
    return wrapStream(stream);
}

export async function captureTab() {
    // 选完标签页后浏览器默认会跳到那个标签页。留在字幕页，接着接入麦克风更顺手。
    const controller = typeof CaptureController === 'function' ? new CaptureController() : null;
    let display;
    try {
        display = await navigator.mediaDevices.getDisplayMedia({
            // 只要声音，但浏览器要求同时请求画面，拿到后立刻停掉。
            video: { displaySurface: 'browser' },
            audio: {
                echoCancellation: false,
                noiseSuppression: false,
                autoGainControl: false,
                // 会议的声音要照常在这台设备上播放，不能因为采集把它静音。
                suppressLocalAudioPlayback: false
            },
            // 选字幕页自己没有意义。
            selfBrowserSurface: 'exclude',
            ...(controller ? { controller } : {})
        });
    } catch (error) {
        if (error.name === 'NotAllowedError') throw new Error('已取消共享');
        throw error;
    }
    try {
        // 必须在拿到流的同一个任务里调用，晚了浏览器就按默认切过去了。
        controller?.setFocusBehavior?.('no-focus-change');
    } catch (error) { /* 选的是整个屏幕时不支持，不影响采集 */ }
    const track = display.getAudioTracks()[0];
    display.getVideoTracks().forEach((video) => video.stop());
    if (!track) {
        display.getTracks().forEach((item) => item.stop());
        throw new Error('没有拿到音频。请选择“Chrome 标签页”，并勾选“共享标签页音频”。');
    }
    return wrapStream(new MediaStream([track]));
}

/** macOS 本地采集器。同一台机器只有一条采集流（协议是 last-wins）。 */
export class CollectorCapture {
    constructor({ onChange }) {
        this.onChange = onChange;
        this.client = null;
        this.pipeline = null;
    }

    ensureClient() {
        if (!this.client) {
            this.client = new window.LocalCollectorClient({
                onState: () => this.onChange(),
                onApps: () => this.onChange()
            });
        }
        return this.client;
    }

    get running() {
        return Boolean(this.pipeline);
    }

    async probe() {
        const client = this.ensureClient();
        await client.ensureConnected(3000);
        if (client.permission) await client.listApps();
        this.onChange();
    }

    async requestPermission() {
        await this.ensureClient().requestPermission();
        this.onChange();
    }

    async start({ system, bundleIds, onStopped }) {
        const client = this.ensureClient();
        await client.ensureConnected(3000);
        if (!client.permission) {
            throw new Error('采集器缺少“屏幕录制”权限，请先授权。');
        }
        if (!system && !bundleIds.length) {
            throw new Error('请至少勾选一个应用，或选择采集整个系统音频。');
        }
        const format = await client.start(
            system ? { mode: 'system' } : { mode: 'apps', bundleIds });
        const pipeline = new window.CollectorAudioPipeline(format);
        this.pipeline = pipeline;
        client.onAudio = (samples) => pipeline.pushPcm(samples);
        client.onStopped = (reason, message) => {
            pipeline.suspend();
            onStopped(message || reason);
        };
        const stream = await pipeline.attach();
        return {
            stream,
            stop: async () => {
                client.onAudio = null;
                client.onStopped = null;
                try {
                    await client.stop();
                } catch (error) {
                    console.warn('停止采集器失败', error);
                }
                await pipeline.close();
                this.pipeline = null;
            }
        };
    }
}
