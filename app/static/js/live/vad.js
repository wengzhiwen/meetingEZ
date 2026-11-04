/**
 * 说话检测。优先 Silero VAD v6（WASM，约 13MB 资产），加载失败退回能量检测。
 * 无论哪种，输出都是统一的概率帧 onFrame(probability, rms, frameMs)。
 */
import { EnergyProbability } from './endpointer.js';

const ASSET_BASE = '/static/vendor/vad/';
const FRAME_MS = 32;
let sileroLoader = null;

function loadScript(src) {
    return new Promise((resolve, reject) => {
        const tag = document.createElement('script');
        tag.src = src;
        tag.onload = resolve;
        tag.onerror = () => reject(new Error(`加载失败: ${src}`));
        document.head.appendChild(tag);
    });
}

function loadSilero() {
    if (!sileroLoader) {
        sileroLoader = loadScript(`${ASSET_BASE}ort.wasm.min.js`)
            .then(() => loadScript(`${ASSET_BASE}bundle.min.js`))
            .then(() => window.vad);
    }
    return sileroLoader;
}

function rmsOf(frame) {
    let sum = 0;
    for (let index = 0; index < frame.length; index += 1) {
        sum += frame[index] * frame[index];
    }
    return Math.sqrt(sum / frame.length);
}

async function startSilero(stream, audioContext, onFrame) {
    const vad = await loadSilero();
    const instance = await vad.MicVAD.new({
        model: 'v6',
        baseAssetPath: ASSET_BASE,
        onnxWASMBasePath: ASSET_BASE,
        audioContext,
        processorType: 'AudioWorklet',
        startOnLoad: true,
        // 流由调用方拥有：VAD 暂停或销毁都不能停掉正在发往 OpenAI 的音轨。
        getStream: async () => stream,
        pauseStream: async () => {},
        resumeStream: async () => stream,
        ortConfig: (ort) => {
            ort.env.logLevel = 'error';
            // 多线程需要跨源隔离头，本应用不启用。
            ort.env.wasm.numThreads = 1;
        },
        onFrameProcessed: (probabilities, frame) => {
            onFrame(probabilities.isSpeech, rmsOf(frame), FRAME_MS);
        }
    });
    return {
        engine: 'silero',
        stop: async () => {
            try {
                await instance.destroy();
            } catch (error) {
                console.warn('Silero 关闭失败', error);
            }
        }
    };
}

function startEnergy(stream, audioContext, onFrame) {
    const source = audioContext.createMediaStreamSource(stream);
    const analyser = audioContext.createAnalyser();
    analyser.fftSize = 1024;
    source.connect(analyser);
    const samples = new Float32Array(analyser.fftSize);
    const energy = new EnergyProbability();
    let last = performance.now();
    const timer = setInterval(() => {
        const now = performance.now();
        const elapsed = now - last;
        last = now;
        analyser.getFloatTimeDomainData(samples);
        const rms = rmsOf(samples);
        onFrame(energy.push(rms), rms, elapsed);
    }, FRAME_MS);
    return {
        engine: 'energy',
        stop: async () => {
            clearInterval(timer);
            try { source.disconnect(); } catch (error) { /* 已断开 */ }
        }
    };
}

/**
 * 开始检测。
 * @returns {Promise<{engine: string, stop: Function}>}
 */
export async function startVad(stream, audioContext, onFrame) {
    try {
        return await startSilero(stream, audioContext, onFrame);
    } catch (error) {
        console.warn('Silero VAD 不可用，退回能量检测', error);
        return startEnergy(stream, audioContext, onFrame);
    }
}
