"""实时字幕端到端测试：真实 Chromium + 真实 WebRTC + 真实 Silero VAD + 真实 gunicorn。

只有 OpenAI 是假的（见 fake_openai.py），所以不花钱也不需要 API Key。

    pip install aiortc playwright numpy
    playwright install chromium-headless-shell
    python tests/e2e/run_live_e2e.py --audio speech.wav [--shots DIR]

audio 用一段带停顿的真实语音（Silero 需要真的人声），例如 silero-vad 仓库的
tests/data/test.wav。
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.request

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_openai import FakeOpenAI  # noqa: E402  pylint: disable=wrong-import-position

ROOT = Path(__file__).resolve().parents[2]

PAIRS = [
    ('我先说一下这周的进度，后端已经全部上线了。',
     'Let me start with this week\'s progress: the backend is fully live.'),
    ('That sounds great. What about the mobile release?', '听起来很棒。移动端发布情况如何？'),
    ('移动端还在等审核，预计下周二能通过。',
     'Mobile is still waiting on review, and should clear by next Tuesday.'),
    ('Okay, then let\'s keep the launch on Friday.', '好的，那我们维持周五发布。'),
    ('没问题，我这边 MeetingEZ 的文档今天写完。',
     'No problem, I\'ll finish the MeetingEZ docs today.'),
]
SCRIPT = [pair[0] for pair in PAIRS]
TRANSLATIONS = {source: target for source, target in PAIRS}


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def wait_for_http(url, timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            urllib.request.urlopen(url, timeout=1).read()
            return
        except Exception:  # pylint: disable=broad-exception-caught
            time.sleep(0.2)
    raise RuntimeError(f'{url} 没有启动')


class Harness:
    """假 OpenAI + 真实 gunicorn。"""

    def __init__(self, access_code=''):
        self.fake = FakeOpenAI(SCRIPT, TRANSLATIONS)
        fake_port = free_port()
        threading.Thread(
            target=lambda: self.fake.app.run(port=fake_port, threaded=True),
            daemon=True).start()
        time.sleep(0.5)

        self.port = free_port()
        self.base = f'http://127.0.0.1:{self.port}'
        self.data_dir = tempfile.mkdtemp(prefix='live-e2e-')
        env = {
            **os.environ,
            'OPENAI_API_KEY': 'sk-fake',
            'OPENAI_BASE_URL': f'http://127.0.0.1:{fake_port}/v1',
            'LIVE_DATA_DIR': self.data_dir,
            'ACCESS_CODE': access_code,
            'PORT': str(self.port),
            'HOST': '127.0.0.1',
            'MEETINGS_DIR': str(Path(self.data_dir) / 'meetings'),
        }
        self.server = subprocess.Popen([sys.executable, '-m', 'gunicorn', 'run:app'],
                                       cwd=ROOT,
                                       env=env,
                                       stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL)
        wait_for_http(f'{self.base}/health')

    def close(self):
        self.server.send_signal(signal.SIGTERM)
        started = time.time()
        self.server.wait(timeout=20)
        print(f'gunicorn 退出用时 {time.time() - started:.1f}s')
        shutil.rmtree(self.data_dir, ignore_errors=True)


def create_room(page, base, title='产品周会', languages=('zh', 'en'), terms=''):
    page.goto(f'{base}/realtime')
    page.fill('input[name="title"]', title)
    page.select_option('#languageA', languages[0])
    page.select_option('#languageB', languages[1])
    if terms:
        page.fill('textarea[name="terms"]', terms)
    page.click('#setupSubmit')
    page.wait_for_url('**/live/**')
    page.wait_for_selector('#panelSources:not([hidden])')
    assert 'k=' not in page.url, 'key 应当立刻从地址栏移除'
    return page.url


def connect_mic(page, label):
    page.fill('#sourceLabel', label)
    page.click('#btnAddSource')


def rows(page):
    return page.evaluate(
        """() => [...document.querySelectorAll('.lv-row')].map((row) => ({
        source: row.querySelector('.lv-source').textContent,
        lanes: [...row.querySelectorAll('.lv-cell')].map((cell) =>
            (cell.querySelector('.lv-text').textContent + cell.querySelector('.lv-tail').textContent).trim()),
        live: row.classList.contains('lv-live'),
        done: row.classList.contains('lv-done'),
    }))""")


def wait_rows(page, count, timeout=90):
    deadline = time.time() + timeout
    while time.time() < deadline:
        current = [row for row in rows(page) if row['done'] and all(row['lanes'])]
        if len(current) >= count:
            return current
        page.wait_for_timeout(250)
    raise AssertionError(
        f'等待 {count} 行定稿超时，当前: {json.dumps(rows(page), ensure_ascii=False)}')


def assert_bilingual(row):
    assert all(row['lanes']), f'两栏都应有内容: {row}'
    assert '⟦' not in row['lanes'][0] and '⟦' not in row['lanes'][1], f'翻译未走词典: {row}'


def assert_script_order(final):
    """每一行都是上一行的下一句（台词循环播放）：既没有重复，也没有丢句。"""
    order = [source for source, _ in PAIRS]
    english = {target: source for source, target in PAIRS}

    def index_of(row):
        for lane in row['lanes']:
            if lane in order:
                return order.index(lane)
            if lane in english:
                return order.index(english[lane])
        raise AssertionError(f'不认识这一行: {row}')

    indexes = [index_of(row) for row in final]
    for current, following in zip(indexes, indexes[1:]):
        assert following == (current + 1) % len(order), f'顺序不对: {indexes}'


# ---- 场景 ----


def test_single_source_alternating_languages(ctx, harness, shots):
    """一个共用麦克风，两种语言来回说。观看者不需要 key。"""
    host = ctx.new_page()
    errors = []
    host.on('pageerror', lambda exc: errors.append(str(exc)))
    url = create_room(host, harness.base, terms='MeetingEZ | Meeting EZ | 迷听易')
    connect_mic(host, '会议室')
    host.wait_for_selector(
        '.lv-pill[data-status="listening"], .lv-pill[data-status="speaking"]',
        timeout=30000)

    # 观看者的界面跟随浏览器语言：扫码进来的人可能不读中文。
    english = ctx.browser.new_context(locale='en-US').new_page()
    english.goto(url)
    assert english.inner_text('#btnShare') == 'Share'
    assert english.evaluate('document.documentElement.lang') == 'en'
    english.close()

    viewer = ctx.browser.new_context(locale='zh-CN',
                                     viewport={
                                         'width': 390,
                                         'height': 780
                                     },
                                     device_scale_factor=2).new_page()
    viewer.goto(url)
    final = wait_rows(host, 3)
    for row in final:
        assert_bilingual(row)
    assert final[0]['lanes'][0] == PAIRS[0][0], final[0]
    assert final[0]['lanes'][1] == PAIRS[0][1], final[0]
    # 第二句是英文：原文进第二栏，译文进第一栏，顺序不乱。
    assert final[1]['lanes'][1] == PAIRS[1][0] and final[1]['lanes'][0] == PAIRS[1][
        1], final[1]

    # 观看者看到同样的内容，但没有音源控件。
    viewer_rows = wait_rows(viewer, 3)
    assert viewer_rows[0]['lanes'] == final[0]['lanes']
    assert viewer.is_hidden('#btnSources') and viewer.is_hidden('#btnEnd')

    # 走的是真实音频：Silero 真的加载了，音频真的到了对端。
    # 取收到音频最多的连接：这段音频里有很长的连续语音，而假服务一句话说完就不再出字，
    # 可能触发“有人说话却没有输出”的连接重建。
    session = max(harness.fake.sessions.values(), key=lambda item: item.audio_frames)
    assert session.audio_frames > 50, f'音频帧太少: {session.audio_frames}'
    assert 'input_audio_buffer.commit' in session.events
    host.click('#btnSources')
    status = host.inner_text('.lv-source-row small')
    assert '降级' not in status, f'Silero 没有加载成功: {status}'
    host.click('[data-close-panel]')

    config = harness.fake.secret_configs[0]
    transcription = config['audio']['input']['transcription']
    assert transcription['model'] == 'gpt-live-transcribe'
    assert transcription['keywords'] == ['MeetingEZ'], '别名不能作为 keywords 下发'
    assert transcription['languages'] == ['zh', 'en']
    assert config['audio']['input']['noise_reduction'] == {'type': 'far_field'}

    names = [
        body['text']['format']['name'] for body in harness.fake.response_requests
        if 'text' in body
    ]
    assert 'polished_caption' in names, '有术语表时应当走术语校正'
    translate = harness.fake.response_requests[0]
    assert translate['model'] == 'gpt-6-luna' and translate['store'] is False
    assert translate['reasoning'] == {'effort': 'none'}

    if shots:
        host.wait_for_timeout(500)
        host.screenshot(path=f'{shots}/desktop-captions.png')
        viewer.screenshot(path=f'{shots}/mobile-captions.png')
        host.click('#btnShare')
        host.wait_for_timeout(400)
        host.screenshot(path=f'{shots}/desktop-share.png')
        host.click('#panelShare [data-close-panel]')

    # 观看者切到单语言视图。
    viewer.click('#viewToggle button[data-view="1"]')
    assert viewer.is_hidden('.lv-cell[data-lane="0"]')
    assert viewer.is_visible('.lv-cell[data-lane="1"]')

    # 结束会议：字幕仍在，能导出。
    host.on('dialog', lambda dialog: dialog.accept())
    host.click('#btnEnd')
    viewer.wait_for_selector('#endedBanner:not([hidden])', timeout=15000)
    room_id = url.rsplit('/', 1)[-1]
    with urllib.request.urlopen(
            f'{harness.base}/api/live/rooms/{room_id}/export.txt') as resp:
        text = resp.read().decode('utf-8')
    assert PAIRS[0][0] in text and PAIRS[0][1] in text
    assert not errors, errors
    host.close()
    viewer.close()


def test_two_sources_cross_talk(browser, harness, shots):
    """两台设备的麦克风听到同一段声音：每句只显示一次，也只翻译一次。"""
    host_ctx = browser.new_context(locale='zh-CN',
                                   viewport={
                                       'width': 1280,
                                       'height': 800
                                   })
    host = host_ctx.new_page()
    url = create_room(host, harness.base, title='跨会议室周会')
    room_id = url.rsplit('/', 1)[-1]
    key = host.evaluate(f"localStorage.getItem('meetingez.live.key.{room_id}')")

    second_ctx = browser.new_context(locale='zh-CN',
                                     viewport={
                                         'width': 1280,
                                         'height': 800
                                     })
    second = second_ctx.new_page()
    second.goto(f'{url}?k={key}')
    second.wait_for_selector('#panelSources:not([hidden])')
    assert 'k=' not in second.url

    before = len(harness.fake.response_requests)
    harness.fake.cross_talk = True
    connect_mic(host, '北京')
    connect_mic(second, '东京')
    final = wait_rows(host, 3)
    host.wait_for_timeout(1000)
    current = rows(host)
    texts = [row['lanes'][0] + row['lanes'][1] for row in current if not row['live']]
    assert len(texts) == len(
        set(texts)), f'重复的字幕: {json.dumps(current, ensure_ascii=False)}'
    for row in final:
        assert_bilingual(row)

    # 两边都连着。
    assert len(harness.fake.active_sessions()) >= 2
    pills = host.evaluate("document.querySelectorAll('.lv-pill').length")
    assert pills == 2, f'应显示两个音源: {pills}'
    fragments = [
        body['input'] for body in harness.fake.response_requests[before:]
        if body.get('stream')
    ]
    new_fragments = [item.split('<new_fragment>')[1] for item in fragments]
    if len(new_fragments) != len(set(new_fragments)):
        path = Path(harness.data_dir) / room_id / 'segments.jsonl'
        print('诊断 segments:', path.read_text(encoding='utf-8') if path.exists() else '')
        print('诊断 commits:', harness.fake.commits[-14:])
        print('诊断 rows:', json.dumps(rows(host), ensure_ascii=False))
    assert len(new_fragments) == len(set(new_fragments)), f'重复翻译: {new_fragments}'

    if shots:
        host.screenshot(path=f'{shots}/desktop-two-sources.png')

    host.on('dialog', lambda dialog: dialog.accept())
    host.click('#btnEnd')
    second.wait_for_selector('#endedBanner:not([hidden])', timeout=15000)
    harness.fake.cross_talk = False
    host_ctx.close()
    second_ctx.close()


# 无头浏览器弹不出标签页选择框。用 getUserMedia 的假音频加一条画布画面冒充“选中的
# 标签页”，getDisplayMedia 之后的路径（停掉画面、两路管线并存）都是真的。
TAB_CAPTURE_STUB = """
(() => {
    window.__displayCalls = [];
    window.__contexts = [];
    window.__cancelNextShare = false;
    const Original = window.AudioContext;
    window.AudioContext = class extends Original {
        constructor(...args) {
            super(...args);
            window.__contexts.push(this);
        }
    };
    navigator.mediaDevices.getDisplayMedia = async (constraints) => {
        window.__displayCalls.push({
            video: constraints.video,
            audio: constraints.audio,
            selfBrowserSurface: constraints.selfBrowserSurface,
            hasController: Boolean(constraints.controller),
        });
        if (window.__cancelNextShare) {
            window.__cancelNextShare = false;
            throw new DOMException('Permission denied', 'NotAllowedError');
        }
        const audio = await navigator.mediaDevices.getUserMedia({
            audio: { echoCancellation: false, noiseSuppression: false, autoGainControl: false }
        });
        const canvas = document.createElement('canvas');
        canvas.width = 2;
        canvas.height = 2;
        canvas.getContext('2d').fillRect(0, 0, 2, 2);
        window.__displayVideo = canvas.captureStream(1).getVideoTracks()[0];
        return new MediaStream([window.__displayVideo, ...audio.getAudioTracks()]);
    };
})();
"""


def choose_kind(page, kind):
    page.click(f'.lv-choice label:has(input[value="{kind}"])')


def test_tab_and_mic_on_one_page(browser, harness, shots):
    """同一个页面同时采集会议标签页和本机麦克风，两路并存、互不干扰，然后返回控制台。"""
    context = browser.new_context(locale='zh-CN',
                                  viewport={
                                      'width': 1280,
                                      'height': 800
                                  })
    context.add_init_script(TAB_CAPTURE_STUB)
    page = context.new_page()
    errors = []
    page.on('pageerror', lambda exc: errors.append(str(exc)))
    dialogs = []

    def on_dialog(dialog):
        dialogs.append(dialog.type)
        dialog.accept()

    page.on('dialog', on_dialog)
    url = create_room(page, harness.base, title='线上线下周会')
    room_id = url.rsplit('/', 1)[-1]
    assert page.is_visible('#btnBack'), '主持人应当看到返回按钮'
    assert page.get_attribute('#btnBack', 'href') == '/', '快速会议回控制台首页'

    # 取消共享：没登记成音源，已经创建的 AudioContext 要关掉。
    choose_kind(page, 'tab')
    page.evaluate('window.__cancelNextShare = true')
    page.click('#btnAddSource')
    page.wait_for_selector('#sourceError:not([hidden])')
    assert page.evaluate("window.__contexts.every((ctx) => ctx.state === 'closed')"), \
        '取消共享后 AudioContext 应当关闭'
    assert not page.evaluate("document.querySelectorAll('.lv-source-row').length")

    harness.fake.cross_talk = True
    page.fill('#sourceLabel', '线上')
    page.click('#btnAddSource')
    page.wait_for_selector('#panelSources[hidden]', state='attached', timeout=30000)
    call = page.evaluate('window.__displayCalls.at(-1)')
    assert call['selfBrowserSurface'] == 'exclude', call
    assert call['audio']['suppressLocalAudioPlayback'] is False, call
    assert call['video'] == {'displaySurface': 'browser'}, call
    assert call['hasController'], call
    assert page.evaluate("window.__displayVideo.readyState") == 'ended', '画面应当立刻停掉'
    assert '麦克风' in page.inner_text('#toast'), page.inner_text('#toast')

    # 再接麦克风：表单已经切到麦克风，回声消除默认打开。
    page.click('#btnSources')
    assert page.is_checked('input[name="sourceKind"][value="mic"]')
    assert page.is_checked('#micEcho'), '同一台设备在采集标签页时应默认开启回声消除'
    assert page.is_visible('#micEchoHint')
    page.select_option('#micPreset', 'headset')
    assert not page.is_checked('#micEcho'), '耳麦不需要回声消除'
    page.select_option('#micPreset', 'room')
    connect_mic(page, '会议室')
    page.wait_for_selector('#panelSources[hidden]', state='attached', timeout=30000)
    page.wait_for_function("""() => document.querySelectorAll(
            '.lv-pill[data-status="listening"], .lv-pill[data-status="speaking"]').length === 2""",
                           timeout=30000)
    assert len(harness.fake.active_sessions()) >= 2

    final = wait_rows(page, 3)
    page.wait_for_timeout(1000)
    current = rows(page)
    texts = [row['lanes'][0] + row['lanes'][1] for row in current if not row['live']]
    assert len(texts) == len(
        set(texts)), f'重复的字幕: {json.dumps(current, ensure_ascii=False)}'
    for row in final:
        assert_bilingual(row)
    labels = page.evaluate(
        "[...document.querySelectorAll('.lv-source-row strong')].map((n) => n.textContent)"
    )
    assert sorted(labels) == ['会议室', '线上'], labels
    if shots:
        page.screenshot(path=f'{shots}/desktop-tab-and-mic.png')

    # 只看字幕的人没有返回按钮。
    viewer_ctx = browser.new_context(locale='zh-CN')
    viewer = viewer_ctx.new_page()
    viewer.goto(url)
    viewer.wait_for_function("document.title.startsWith('线上线下周会')")
    assert not viewer.is_visible('#btnBack')
    viewer_ctx.close()

    # 返回：确认一次，两个音源正常停掉，会议不结束。
    page.click('#btnBack')
    page.wait_for_url(f'{harness.base}/', timeout=30000)
    assert dialogs == ['confirm'], dialogs
    with urllib.request.urlopen(f'{harness.base}/api/live/rooms/{room_id}') as response:
        snapshot = json.loads(response.read())
    assert snapshot['state']['status'] == 'open', snapshot['state']['status']
    assert all(source['stopped'] for source in snapshot['state']['sources']), \
        snapshot['state']['sources']
    assert not errors, errors
    harness.fake.cross_talk = False
    context.close()


def test_session_rotation(browser, harness):
    """session 接近 60 分钟上限：先建新连接，再切过去，字幕不中断、不重复。"""
    context = browser.new_context(locale='zh-CN')
    page = context.new_page()
    harness.fake.session_lifetime = 305  # 再过约 5 秒就进入提前轮换窗口
    try:
        create_room(page, harness.base, title='轮换')
        started = set(harness.fake.sessions)
        connect_mic(page, '会议室')
        page.wait_for_selector(
            '.lv-pill[data-status="listening"], .lv-pill[data-status="speaking"]',
            timeout=30000)
        harness.fake.session_lifetime = 3000

        deadline = time.time() + 60
        first = None
        while time.time() < deadline:
            mine = [
                session for secret, session in harness.fake.sessions.items()
                if secret not in started
            ]
            if first is None and mine:
                first = mine[0]
            if len(mine) >= 2 and mine[1].channel is not None:
                switched = 'input_audio_buffer.clear' in mine[1].events
                if switched:
                    break
            page.wait_for_timeout(250)
        else:
            raise AssertionError('没有发生轮换')

        final = wait_rows(page, 3)
        assert_script_order(final)
        page.wait_for_timeout(9000)
        deadline = time.time() + 10
        while time.time() < deadline and not first.closed:
            page.wait_for_timeout(250)
        assert first.closed, '旧连接应当在排空后关闭'
    finally:
        harness.fake.session_lifetime = 3000
        context.close()


def test_reconnect_after_connection_loss(browser, harness):
    """连接被切断：自动重连，字幕继续，已说的话不丢。"""
    context = browser.new_context()
    page = context.new_page()
    create_room(page, harness.base, title='断线')
    started = set(harness.fake.sessions)
    connect_mic(page, '会议室')
    wait_rows(page, 1)
    secret = next(s for s in harness.fake.sessions if s not in started)
    before = len(rows(page))
    harness.fake.kill_session(secret)
    # 连接断开后 ICE 超时可能要 15~30 秒；重连上之后继续出字幕。
    deadline = time.time() + 75
    while time.time() < deadline:
        new_sessions = [
            session for key, session in harness.fake.sessions.items()
            if key not in started and key != secret and session.channel is not None
        ]
        if new_sessions and len(rows(page)) > before:
            break
        page.wait_for_timeout(500)
    else:
        raise AssertionError(f'没有恢复: {json.dumps(rows(page), ensure_ascii=False)}')
    context.close()


def submit_access_code(page, code):
    page.fill('input[name="access_code"]', code)
    page.click('button[type="submit"]')


def test_access_code_gate(browser):
    """配置了访问码：观看和接入都要先登录，扫码进来的人输完访问码回到这场会议。"""
    code = 'meeting-secret'
    harness = Harness(access_code=code)
    host = browser.new_context()
    viewer_context = browser.new_context()
    contributor_context = browser.new_context()
    try:
        page = host.new_page()
        page.goto(f'{harness.base}/realtime')
        assert '/login' in page.url, page.url
        submit_access_code(page, code)
        page.wait_for_url(f'{harness.base}/')
        room_url = create_room(page, harness.base, title='受保护')
        room_id = room_url.rsplit('/', 1)[-1]
        key = page.evaluate(f"localStorage.getItem('meetingez.live.key.{room_id}')")
        assert key, '创建者应当持有 room key'

        # 观看者：没有访问码什么都拿不到。
        api = viewer_context.request
        for path in (f'/api/live/rooms/{room_id}', f'/api/live/rooms/{room_id}/stream',
                     f'/api/live/rooms/{room_id}/export.txt'):
            status = api.get(f'{harness.base}{path}').status
            assert status == 401, (path, status)
        viewer = viewer_context.new_page()
        viewer.goto(room_url)
        assert '/login?next=' in viewer.url, viewer.url
        assert viewer.locator('.lv-page').count() == 0
        submit_access_code(viewer, 'wrong-code')
        viewer.wait_for_selector('.login-error')
        assert '/login?next=' in viewer.url, '输错后还要能回到会议'
        submit_access_code(viewer, code)
        viewer.wait_for_url(room_url)
        assert viewer.locator('#btnSources').is_hidden(), '只读观看者不能接入音源'

        connect_mic(page, '会议室')
        assert_bilingual(wait_rows(viewer, 1)[0])

        # 其他设备的音源链接：登录后 key 还在，并且从地址栏去掉。
        contributor = contributor_context.new_page()
        contributor.goto(f'{room_url}?k={key}')
        assert '/login?next=' in contributor.url, contributor.url
        submit_access_code(contributor, code)
        contributor.wait_for_url(room_url)
        contributor.wait_for_selector('#btnSources:not([hidden])')

        # 登录中途失效：音源上报被拒，回到登录页，登录后回到会议。
        host.clear_cookies()
        page.wait_for_url('**/login?next=**', timeout=60000)
        submit_access_code(page, code)
        page.wait_for_url(room_url)
        page.wait_for_selector('#btnSources:not([hidden])')
    finally:
        for context in (host, viewer_context, contributor_context):
            context.close()
        harness.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--audio', required=True)
    parser.add_argument('--shots', default='')
    parser.add_argument('--only', default='', help='只跑名字包含这个字符串的场景')
    args = parser.parse_args()
    if args.shots:
        os.makedirs(args.shots, exist_ok=True)

    harness = Harness()
    failures = 0
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(args=[
                '--use-fake-ui-for-media-stream',
                '--use-fake-device-for-media-stream',
                f'--use-file-for-fake-audio-capture={args.audio}',
                '--autoplay-policy=no-user-gesture-required',
            ])
            scenarios = [
                ('single_source_alternating_languages',
                 lambda: test_single_source_alternating_languages(
                     browser.new_context(viewport={
                         'width': 1280,
                         'height': 800
                     }), harness, args.shots)),
                ('two_sources_cross_talk',
                 lambda: test_two_sources_cross_talk(browser, harness, args.shots)),
                ('tab_and_mic_on_one_page',
                 lambda: test_tab_and_mic_on_one_page(browser, harness, args.shots)),
                ('session_rotation', lambda: test_session_rotation(browser, harness)),
                ('reconnect_after_connection_loss',
                 lambda: test_reconnect_after_connection_loss(browser, harness)),
                ('access_code_gate', lambda: test_access_code_gate(browser)),
            ]
            for name, scenario in scenarios:
                if args.only and args.only not in name:
                    continue
                started = time.time()
                try:
                    scenario()
                    print(f'ok   {name} ({time.time() - started:.1f}s)', flush=True)
                except Exception:  # pylint: disable=broad-exception-caught
                    failures += 1
                    print(f'FAIL {name}', flush=True)
                    traceback.print_exc()
                finally:
                    # 失败的场景留下的音源不能影响下一个场景。
                    for context in list(browser.contexts):
                        context.close()
                    harness.fake.cross_talk = False
            browser.close()
    finally:
        harness.close()
    print(f'\n失败 {failures} 个场景')
    sys.exit(1 if failures else 0)


if __name__ == '__main__':
    main()
