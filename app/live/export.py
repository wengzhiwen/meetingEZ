"""导出房间字幕。"""
from datetime import datetime
import json


def _clock(epoch: float) -> str:
    return datetime.fromtimestamp(epoch).strftime('%H:%M:%S')


def _vtt_time(seconds: float) -> str:
    seconds = max(0.0, seconds)
    hours, remainder = divmod(int(seconds), 3600)
    minutes, secs = divmod(remainder, 60)
    millis = int((seconds - int(seconds)) * 1000)
    return f'{hours:02d}:{minutes:02d}:{secs:02d}.{millis:03d}'


def to_txt(room_state: dict, records: list[dict]) -> str:
    """双语对照文本。"""
    lines = [room_state.get('title') or 'MeetingEZ', '']
    show_source = len({record['source'] for record in records}) > 1
    for record in records:
        header = _clock(record['t'])
        if show_source:
            header += f" [{record['sourceLabel']}]"
        lines.append(header)
        lines.extend(text for text in record['lanes'] if text)
        lines.append('')
    return '\n'.join(lines)


def to_vtt(room_state: dict, records: list[dict]) -> str:
    """WebVTT。时间来自服务端收到转写的时刻，比实际发声晚约一个转写延迟。"""
    origin = records[0]['t'] if records else room_state.get('startedAt') or 0
    lines = ['WEBVTT', '']
    for record in records:
        start = record['t'] - origin
        end = max(record.get('end', record['t']) - origin, start + 0.5)
        lines.append(f'{_vtt_time(start)} --> {_vtt_time(end)}')
        lines.extend(text for text in record['lanes'] if text)
        lines.append('')
    return '\n'.join(lines)


def to_json(room_state: dict, records: list[dict]) -> str:
    """机器可读的完整记录。"""
    return json.dumps({
        'version': 4,
        'room': room_state,
        'segments': records
    },
                      ensure_ascii=False,
                      indent=2)
