"""实时房间的 Flask 路由。

两层权限：

- 配置了 ACCESS_CODE 时，本蓝图的所有页面和接口都要先登录，和控制台是同一道门。
  没有例外，观看字幕也要访问码。
- room key 单独生成，持有者才能增删音源、签发 client secret、上报转写。签发 secret
  会产生费用，只看字幕的人不该有这个能力。
"""
import hmac
from io import BytesIO
import json
import logging
import os
from pathlib import Path
import threading
import time
from typing import Optional
from urllib.parse import quote

from flask import (Blueprint, Response, abort, current_app, jsonify, redirect,
                   render_template, request, session, stream_with_context, url_for)

from app.live import export
from app.live.glossary import Term, parse_terms_text
from app.live.langs import LANGUAGES, normalize_language
from app.live.openai_session import (OpenAISessionError, build_session_config,
                                     exchange_sdp, mint_client_secret)
from app.live.hub import Hub, HubUnavailable
from app.live.room import Room, RoomClosed
from app.live.settings import LiveSettings
from app.workspace_service import NO_PROJECT_ID, build_context_pack, resolve_meeting_dir

logger = logging.getLogger('meeting_agent.live.routes')

live_bp = Blueprint('live', __name__)

_HUB_KEY = 'live_hub'
_hub_init_lock = threading.Lock()
_SSE_HEARTBEAT_SECONDS = 15.0
_MAX_EVENTS_PER_POST = 200
# 每个观看者占一个线程。给音源上报和页面请求留出余量：观看的人再多，也不能让字幕的
# 来源被饿死。默认值与 gunicorn.conf.py 的 100 线程对应。
_MAX_VIEWERS = int(os.getenv('LIVE_MAX_VIEWERS', '80'))
_viewers_lock = threading.Lock()
_viewers = 0
_VALID_KINDS = {'mic', 'tab', 'app'}
_VALID_PRESETS = {'room', 'headset', 'digital'}


def write_meeting_transcript(room: Room) -> Optional[Path]:
    """项目会议结束后，把字幕写进会议目录。

    同一会议可能开过多次房间，已存在的文件属于用户数据，绝不覆盖。
    """
    if not room.project_id or room.project_id == NO_PROJECT_ID or not room.meeting_dir:
        return None
    _, _, meeting_dir = resolve_meeting_dir(room.project_id, room.meeting_dir)
    target = meeting_dir / 'realtime_transcript.json'
    if target.exists():
        target = meeting_dir / f'realtime_transcript_{room.id}.json'
    temp = target.with_suffix('.json.tmp')
    temp.write_text(export.to_json(room.state(), room.records()), encoding='utf-8')
    temp.replace(target)
    logger.info('实时字幕已写入 %s', target)
    return target


def get_hub() -> Hub:
    """取当前 app 的 Hub，首次使用时创建。"""
    extensions = current_app.extensions
    if _HUB_KEY not in extensions:
        with _hub_init_lock:
            if _HUB_KEY not in extensions:
                extensions[_HUB_KEY] = Hub(LiveSettings.from_env(),
                                           on_room_finished=write_meeting_transcript)
    return extensions[_HUB_KEY]


def _error(message: str, status: int):
    return jsonify({'error': message}), status


@live_bp.before_request
def require_access():
    """登录后回到原来的会议页（包括 ?k=），否则扫码进来的人会被带去控制台。"""
    if not os.getenv('ACCESS_CODE', '').strip() or session.get('authenticated'):
        return None
    if request.path.startswith('/api/'):
        return _error('Unauthorized', 401)
    return redirect(url_for('main.login', next=request.full_path.rstrip('?')))


def _room_or_404(room_id: str) -> Room:
    room = get_hub().get_room(room_id)
    if room is None:
        abort(404)
    return room


def _authorized_key(room: Room) -> bool:
    provided = request.headers.get('X-Live-Key') or request.args.get('k') or ''
    return hmac.compare_digest(provided.encode('utf-8'), room.key.encode('utf-8'))


def _contributor_room(room_id: str) -> Room:
    room = _room_or_404(room_id)
    if not _authorized_key(room):
        abort(403)
    return room


@live_bp.errorhandler(HubUnavailable)
def _handle_hub_unavailable(exc):
    logger.error('%s', exc)
    return _error(str(exc), 503)


@live_bp.errorhandler(RoomClosed)
def _handle_room_closed(_exc):
    return _error('会议已结束', 409)


@live_bp.errorhandler(OpenAISessionError)
def _handle_openai_error(exc):
    logger.warning('OpenAI 调用失败: %s', exc)
    return _error(str(exc), exc.status)


# ---- 页面 ----


def console_url(project_id: str = '') -> str:
    """离开会议室回到哪里：项目会议回到该项目的会议列表，其他回控制台首页。"""
    base = url_for('main.index')
    if not project_id or project_id == NO_PROJECT_ID:
        return base
    return f"{base}#project/{quote(project_id, safe='')}/meetings"


@live_bp.route('/live/<room_id>')
def live_page(room_id):
    """会议字幕页。带有效 k 时是可以添加音源的贡献者视图，否则是只读观看。"""
    room = _room_or_404(room_id)
    return render_template('live.html',
                           room_id=room.id,
                           back_url=console_url(room.project_id),
                           access_protected=bool(os.getenv('ACCESS_CODE', '').strip()))


# ---- 房间 ----


def _load_project_context(project_id: str, codes: list[str]) -> dict:
    if not project_id or project_id == NO_PROJECT_ID:
        return {}
    try:
        return build_context_pack(project_id, codes[0],
                                  codes[1] if len(codes) > 1 else '',
                                  'bilingual' if len(codes) > 1 else 'single_primary')
    except Exception:  # pylint: disable=broad-exception-caught
        # 项目文件有问题不该拦住开会：没有术语表只是字幕差一点。
        logger.exception('加载项目上下文失败 project=%s', project_id)
        return {}


@live_bp.route('/api/live/rooms', methods=['POST'])
def create_room():
    """创建房间。"""
    if not request.is_json:
        return _error('需要 JSON 请求体', 415)
    data = request.get_json() or {}

    codes: list[str] = []
    for raw in data.get('languages') or []:
        code = normalize_language(raw)
        if code and code not in codes:
            codes.append(code)
    if not 1 <= len(codes) <= 2:
        return _error('需要 1~2 种不同的会议语言', 400)

    project_id = (data.get('projectId') or '').strip()
    pack = _load_project_context(project_id, codes)
    terms = [
        Term(item.get('canonical', ''), item.get('aliases', []))
        for item in pack.get('glossaryEntries', [])
    ] + parse_terms_text(data.get('terms'))

    room = get_hub().create_room(title=(data.get('title') or '').strip()[:120]
                                 or '实时会议',
                                 languages=codes,
                                 prompt=pack.get('realtimePrompt', ''),
                                 keywords=pack.get('realtimeKeywords', []),
                                 terms=terms,
                                 background=pack.get('backgroundSummary', ''),
                                 project_id=project_id,
                                 meeting_dir=(data.get('meetingDir') or '').strip())
    return jsonify({'id': room.id, 'key': room.key, 'state': room.state()}), 201


@live_bp.route('/api/live/rooms/<room_id>')
def room_snapshot(room_id):
    """房间全量状态。带 k 时顺带告知该 key 是否有效，前端据此决定显示哪些控件。"""
    room = _room_or_404(room_id)
    payload = room.snapshot(0)
    payload['canContribute'] = _authorized_key(room)
    return jsonify(payload)


@live_bp.route('/api/live/rooms/<room_id>/stream')
def room_stream(room_id):
    """SSE 推送。断线后 EventSource 带 Last-Event-ID 自动续传。"""
    global _viewers  # pylint: disable=global-statement
    room = _room_or_404(room_id)
    raw_since = request.headers.get('Last-Event-ID') or request.args.get('since') or '0'
    try:
        since = max(0, int(raw_since))
    except ValueError:
        since = 0

    def generate(cursor: int):
        yield 'retry: 2000\n\n'
        while True:
            # cursor=0 是全新连接，即使房间还没有任何变化，也先把状态发过去。
            payload = (room.snapshot(0) if cursor == 0 else room.wait_changes(
                cursor, _SSE_HEARTBEAT_SECONDS))
            if payload is None:
                yield ': ping\n\n'
                continue
            cursor = max(payload['rev'], 1)
            body = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
            yield f'id: {cursor}\ndata: {body}\n\n'

    with _viewers_lock:
        if _viewers >= _MAX_VIEWERS:
            logger.warning('观看连接数已达上限 %d', _MAX_VIEWERS)
            return _error('观看人数已满', 503)
        _viewers += 1

    def release():
        global _viewers  # pylint: disable=global-statement
        with _viewers_lock:
            _viewers -= 1

    response = Response(stream_with_context(generate(since)),
                        mimetype='text/event-stream',
                        headers={
                            'Cache-Control': 'no-cache',
                            'X-Accel-Buffering': 'no',
                        })
    response.call_on_close(release)
    return response


@live_bp.route('/api/live/rooms/<room_id>/end', methods=['POST'])
def end_room(room_id):
    """结束会议。"""
    room = _contributor_room(room_id)
    room.end()
    return jsonify({'ok': True})


@live_bp.route('/api/live/rooms/<room_id>/export.<fmt>')
def export_room(room_id, fmt):
    """导出字幕。"""
    room = _room_or_404(room_id)
    records = room.records()
    state = room.state()
    if fmt == 'txt':
        body, mimetype = export.to_txt(state, records), 'text/plain; charset=utf-8'
    elif fmt == 'vtt':
        body, mimetype = export.to_vtt(state, records), 'text/vtt; charset=utf-8'
    elif fmt == 'json':
        body, mimetype = export.to_json(state,
                                        records), 'application/json; charset=utf-8'
    else:
        abort(404)
    stamp = time.strftime('%Y%m%d-%H%M', time.localtime(state['startedAt']))
    filename = f'meetingez-{stamp}.{fmt}'
    return Response(
        body,
        mimetype=mimetype,
        headers={'Content-Disposition': f'attachment; filename="{filename}"'})


@live_bp.route('/api/live/qr.svg')
def join_qr():
    """把加入链接画成二维码，投影上一放，大家扫码就能看字幕。"""
    text = (request.args.get('text') or '').strip()
    if not text or len(text) > 512 or '/live/' not in text:
        abort(400)
    import segno  # pylint: disable=import-outside-toplevel
    buffer = BytesIO()
    segno.make(text, error='m').save(buffer,
                                     kind='svg',
                                     scale=6,
                                     border=2,
                                     dark='#0b1020',
                                     light='#ffffff')
    return Response(buffer.getvalue(), mimetype='image/svg+xml')


# ---- 音源 ----


@live_bp.route('/api/live/rooms/<room_id>/sources', methods=['POST'])
def add_source(room_id):
    """注册音源。"""
    room = _contributor_room(room_id)
    data = request.get_json(silent=True) or {}
    kind = data.get('kind') if data.get('kind') in _VALID_KINDS else 'mic'
    preset = data.get('preset') if data.get('preset') in _VALID_PRESETS else 'room'
    try:
        source = room.add_source(data.get('label') or '', kind, preset)
    except ValueError as exc:
        return _error(str(exc), 400)
    return jsonify({'id': source.id, 'label': source.label}), 201


@live_bp.route('/api/live/rooms/<room_id>/sources/<source_id>', methods=['DELETE'])
def remove_source(room_id, source_id):
    """移除音源。"""
    room = _contributor_room(room_id)
    room.remove_source(source_id)
    return jsonify({'ok': True})


@live_bp.route('/api/live/rooms/<room_id>/sources/<source_id>/secret', methods=['POST'])
def source_secret(room_id, source_id):
    """签发该音源的 client secret。session 配置由服务端决定，浏览器改不了。"""
    room = _contributor_room(room_id)
    room_source = room.sources.get(source_id)
    if room_source is None:
        return _error('音源不存在', 404)
    if room.status != 'open':
        return _error('会议已结束', 409)
    settings = get_hub().settings
    config = build_session_config(settings,
                                  room.codes,
                                  prompt=room.prompt,
                                  keywords=room.keywords
                                  + [term.canonical for term in room.terms_input],
                                  preset=room_source.preset)
    return jsonify(mint_client_secret(settings, config))


@live_bp.route('/api/live/rooms/<room_id>/sdp', methods=['POST'])
def source_sdp(room_id):
    """代理 WebRTC SDP 交换。"""
    _contributor_room(room_id)
    secret = (request.headers.get('X-OpenAI-Client-Secret') or '').strip()
    offer = request.get_data(as_text=True) or ''
    if not secret or not offer.strip():
        return _error('缺少 client secret 或 SDP offer', 400)
    answer = exchange_sdp(get_hub().settings, secret, offer)
    return Response(answer, mimetype='application/sdp')


@live_bp.route('/api/live/rooms/<room_id>/sources/<source_id>/events', methods=['POST'])
def source_events(room_id, source_id):
    """音源上报转写事件（批量）。"""
    room = _contributor_room(room_id)
    data = request.get_json(silent=True) or {}
    events = data.get('events')
    if not isinstance(events, list):
        return _error('events 必须是数组', 400)
    try:
        room.ingest(source_id, events[:_MAX_EVENTS_PER_POST])
    except KeyError:
        return _error('音源不存在', 404)
    return jsonify({'rev': room.rev})


def language_options() -> list[dict]:
    """给设置页的语言下拉选项。"""
    return [{'code': code, 'label': lang.label} for code, lang in LANGUAGES.items()]
