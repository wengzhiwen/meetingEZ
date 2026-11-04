"""OpenAI Realtime transcription session：配置、client secret 签发、SDP 交换。

每个音源一路 session。这里的约束都来自模型能力：

- gpt-live-transcribe 不支持 server_vad / semantic_vad，turn_detection 不下发，
  由浏览器侧 VAD 发 ``input_audio_buffer.commit``。
- languages 只放真正会说的语言：提示错了反而会把词转写成错误的文字系统。
- 一条 keyword 含有 ``<``、``>``、换行就会让整个请求被拒，必须先过滤。
- noise_reduction 按音源类型选：会议室麦 far_field、耳麦 near_field；标签页和系统
  音频已经是干净的数字信号，关闭。
"""
from typing import Iterable, Optional

import requests

from app.live.langs import LANGUAGES, normalize_language
from app.live.settings import LiveSettings

KEYWORDS_LIMIT = 100
PROMPT_LIMIT = 1200

# 音源预设 -> noise_reduction 配置
NOISE_PROFILES = {
    'room': {
        'type': 'far_field'
    },
    'headset': {
        'type': 'near_field'
    },
    'digital': None,
}


class OpenAISessionError(Exception):
    """调用 OpenAI 失败，status 是可以原样转给前端的 HTTP 状态码。"""

    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


def normalize_keyword_list(values, limit: int = KEYWORDS_LIMIT) -> list[str]:
    """清洗 keywords：去空白、去重（大小写不敏感）、保序、限量、隔离坏词条。"""
    if not values:
        return []
    if isinstance(values, str):
        values = values.replace('\n', ',').split(',')
    keywords: list[str] = []
    seen: set[str] = set()
    for raw in values:
        keyword = str(raw or '').strip()
        if not keyword or any(char in keyword for char in ('<', '>', '\r', '\n')):
            continue
        key = keyword.lower()
        if key in seen:
            continue
        seen.add(key)
        keywords.append(keyword)
        if len(keywords) >= limit:
            break
    return keywords


def normalize_language_hints(values: Optional[Iterable[str]],
                             limit: int = 4) -> list[str]:
    """转成 gpt-live-transcribe 接受的语言代码，保留官方支持的中文区域码。"""
    if not values:
        return []
    if isinstance(values, str):
        values = values.replace('\n', ',').split(',')
    hints: list[str] = []
    for raw in values:
        code = (raw or '').strip().lower().replace('_', '-')
        if not code.startswith(('zh-cn', 'zh-tw', 'zh-hk')):
            code = code.split('-')[0]
        if code and code not in hints:
            hints.append(code)
        if len(hints) >= limit:
            break
    return hints


def build_session_config(settings: LiveSettings,
                         languages: list[str],
                         prompt: str = '',
                         keywords: Optional[list[str]] = None,
                         preset: str = 'room') -> dict:
    """构造一路 transcription session 的配置。"""
    asr_codes = []
    for code in languages:
        normalized = normalize_language(code)
        asr_codes.append(LANGUAGES[normalized].asr_code if normalized else code)

    transcription: dict = {
        'model': settings.transcribe_model,
        'delay': settings.transcribe_delay,
    }
    hints = normalize_language_hints(asr_codes)
    if hints:
        transcription['languages'] = hints
    if (prompt or '').strip():
        transcription['prompt'] = prompt.strip()[:PROMPT_LIMIT]
    cleaned_keywords = normalize_keyword_list(keywords)
    if cleaned_keywords:
        transcription['keywords'] = cleaned_keywords

    return {
        'type': 'transcription',
        'audio': {
            'input': {
                'format': {
                    'type': 'audio/pcm',
                    'rate': 24000
                },
                'noise_reduction': NOISE_PROFILES.get(preset, NOISE_PROFILES['room']),
                'transcription': transcription,
            }
        },
    }


def mint_client_secret(settings: LiveSettings, session_config: dict) -> dict:
    """签发短期 client secret（浏览器只拿到它，拿不到标准 API Key）。"""
    if not settings.api_key:
        raise OpenAISessionError('服务端未配置 OPENAI_API_KEY', status=500)
    try:
        resp = requests.post(f'{settings.base_url}/realtime/client_secrets',
                             headers={
                                 'Authorization': f'Bearer {settings.api_key}',
                                 'Content-Type': 'application/json',
                             },
                             json={'session': session_config},
                             timeout=15)
    except requests.RequestException as exc:
        raise OpenAISessionError(f'连接 OpenAI 失败: {exc}') from exc
    if not resp.ok:
        raise OpenAISessionError(resp.text[:1000], status=resp.status_code)
    data = resp.json()
    secret = data.get('value') or (data.get('client_secret') or {}).get('value')
    if not secret:
        raise OpenAISessionError('OpenAI 未返回 client secret')
    return {
        'clientSecret':
        secret,
        'expiresAt':
        data.get('expires_at') or (data.get('client_secret') or {}).get('expires_at'),
    }


def exchange_sdp(settings: LiveSettings, client_secret: str, offer_sdp: str) -> str:
    """代理 WebRTC SDP 交换，避免浏览器所在网络无法直连 OpenAI 的 HTTP 端点。"""
    try:
        resp = requests.post(f'{settings.base_url}/realtime/calls',
                             headers={
                                 'Authorization': f'Bearer {client_secret}',
                                 'Content-Type': 'application/sdp',
                             },
                             data=offer_sdp.encode('utf-8'),
                             timeout=30)
    except requests.RequestException as exc:
        raise OpenAISessionError(f'连接 OpenAI 失败: {exc}') from exc
    if not resp.ok:
        raise OpenAISessionError(resp.text[:1000], status=resp.status_code)
    return resp.text
