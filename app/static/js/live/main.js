/**
 * 会议字幕页。
 *
 * 持有 key 的人可以把本机的音频接进房间；所有人都能看字幕。key 进页面后立刻从地址栏
 * 去掉，这样直接分享地址栏就是只读的观看链接，不会把音源权限一并发出去。
 */
import { CaptionView } from './caption-view.js';
import { CollectorCapture, captureMicrophone, captureTab, listMicrophones } from './capture.js';
import { EventBatcher, RoomClient } from './room-client.js';
import { SourcePipeline } from './transcriber.js';
import { localizePage, t } from './i18n.js';
import { startVad } from './vad.js';

const FONT_SIZES = ['s', 'm', 'l', 'xl'];
const roomId = document.body.dataset.room;
const $ = (id) => document.getElementById(id);

function storageGet(key, fallback = null) {
    try {
        return localStorage.getItem(key) ?? fallback;
    } catch (error) {
        return fallback;
    }
}

function storageSet(key, value) {
    try {
        if (value === null) localStorage.removeItem(key);
        else localStorage.setItem(key, value);
    } catch (error) { /* 隐私模式下读写会抛错，少记一个偏好不影响使用 */ }
}

function takeKeyFromUrl() {
    const url = new URL(location.href);
    const fromUrl = url.searchParams.get('k');
    if (fromUrl) {
        storageSet(`meetingez.live.key.${roomId}`, fromUrl);
        url.searchParams.delete('k');
        history.replaceState(null, '', url.pathname + url.search);
    }
    return fromUrl || storageGet(`meetingez.live.key.${roomId}`, '');
}

const client = new RoomClient(roomId, takeKeyFromUrl());
const view = new CaptionView($('captionScroller'), $('captionList'), {
    onStickChange: (stuck) => { $('jumpLatest').hidden = stuck; }
});
const collector = new CollectorCapture({ onChange: renderCollector });
const localSources = new Map();

let state = null;
let canContribute = false;

// ---- 提示 ----

let toastTimer = null;
function toast(message, kind = 'info', durationMs = 0) {
    const node = $('toast');
    node.textContent = message;
    node.dataset.kind = kind;
    node.hidden = false;
    clearTimeout(toastTimer);
    const duration = durationMs || (kind === 'error' ? 8000 : 3500);
    toastTimer = setTimeout(() => { node.hidden = true; }, duration);
}

// ---- 面板 ----

function openPanel(id) {
    document.querySelectorAll('.lv-panel').forEach((panel) => {
        panel.hidden = panel.id !== id;
    });
    $('panelBackdrop').hidden = !id;
    if (id === 'panelShare') renderShare();
    if (id === 'panelSources') {
        void refreshMicrophones();
        suggestEchoCancellation();
    }
}

// ---- 显示偏好 ----

function applyDisplay() {
    const mode = storageGet('meetingez.live.view', 'both');
    const font = storageGet('meetingez.live.font', 'm');
    document.documentElement.dataset.view = mode;
    document.documentElement.dataset.font = FONT_SIZES.includes(font) ? font : 'm';
    document.querySelectorAll('#viewToggle button').forEach((button) => {
        button.setAttribute('aria-pressed', String(button.dataset.view === mode));
    });
    document.querySelectorAll('#fontToggle button').forEach((button) => {
        button.setAttribute('aria-pressed', String(button.dataset.font === font));
    });
    view.jumpToLatest();
}

function renderViewToggle() {
    const box = $('viewToggle');
    const languages = state?.languages || [];
    box.hidden = languages.length < 2;
    if (box.dataset.ready || languages.length < 2) return;
    box.dataset.ready = '1';
    const options = [
        ['both', t('bilingual'), t('bilingual')],
        ['0', languages[0].short, languages[0].label],
        ['1', languages[1].short, languages[1].label]
    ];
    box.replaceChildren(...options.map(([mode, label, title]) => {
        const button = document.createElement('button');
        button.type = 'button';
        button.dataset.view = mode;
        button.textContent = label;
        button.title = title;
        button.addEventListener('click', () => {
            storageSet('meetingez.live.view', mode);
            applyDisplay();
        });
        return button;
    }));
    applyDisplay();
}

// ---- 房间状态 ----

function renderHeader() {
    $('roomTitle').textContent = state.title;
    document.title = `${state.title} · MeetingEZ`;
    const headers = $('laneHeaders');
    if (!headers.childElementCount) {
        state.languages.forEach((language, index) => {
            const cell = document.createElement('div');
            cell.dataset.lane = String(index);
            cell.textContent = language.label;
            headers.appendChild(cell);
        });
        document.documentElement.dataset.lanes = String(state.languages.length);
        view.setLaneCount(state.languages.length);
    }
    renderViewToggle();
    const ended = state.status === 'ended';
    $('endedBanner').hidden = !ended;
    // 控制台是主持人的工具，扫码观看的人用不到。
    $('btnBack').hidden = !canContribute;
    $('btnSources').hidden = !canContribute || ended;
    $('btnEnd').hidden = !canContribute || ended;
}

function renderPills() {
    const box = $('sourcePills');
    const visible = state.sources.filter((source) => !source.stopped);
    box.replaceChildren(...visible.map((source) => {
        const pill = document.createElement('li');
        pill.className = 'lv-pill';
        pill.dataset.status = source.speaking ? 'speaking' : source.status;
        pill.title = `${source.label}: ${t(source.status)}`;
        const dot = document.createElement('i');
        const label = document.createElement('span');
        label.textContent = source.label;
        pill.append(dot, label);
        return pill;
    }));
}

function renderEmptyState() {
    const empty = view.size === 0;
    $('emptyState').hidden = !empty;
    if (!empty || !state) return;
    const ended = state.status === 'ended';
    const live = state.sources.some((source) => !source.stopped);
    let key = 'waitingSpeech';
    if (ended) key = 'meetingEnded';
    else if (canContribute && !live) key = 'noSource';
    else if (!live) key = 'waitingSource';
    $('emptyTitle').textContent = t(key);
    $('emptyHint').textContent = t(`${key}Hint`);
    $('emptyAction').hidden = !(canContribute && !live && !ended);
}

function formatElapsed(seconds) {
    const total = Math.max(0, Math.floor(seconds));
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor((total % 3600) / 60);
    const secs = total % 60;
    const mm = String(minutes).padStart(2, '0');
    const ss = String(secs).padStart(2, '0');
    return hours ? `${hours}:${mm}:${ss}` : `${mm}:${ss}`;
}

function tickTimer() {
    if (!state) return;
    const end = state.endedAt || Date.now() / 1000;
    $('roomClock').textContent = formatElapsed(end - state.startedAt);
}

function onUpdate(payload) {
    if (payload.state) {
        state = payload.state;
        view.setSources(state.sources);
        renderHeader();
        renderPills();
        if (state.status === 'ended') {
            stopAllLocalSources();
        }
    }
    (payload.segs || []).forEach((segment) => view.upsert(segment));
    renderEmptyState();
}

function onConnection(connected) {
    $('connectionLost').hidden = connected;
}

// ---- 分享 ----

function renderShare() {
    const viewUrl = `${location.origin}/live/${roomId}`;
    $('shareViewUrl').value = viewUrl;
    $('shareViewQr').src = `/api/live/qr.svg?text=${encodeURIComponent(viewUrl)}`;
    const sourceBlock = $('shareSourceBlock');
    sourceBlock.hidden = !canContribute;
    if (canContribute) {
        $('shareSourceUrl').value = `${viewUrl}?k=${encodeURIComponent(client.key)}`;
    }
    const insecure = location.protocol !== 'https:'
        && !['localhost', '127.0.0.1', '[::1]'].includes(location.hostname);
    $('shareInsecure').hidden = !insecure;
    for (const format of ['txt', 'vtt', 'json']) {
        $(`export-${format}`).href = `/api/live/rooms/${roomId}/export.${format}`;
    }
}

async function copyField(inputId, button) {
    const input = $(inputId);
    try {
        await navigator.clipboard.writeText(input.value);
    } catch (error) {
        // 非 HTTPS 下没有 clipboard API。
        input.select();
        document.execCommand('copy');
    }
    const original = button.textContent;
    button.textContent = t('copied');
    setTimeout(() => { button.textContent = original; }, 1500);
}

// ---- 音源 ----

async function refreshMicrophones() {
    const select = $('micDevice');
    try {
        const devices = await listMicrophones();
        const previous = select.value;
        select.replaceChildren(
            new Option(t('defaultMic'), ''),
            ...devices
                .filter((device) => device.deviceId && device.deviceId !== 'default')
                .map((device, index) => new Option(
                    device.label || `${t('defaultMicLabel')} ${index + 1}`, device.deviceId)));
        select.value = previous;
        if (select.selectedIndex < 0) select.selectedIndex = 0;
    } catch (error) {
        console.warn('无法列出麦克风', error);
    }
}

function selectedKind() {
    return document.querySelector('input[name="sourceKind"]:checked')?.value || 'mic';
}

function renderSourceForm() {
    const kind = selectedKind();
    $('fieldsMic').hidden = kind !== 'mic';
    $('fieldsTab').hidden = kind !== 'tab';
    $('fieldsApp').hidden = kind !== 'app';
    if (kind === 'mic') suggestEchoCancellation();
    if (kind === 'app') {
        collector.probe().catch(() => renderCollector());
    }
}

/**
 * 这台设备在采集标签页时，会议的声音多半正从它的扬声器外放，麦克风会再录一遍。
 * Chrome 的回声消除会减掉浏览器自己播放的声音，麦克风就只剩现场的人；漏掉的部分
 * 还有服务端去重兜底。用户自己动过这个勾选就不再替他改。
 */
function suggestEchoCancellation() {
    const box = $('micEcho');
    if (box.dataset.touched) {
        $('micEchoHint').hidden = true;
        return;
    }
    const tabHere = [...localSources.values()].some((entry) => entry.kind === 'tab');
    box.checked = tabHere && $('micPreset').value === 'room';
    $('micEchoHint').hidden = !box.checked;
}

function renderCollector() {
    const client_ = collector.client;
    const status = $('collectorStatus');
    const permissionRow = $('collectorPermission');
    const list = $('collectorApps');
    const stateName = client_?.state || 'idle';
    permissionRow.hidden = true;
    if (!client_ || ['idle', 'connecting'].includes(stateName)) {
        status.textContent = t('collectorConnecting');
    } else if (stateName === 'disconnected') {
        status.textContent = t('collectorMissing');
    } else if (!client_.permission) {
        status.textContent = t('collectorPermission');
        permissionRow.hidden = false;
    } else {
        status.textContent = t('collectorReady', { count: client_.apps?.length || 0 });
    }
    const checked = new Set(
        [...list.querySelectorAll('input:checked')].map((input) => input.value));
    const useSystem = $('collectorSystem').checked;
    list.replaceChildren(...(client_?.apps || []).map((app) => {
        const label = document.createElement('label');
        label.className = 'lv-check';
        const input = document.createElement('input');
        input.type = 'checkbox';
        input.value = app.bundleId;
        input.checked = checked.has(app.bundleId);
        input.disabled = useSystem;
        const name = document.createElement('span');
        name.textContent = app.name || app.bundleId;
        label.append(input, name);
        return label;
    }));
}

async function acquireCapture(kind, onStopped) {
    if (kind === 'tab') return captureTab();
    if (kind === 'app') {
        if (collector.running) throw new Error(t('collectorRunning'));
        const bundleIds = [...$('collectorApps').querySelectorAll('input:checked')]
            .map((input) => input.value);
        return collector.start({
            system: $('collectorSystem').checked,
            bundleIds,
            onStopped
        });
    }
    return captureMicrophone({
        deviceId: $('micDevice').value,
        preset: $('micPreset').value,
        echoCancellation: $('micEcho').checked
    });
}

function defaultLabel(kind) {
    if (kind === 'tab') return t('defaultTabLabel');
    if (kind === 'app') return t('defaultAppLabel');
    return $('micDevice').selectedOptions[0]?.value
        ? $('micDevice').selectedOptions[0].textContent.slice(0, 24)
        : t('defaultMicLabel');
}

async function addLocalSource(event) {
    event.preventDefault();
    const button = $('btnAddSource');
    const kind = selectedKind();
    const preset = kind === 'mic' ? $('micPreset').value : 'digital';
    const label = $('sourceLabel').value.trim() || defaultLabel(kind);
    button.disabled = true;
    $('sourceError').hidden = true;
    let entry = null;
    let audioContext = null;
    let capture = null;
    try {
        // 必须在用户手势内创建，否则 AudioContext 会被自动播放策略挂起。
        audioContext = new AudioContext();
        await audioContext.resume();
        capture = await acquireCapture(kind, (reason) => {
            if (entry) void stopLocalSource(entry.id, `采集已停止：${reason}`);
        });
        const { id } = await client.addSource({ label, kind, preset });
        entry = {
            id, label, kind, capture, audioContext, status: 'connecting', detail: '', level: 0
        };
        const batcher = new EventBatcher((events) => client.sendEvents(id, events), {
            onFatal: (error) => void stopLocalSource(id, error.message)
        });
        entry.batcher = batcher;
        entry.pipeline = new SourcePipeline({
            stream: capture.stream,
            api: {
                getSecret: () => client.getSecret(id),
                exchangeSdp: (secret, sdp) => client.exchangeSdp(secret, sdp)
            },
            createPeer: () => new RTCPeerConnection(),
            startVad: (onFrame) => startVad(capture.stream, audioContext, onFrame),
            onLevel: (rms) => {
                entry.level = rms;
                batcher.poke();
            },
            sink: {
                partial: (item, text) => batcher.push({ t: 'partial', item, text }),
                final: (item, text) => batcher.push({ t: 'final', item, text }),
                drop: (item) => batcher.push({ t: 'drop', item }),
                speech: (on) => batcher.push({ t: 'speech', on }),
                status: (status, detail = '') => {
                    entry.status = status;
                    entry.detail = detail;
                    batcher.push({ t: 'status', state: status, detail });
                    renderLocalSources();
                },
                heartbeat: () => batcher.push({
                    t: 'status', state: entry.status, detail: entry.detail
                })
            }
        });
        localSources.set(id, entry);
        renderLocalSources();
        capture.stream.getAudioTracks()[0]?.addEventListener('ended', () => {
            void stopLocalSource(id, '音频输入已结束');
        });
        await entry.pipeline.start();
        $('sourceLabel').value = '';
        openPanel(null);
        const micHere = [...localSources.values()].some((item) => item.kind === 'mic');
        if (kind === 'tab' && !micHere) {
            // 标签页里只有线上其他人的声音。下次打开面板直接就是麦克风，回声消除也备好了。
            document.querySelector('input[name="sourceKind"][value="mic"]').checked = true;
            renderSourceForm();
            toast(t('tabConnectedToast', { label }), 'info', 8000);
        } else {
            toast(t('connectedToast', { label }));
        }
    } catch (error) {
        console.error('添加音源失败', error);
        $('sourceError').textContent = describeCaptureError(error);
        $('sourceError').hidden = false;
        if (entry) {
            await stopLocalSource(entry.id);
        } else {
            // 还没登记成音源就失败了（取消共享、会议已结束、音源数到上限）：采集到的
            // 麦克风或标签页要放掉，否则浏览器会一直显示正在录音。
            await capture?.stop();
            try { await audioContext?.close(); } catch (closeError) { /* 已关闭 */ }
        }
    } finally {
        button.disabled = false;
    }
}

function describeCaptureError(error) {
    if (error?.name === 'NotAllowedError') {
        return location.protocol === 'https:' || location.hostname === 'localhost'
            ? t('micDenied')
            : t('micNeedsHttps');
    }
    if (error?.name === 'NotFoundError') return t('micNotFound');
    if (error?.name === 'NotReadableError') return t('micBusy');
    return error?.message || t('addFailed');
}

async function stopLocalSource(id, reason = '') {
    const entry = localSources.get(id);
    if (!entry || entry.stopping) return;
    entry.stopping = true;
    try {
        await entry.pipeline?.stop();
        await entry.batcher?.drain();
    } catch (error) {
        console.warn('停止音源失败', error);
    }
    try {
        await client.removeSource(id);
    } catch (error) {
        if (!error?.fatal) console.warn('注销音源失败', error);
    }
    await entry.capture?.stop();
    try { await entry.audioContext?.close(); } catch (error) { /* 已关闭 */ }
    localSources.delete(id);
    renderLocalSources();
    if (reason) toast(`${entry.label}：${reason}`, 'error');
}

function stopAllLocalSources() {
    [...localSources.keys()].forEach((id) => void stopLocalSource(id));
}

function renderLocalSources() {
    const list = $('localSourceList');
    $('localSourceHeading').hidden = localSources.size === 0;
    const wanted = [...localSources.values()];
    list.replaceChildren(...wanted.map((entry) => {
        const row = document.createElement('li');
        row.className = 'lv-source-row';
        row.dataset.id = entry.id;
        const meter = document.createElement('div');
        meter.className = 'lv-meter';
        const bar = document.createElement('i');
        meter.appendChild(bar);
        const text = document.createElement('div');
        text.className = 'lv-source-text';
        const name = document.createElement('strong');
        name.textContent = entry.label;
        const status = document.createElement('small');
        const engine = entry.detail === 'energy' ? t('degraded') : '';
        status.textContent = `${t(entry.status)}${engine}`;
        text.append(name, status);
        const stop = document.createElement('button');
        stop.type = 'button';
        stop.className = 'lv-btn lv-btn-quiet';
        stop.textContent = t('stop');
        stop.addEventListener('click', () => void stopLocalSource(entry.id));
        row.append(text, meter, stop);
        return row;
    }));
}

function animateMeters() {
    localSources.forEach((entry) => {
        const bar = document.querySelector(`.lv-source-row[data-id="${entry.id}"] .lv-meter i`);
        if (bar) {
            // RMS 到分贝再映射到 0~100%，否则大部分时间都贴着底。
            const db = 20 * Math.log10(Math.max(entry.level, 1e-4));
            bar.style.width = `${Math.min(100, Math.max(0, (db + 60) * 2))}%`;
        }
    });
    requestAnimationFrame(animateMeters);
}

// ---- 离开 ----

/**
 * 返回控制台。这台设备上还有音源时先确认，再把它们正常停掉：最后一句能定稿，其他人
 * 也立刻看到它们下线。会议本身不结束。新标签页打开链接时不用管，这个页面还在。
 */
async function leaveRoom(event) {
    if (!localSources.size || event.button !== 0
            || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
        return;
    }
    event.preventDefault();
    const target = event.currentTarget.href;
    // eslint-disable-next-line no-alert
    if (!window.confirm(t('leaveConfirm', { count: localSources.size }))) return;
    await Promise.allSettled([...localSources.keys()].map((id) => stopLocalSource(id)));
    location.assign(target);
}

// ---- 结束 ----

async function endMeeting() {
    // eslint-disable-next-line no-alert
    if (!window.confirm(t('endConfirm'))) return;
    $('btnEnd').disabled = true;
    await Promise.allSettled([...localSources.keys()].map((id) => stopLocalSource(id)));
    try {
        await client.end();
    } catch (error) {
        toast(t('endFailed', { message: error.message }), 'error');
    } finally {
        $('btnEnd').disabled = false;
    }
}

// ---- 启动 ----

function bindEvents() {
    $('btnSources').addEventListener('click', () => openPanel('panelSources'));
    $('emptyAction').addEventListener('click', () => openPanel('panelSources'));
    $('btnShare').addEventListener('click', () => openPanel('panelShare'));
    $('btnDisplay').addEventListener('click', () => openPanel('panelDisplay'));
    $('btnEnd').addEventListener('click', () => void endMeeting());
    $('btnBack').addEventListener('click', (event) => void leaveRoom(event));
    $('panelBackdrop').addEventListener('click', () => openPanel(null));
    document.querySelectorAll('[data-close-panel]').forEach((button) => {
        button.addEventListener('click', () => openPanel(null));
    });
    document.addEventListener('keydown', (event) => {
        if (event.key === 'Escape') openPanel(null);
    });
    $('jumpLatest').addEventListener('click', () => view.jumpToLatest());
    $('sourceForm').addEventListener('submit', addLocalSource);
    document.querySelectorAll('input[name="sourceKind"]').forEach((radio) => {
        radio.addEventListener('change', renderSourceForm);
    });
    $('micPreset').addEventListener('change', suggestEchoCancellation);
    $('micEcho').addEventListener('change', () => {
        $('micEcho').dataset.touched = '1';
        $('micEchoHint').hidden = true;
    });
    $('collectorSystem').addEventListener('change', renderCollector);
    $('collectorRefresh').addEventListener('click', () => {
        collector.probe().catch((error) => toast(error.message, 'error'));
    });
    $('collectorGrant').addEventListener('click', () => {
        collector.requestPermission().catch((error) => toast(error.message, 'error'));
    });
    $('copyViewUrl').addEventListener('click', (event) => {
        void copyField('shareViewUrl', event.currentTarget);
    });
    $('copySourceUrl').addEventListener('click', (event) => {
        void copyField('shareSourceUrl', event.currentTarget);
    });
    document.querySelectorAll('#fontToggle button').forEach((button) => {
        button.addEventListener('click', () => {
            storageSet('meetingez.live.font', button.dataset.font);
            applyDisplay();
        });
    });
    $('btnFullscreen').addEventListener('click', () => {
        if (document.fullscreenElement) void document.exitFullscreen();
        else void document.documentElement.requestFullscreen?.();
        openPanel(null);
    });
    // 只在确实有音源时拦截关闭，观看者随时可以走。
    window.addEventListener('beforeunload', (event) => {
        if (localSources.size) event.preventDefault();
    });
    // 关掉页面后这些音源不会再说话了，让其他人立刻看到它们离线。
    window.addEventListener('pagehide', () => {
        localSources.forEach((_entry, id) => {
            client.removeSource(id, { keepalive: true }).catch(() => {});
        });
    });
}

async function main() {
    localizePage();
    bindEvents();
    applyDisplay();
    renderSourceForm();
    animateMeters();
    setInterval(tickTimer, 1000);
    let since = 0;
    try {
        const snapshot = await client.snapshot();
        since = snapshot.rev;
        canContribute = Boolean(snapshot.canContribute);
        if (!canContribute && client.key) {
            client.key = '';
            storageSet(`meetingez.live.key.${roomId}`, null);
        }
        onUpdate(snapshot);
        tickTimer();
        if (canContribute && !state.sources.some((source) => !source.stopped)
                && state.status === 'open') {
            openPanel('panelSources');
        }
    } catch (error) {
        console.error(error);
        toast(t('loadFailed', { message: error.message }), 'error');
        $('btnBack').hidden = !client.key;
        return;
    }
    client.subscribe(since, onUpdate, onConnection);
}

void main();
