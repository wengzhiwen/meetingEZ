/**
 * 界面语言。这是双语会议的页面，扫码进来的人很可能不读中文，所以按浏览器语言显示：
 * 中文环境用模板里的中文，其他一律英文。
 *
 * 字幕内容不经过这里。
 */
const EN = {
    connecting: 'Connecting',
    listening: 'Listening',
    reconnecting: 'Reconnecting',
    offline: 'Offline',
    error: 'Error',
    stopped: 'Stopped',
    stop: 'Stop',
    degraded: ' (basic speech detection)',
    bilingual: 'Both',
    sources: 'Sources',
    share: 'Share',
    display: 'Display',
    end: 'End',
    close: 'Close',
    back: 'Back',
    backToConsole: 'Back to console',
    leaveConfirm: 'This device still has {count} active source(s). Going back stops them, but the meeting keeps running for other devices and viewers.',
    connectionLost: 'Connection lost. Reconnecting…',
    ended: 'This meeting has ended. Captions can be exported from Share.',
    backToLatest: 'Back to latest',
    connectSource: 'Connect a source',
    waitingSpeech: 'Waiting for someone to speak',
    waitingSpeechHint: 'Captions will appear here as soon as someone talks.',
    meetingEnded: 'Meeting ended',
    meetingEndedHint: 'No captions were recorded in this meeting.',
    noSource: 'No audio source yet',
    noSourceHint: 'Connect a microphone or your meeting app. Everyone with this link will see captions.',
    waitingSource: 'Waiting for audio',
    waitingSourceHint: 'Captions will appear automatically once the host connects audio.',
    thisDevice: 'Sources on this device',
    newSource: 'Connect a new source',
    microphone: 'Microphone',
    tabAudio: 'Tab audio',
    appAudio: 'App / system audio',
    device: 'Device',
    defaultMic: 'System default microphone',
    scenario: 'Used for',
    presetRoom: 'Meeting room or desk mic (shared)',
    presetHeadset: 'Headset (one person)',
    echo: 'This device is playing remote audio out loud (turn on echo cancellation)',
    tabHint: 'After connecting, pick the tab with your meeting in the browser dialog and tick “Share tab audio”. Works for web-based meetings.',
    tabNeedsMic: 'The tab only carries the other people in the call. If anyone near this device speaks (including you), also connect a microphone; both sources run at the same time.',
    echoAuto: 'This device is capturing tab audio, so the call is probably playing out loud. Echo cancellation is on by default so the microphone only picks up the room. Turn it off if you use headphones.',
    grant: 'Grant screen recording',
    systemAudio: 'Capture all system audio',
    refreshApps: 'Refresh app list',
    sourceName: 'Name shown on captions',
    sourceNamePlaceholder: 'e.g. Beijing room',
    connect: 'Connect',
    sourceHelp: 'You can connect several sources. When more than one hears the same sentence, it is shown once.',
    watch: 'Watch captions',
    watchHint: 'Send this to everyone, or let them scan the code.',
    watchHintProtected: 'Send this to everyone, or let them scan the code. They will need the access code.',
    copy: 'Copy',
    copied: 'Copied',
    addFromOther: 'Connect a source from another device',
    addFromOtherHint: 'For example, a computer in another room. Anyone with this link can send audio and incur transcription costs, so share it only with those who need it.',
    insecure: 'Not on HTTPS: other devices can read captions, but browsers will not let them use a microphone.',
    exportCaptions: 'Export captions',
    exportText: 'Text',
    fontSize: 'Text size',
    fontS: 'S',
    fontM: 'M',
    fontL: 'L',
    fontXL: 'XL',
    projector: 'Projector',
    fullscreen: 'Full screen',
    connectedToast: 'Connected: {label}',
    tabConnectedToast: 'Connected: {label}. The tab does not carry your own voice; connect a microphone as well if people here will speak.',
    endConfirm: 'End this meeting? All sources will stop. Captions stay available to read and export.',
    endFailed: 'Could not end the meeting: {message}',
    loadFailed: 'Could not load the meeting: {message}',
    addFailed: 'Could not connect the source',
    micDenied: 'The browser blocked the microphone. Allow it from the icon next to the address bar and try again.',
    micNeedsHttps: 'Browsers only allow microphones on HTTPS pages. Open this page over HTTPS on this device.',
    micNotFound: 'No microphone found.',
    micBusy: 'The microphone is being used by another program.',
    defaultTabLabel: 'Tab audio',
    defaultAppLabel: 'App audio',
    defaultMicLabel: 'Microphone',
    collectorConnecting: 'Connecting to the local capture app…',
    collectorMissing: 'Capture app not found. Run MeetingEZ Capture on this Mac (see native-capture/README.md).',
    collectorPermission: 'Capture app connected. It needs Screen Recording permission (audio only; the screen is never read).',
    collectorReady: 'Capture app connected, {count} apps found.',
    collectorRunning: 'This machine is already capturing app audio.'
};

const ZH = {
    connecting: '连接中',
    listening: '收音中',
    reconnecting: '重连中',
    offline: '已离线',
    error: '出错',
    stopped: '已停止',
    stop: '停止',
    degraded: '（说话检测已降级）',
    bilingual: '双语',
    waitingSpeech: '等待发言',
    waitingSpeechHint: '有人开始说话，字幕就会出现在这里。',
    meetingEnded: '会议已结束',
    meetingEndedHint: '这场会议没有留下字幕。',
    noSource: '还没有接入音源',
    noSourceHint: '接入麦克风或会议软件的声音，所有打开这个页面的人都能看到字幕。',
    waitingSource: '等待音源接入',
    waitingSourceHint: '主持人接入音频后，字幕会自动出现。',
    defaultMic: '系统默认麦克风',
    copy: '复制',
    copied: '已复制',
    connectedToast: '已接入：{label}',
    tabConnectedToast: '已接入：{label}。标签页里没有你自己的声音，现场有人发言的话，再接入一个麦克风。',
    leaveConfirm: '这台设备上还有 {count} 个音源在收音。返回会停止它们，但会议不会结束，其他设备和观看者不受影响。',
    endConfirm: '结束这场会议？所有音源都会停止，字幕仍可查看和导出。',
    endFailed: '结束会议失败：{message}',
    loadFailed: '加载会议失败：{message}',
    addFailed: '添加音源失败',
    micDenied: '浏览器拒绝了麦克风权限，请在地址栏左侧放行后重试。',
    micNeedsHttps: '浏览器只允许 HTTPS 页面使用麦克风。这台设备请通过 HTTPS 访问。',
    micNotFound: '没有找到麦克风。',
    micBusy: '麦克风被其他程序占用了。',
    defaultTabLabel: '标签页音频',
    defaultAppLabel: '应用音频',
    defaultMicLabel: '麦克风',
    collectorConnecting: '正在连接本机采集器…',
    collectorMissing: '没有连上采集器。请在这台 Mac 上运行 MeetingEZ Capture（见 native-capture/README.md）。',
    collectorPermission: '采集器已连接，需要“屏幕录制”权限（只录声音，不碰画面）。',
    collectorReady: '采集器已连接，发现 {count} 个应用。',
    collectorRunning: '这台机器已经在采集应用音频了'
};

const isChinese = (navigator.language || 'zh').toLowerCase().startsWith('zh');
const table = isChinese ? ZH : EN;

/** 取一条文案。 */
export function t(key, values = {}) {
    const template = table[key] ?? EN[key] ?? key;
    return template.replace(/\{(\w+)\}/g, (_match, name) => values[name] ?? '');
}

/** 把模板里标了 data-i18n 的节点换成当前语言。中文环境保留模板原文。 */
export function localizePage(root = document) {
    document.documentElement.lang = isChinese ? 'zh-CN' : 'en';
    if (isChinese) return;
    root.querySelectorAll('[data-i18n]').forEach((node) => {
        node.textContent = t(node.dataset.i18n);
    });
    root.querySelectorAll('[data-i18n-placeholder]').forEach((node) => {
        node.placeholder = t(node.dataset.i18nPlaceholder);
    });
    root.querySelectorAll('[data-i18n-aria]').forEach((node) => {
        node.setAttribute('aria-label', t(node.dataset.i18nAria));
    });
}
