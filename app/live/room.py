"""房间与 segment 状态机。Hub（本进程内所有房间）在 hub.py。

一个 segment 是某个音源的一轮发言（对应一个 gpt-live-transcribe item）。文本流入后：

    partial -> 去重判断 -> 切成子句(Chunk) -> 每个子句翻译到另一栏（流式）
    final   -> 切出剩余部分 -> 整轮定稿或术语校正 -> 落盘

两栏都从同一个 segment 产出，所以天然逐句对齐，这是分别跑两路 realtime 翻译做不到
的。子句按语种逐个归栏：同一轮里先说中文再说英文，原文各进各的栏，译文补在对面。

观看者拉取用“版本号 + 最新状态”而不是消息队列：慢客户端直接拿到 segment 的最新
状态，不会积压，也不需要给每个观看者维护缓冲。
"""
from collections import OrderedDict
from dataclasses import dataclass, field
from difflib import SequenceMatcher
import json
import logging
from pathlib import Path
import re
import secrets
import threading
import time
from typing import TYPE_CHECKING, Callable, Optional

from app.live.chunker import next_cut, policy_for
from app.live.dedupe import (MIN_TOKENS_FOR_FUZZY, Candidate, find_duplicate,
                             needs_more_evidence, tokenize)
from app.live.glossary import Term, TermBook
from app.live.langs import LANGUAGES, classify, join_parts, speech_units
from app.live.translator import ChunkJob, PolishJob, RoomBrief, TurnJob

if TYPE_CHECKING:
    from app.live.hub import Hub

logger = logging.getLogger('meeting_agent.live.room')

MAX_SOURCES = 16
MAX_TEXT_CHARS = 20000
# 多音源时，先攒到这么多再显示新发言：够判断是否和别的音源重复，又只多约 1 秒延迟。
HOLD_UNITS = 6
# 串音判断的时间窗：只有和新发言时间上重叠的发言才可能是同一句话。
# 新发言可以比对方早一点开始（转写延迟有抖动），但必须在对方说完之前（或刚说完）开始。
DEDUPE_LEAD_SECONDS = 3.0
DEDUPE_TRAIL_SECONDS = 0.8
DEDUPE_SCAN_MARGIN_SECONDS = 120.0
# 发言收不到 final 的兜底（音源掉线、commit 丢失）。
STALE_PARTIAL_SECONDS = 30.0
SOURCE_OFFLINE_SECONDS = 30.0
PUSH_INTERVAL_SECONDS = 0.12
RECENT_LINES = 4
RECENT_LINE_CHARS = 160
POLISH_MIN_UNITS = 4
# 客户端上报的“事件过去了多久”的上限。超过说明断网重传过，不能再拿来判断是否同时。
MAX_EVENT_AGE_SECONDS = 30.0
# 一个术语被听错时最多占多少字符，用于判断校正是否顺带删了别的内容。
_MAX_MISHEARD_CHARS = 12

# 转写模型在静音和噪声上的已知幻觉。只匹配整段文本，避免误伤讨论“字幕”的正常发言。
_HALLUCINATIONS = [
    re.compile(pattern, re.IGNORECASE) for pattern in (
        r'^(thanks?|thank you)( so much| very much)? for (watching|listening)[.!]*$',
        r'^(please )?(like|subscribe)( and (like|subscribe))?( to .*)?[.!]*$',
        r'^subtitles? (by|provided by|created by) .*$',
        r'^amara\.org.*$',
        r'^(请)?(不吝)?(点赞|订阅|转发|打赏).*(点赞|订阅|转发|打赏).*$',
        r'^字幕(由|提供|志愿者|制作).*$',
        r'^谢谢(大家)?(观看|收看|收听)[。！!]*$',
        r'^(ご視聴|ご清聴)ありがとうございました[。！]*$',
        r'^시청해 ?주셔서 감사합니다[.!]*$',
    )
]
_REPETITION_LOOP = re.compile(r'^(.{1,12}?)\1{5,}$', re.DOTALL)


class RoomClosed(Exception):
    """房间已结束，不再接受新内容。"""


def is_hallucination(text: str) -> bool:
    """判断整段文本是否是静音/噪声幻觉。"""
    stripped = text.strip()
    if not any(char.isalnum() for char in stripped):
        return True
    if _REPETITION_LOOP.match(stripped):
        return True
    return any(pattern.match(stripped) for pattern in _HALLUCINATIONS)


def aligned_offset(final_text: str, consumed: str) -> Optional[int]:
    """在定稿文本中定位已切出部分的结束位置（忽略空白差异）；对不上返回 None。

    deltas 只是预览，completed 才是权威，两者偶尔不同。对得上就能只翻译新增的尾巴，
    对不上就要整轮重来。
    """
    if not consumed.strip():
        return 0
    index = 0
    for char in consumed:
        if char.isspace():
            continue
        while index < len(final_text) and final_text[index].isspace():
            index += 1
        if index >= len(final_text) or final_text[index] != char:
            return None
        index += 1
    return index


def _comparable_tokens(seg: 'Segment') -> list[str]:
    """用于比较的 token。还在说的话，最后一个词可能只说了一半（“gr” 其实是 “great”）。"""
    tokens = tokenize(seg.raw)
    if not seg.final and len(tokens) > 1:
        return tokens[:-1]
    return tokens


def _accept_polish(original: str, candidate: str, terms: TermBook) -> bool:
    """校正结果只有在“除了术语，其他内容基本没变”时才接受。

    不能简单比较整句相似度：“迷听易” -> “MeetingEZ” 在短句里改动比例很大，却正是
    最需要的校正。所以先把标准术语从结果里摘掉，再看剩下的部分有没有被改写。
    """
    if not candidate:
        return False
    if candidate == original:
        return True
    remaining = candidate
    inserted = 0
    for term in terms.terms:
        if term.canonical in remaining and term.canonical not in original:
            inserted += remaining.count(term.canonical)
            remaining = remaining.replace(term.canonical, '')
    matcher = SequenceMatcher(None, original, remaining, autojunk=False)
    matched = sum(block.size for block in matcher.get_matching_blocks())
    added = len(remaining) - matched
    removed = len(original) - matched
    tolerance = 1 + len(original) // 10
    return added <= tolerance and removed <= tolerance + inserted * _MAX_MISHEARD_CHARS


@dataclass
class Chunk:
    """一个子句：原文所在栏 + 每栏的当前文本。"""
    text: str
    lane: int
    mixed: bool = False
    out: dict[int, str] = field(default_factory=dict)
    todo: set[int] = field(default_factory=set)
    running: set[int] = field(default_factory=set)
    failed: set[int] = field(default_factory=set)


@dataclass
class Source:
    """房间里的一个音源（一路转写）。"""
    id: str
    label: str
    kind: str = 'mic'
    preset: str = 'room'
    status: str = 'connecting'
    detail: str = ''
    speaking: bool = False
    stopped: bool = False
    online: bool = True
    last_seen: float = 0.0
    last_lane: Optional[int] = None
    item_counter: int = 0

    def state(self) -> dict:
        """给观看者的音源状态。"""
        return {
            'id': self.id,
            'label': self.label,
            'kind': self.kind,
            'status': self.status if self.online or self.stopped else 'offline',
            'detail': self.detail,
            'speaking': self.speaking and self.online,
            'stopped': self.stopped,
        }


@dataclass
class Segment:
    """一轮发言。"""
    id: str
    seq: int
    source_id: str
    item_id: str
    created_at: float
    updated_at: float
    last_cut_at: float
    raw: str = ''
    consumed: int = 0
    final: bool = False
    done: bool = False
    released: bool = False
    dropped: bool = False
    dup_of: Optional[str] = None
    finishing: bool = False
    chunks: list[Chunk] = field(default_factory=list)
    rendered: Optional[list[str]] = None
    pumping: set[int] = field(default_factory=set)
    rev: int = 0
    last_push: float = 0.0
    dirty: bool = False  # 有变化被节流了，时钟负责补推
    tokens: list[str] = field(default_factory=list)

    @property
    def hidden(self) -> bool:
        """不显示：被丢弃、是别的音源的重复、或还在等待去重判断。"""
        return self.dropped or self.dup_of is not None or not self.released


class Room:
    """一场会议。所有可变状态都由 self.lock 保护。"""

    def __init__(self,
                 hub: 'Hub',
                 room_id: str,
                 key: str,
                 title: str,
                 languages: list[str],
                 prompt: str = '',
                 keywords: Optional[list[str]] = None,
                 terms: Optional[list[Term]] = None,
                 background: str = '',
                 project_id: str = '',
                 meeting_dir: str = '',
                 started_at: Optional[float] = None):
        self.hub = hub
        self.id = room_id
        self.key = key
        self.title = title
        self.codes = languages
        self.prompt = prompt
        self.keywords = keywords or []
        self.project_id = project_id
        self.meeting_dir = meeting_dir
        self.terms_input = terms or []
        self.background = background
        self.brief = RoomBrief(languages=tuple(languages),
                               terms=TermBook([Term(word) for word in self.keywords]
                                              + self.terms_input),
                               background=background)
        self.status = 'open'
        self.started_at = started_at if started_at is not None else hub.now()
        self.ended_at: Optional[float] = None
        self.last_activity = self.started_at

        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.sources: dict[str, Source] = {}
        self.segments: dict[str, Segment] = {}
        self.order: list[Segment] = []
        self._by_item: dict[tuple[str, str], Segment] = {}
        self._live: set[str] = set()
        self._changed: OrderedDict[str, None] = OrderedDict()
        self.rev = 0
        self.state_rev = 0
        self._next_seq = 1
        self._jobs = 0

    # ---- 存储 ----

    @property
    def dir(self) -> Path:
        """房间的数据目录。"""
        return self.hub.data_dir / self.id

    def _save_meta(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        meta = {
            'id':
            self.id,
            'key':
            self.key,
            'title':
            self.title,
            'languages':
            self.codes,
            'prompt':
            self.prompt,
            'keywords':
            self.keywords,
            'terms': [{
                'canonical': term.canonical,
                'aliases': term.aliases
            } for term in self.terms_input],
            'background':
            self.background,
            'projectId':
            self.project_id,
            'meetingDir':
            self.meeting_dir,
            'status':
            self.status,
            'startedAt':
            self.started_at,
            'endedAt':
            self.ended_at,
            'sources': [{
                'id': source.id,
                'label': source.label,
                'kind': source.kind,
                'preset': source.preset,
                'stopped': source.stopped,
            } for source in self.sources.values()],
        }
        temp = self.dir / 'meta.json.tmp'
        temp.write_text(json.dumps(meta, ensure_ascii=False, indent=2),
                        encoding='utf-8')
        temp.replace(self.dir / 'meta.json')

    def _append_record(self, seg: Segment) -> None:
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            with open(self.dir / 'segments.jsonl', 'a', encoding='utf-8') as handle:
                handle.write(json.dumps(self._record(seg), ensure_ascii=False) + '\n')
        except OSError as exc:
            logger.warning('写入字幕记录失败 room=%s: %s', self.id, exc)

    @classmethod
    def load(cls, hub: 'Hub', room_id: str) -> Optional['Room']:
        """从磁盘恢复房间：服务重启后观看者和音源都能接着用。"""
        meta_path = hub.data_dir / room_id / 'meta.json'
        if not meta_path.exists():
            return None
        try:
            meta = json.loads(meta_path.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning('读取房间失败 room=%s: %s', room_id, exc)
            return None
        room = cls(hub,
                   room_id,
                   meta['key'],
                   meta.get('title', ''),
                   meta.get('languages', []),
                   prompt=meta.get('prompt', ''),
                   keywords=meta.get('keywords', []),
                   terms=[
                       Term(item.get('canonical', ''), item.get('aliases', []))
                       for item in meta.get('terms', [])
                   ],
                   background=meta.get('background', ''),
                   project_id=meta.get('projectId', ''),
                   meeting_dir=meta.get('meetingDir', ''),
                   started_at=meta.get('startedAt'))
        room.status = meta.get('status', 'open')
        room.ended_at = meta.get('endedAt')
        room.last_activity = hub.now()
        for item in meta.get('sources', []):
            room.sources[item['id']] = Source(item['id'],
                                              item.get('label', ''),
                                              item.get('kind', 'mic'),
                                              item.get('preset', 'room'),
                                              status='offline',
                                              stopped=item.get('stopped', False),
                                              online=False)
        room._load_records()  # pylint: disable=protected-access
        return room

    def _load_records(self) -> None:
        path = self.dir / 'segments.jsonl'
        if not path.exists():
            return
        try:
            lines = path.read_text(encoding='utf-8').splitlines()
        except OSError:
            return
        for line in lines:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue  # 进程被杀时可能写了半行
            seg = Segment(record['id'],
                          record['seq'],
                          record['source'],
                          record['id'],
                          record['t'],
                          record.get('end', record['t']),
                          record['t'],
                          raw=record.get('raw', ''),
                          final=True,
                          done=True,
                          released=True,
                          rendered=record['lanes'])
            seg.tokens = tokenize(seg.raw)
            self.segments[seg.id] = seg
            self.order.append(seg)
            self._next_seq = max(self._next_seq, seg.seq + 1)
            self.rev += 1
            seg.rev = self.rev
            self._changed[seg.id] = None
        self.order.sort(key=lambda item: item.seq)

    # ---- 音源 ----

    def add_source(self, label: str, kind: str, preset: str) -> Source:
        """注册一个音源。"""
        with self.lock:
            self._ensure_open()
            active = [item for item in self.sources.values() if not item.stopped]
            if len(active) >= MAX_SOURCES:
                raise ValueError(f'一个房间最多 {MAX_SOURCES} 个音源')
            source_id = secrets.token_urlsafe(4).replace('-', 'x').replace('_', 'y')
            source = Source(source_id, (label or '').strip()[:40]
                            or f'音源 {len(self.sources) + 1}',
                            kind,
                            preset,
                            last_seen=self.hub.now())
            self.sources[source_id] = source
            self._save_meta()
            self._touch_state()
            return source

    def remove_source(self, source_id: str) -> None:
        """音源停止：未完成的发言按现有文本定稿。"""
        with self.lock:
            source = self.sources.get(source_id)
            if not source:
                return
            source.stopped = True
            source.speaking = False
            source.status = 'stopped'
            self._finalize_source(source)
            self._save_meta()
            self._touch_state()

    def _finalize_source(self, source: Source) -> None:
        for seg_id in list(self._live):
            seg = self.segments[seg_id]
            if seg.source_id == source.id:
                self._on_final(source, seg.item_id, seg.raw, self.hub.now())

    def _ensure_open(self) -> None:
        if self.status != 'open':
            raise RoomClosed(self.id)

    # ---- 事件入口 ----

    def ingest(self, source_id: str, events: list[dict]) -> None:
        """处理音源上报的一批事件。重复投递是安全的。"""
        now = self.hub.now()
        with self.lock:
            self._ensure_open()
            source = self.sources.get(source_id)
            if source is None:
                raise KeyError(source_id)
            source.last_seen = now
            self.last_activity = now
            if not source.online:
                source.online = True
                self._touch_state()
            for event in events:
                self._dispatch(source, event, now)

    def _event_times(self, event: dict, now: float) -> tuple[float, float]:
        """还原事件的实际发生时间和这一轮的开始时间（都是服务端时钟）。

        到达时间不等于说话时间：客户端有批量发送，后台标签页的定时器还会被限流。
        """

        def seconds(key: str) -> float:
            value = event.get(key)
            if not isinstance(value, (int, float)) or value < 0:
                return 0.0
            return min(value / 1000.0, MAX_EVENT_AGE_SECONDS)

        return now - seconds('ago'), now - seconds('age')

    def _dispatch(self, source: Source, event: dict, now: float) -> None:
        kind = event.get('t')
        if kind in ('partial', 'final'):
            at, started = self._event_times(event, now)
            item = str(event.get('item') or '')
            text = str(event.get('text') or '')
            if kind == 'partial':
                self._on_partial(source, item, text, at, started)
            else:
                self._on_final(source, item, text, at, started)
        elif kind == 'drop':
            self._on_drop(source, str(event.get('item') or ''))
        elif kind == 'speech':
            speaking = bool(event.get('on'))
            if speaking != source.speaking:
                source.speaking = speaking
                self._touch_state()
        elif kind == 'status':
            status = str(event.get('state') or source.status)[:24]
            detail = str(event.get('detail') or '')[:200]
            if (status, detail) != (source.status, source.detail):
                source.status, source.detail = status, detail
                self._touch_state()

    def _segment_for(self,
                     source: Source,
                     item_id: str,
                     now: float,
                     started: Optional[float] = None) -> Segment:
        key = (source.id, item_id)
        seg = self._by_item.get(key)
        if seg is None:
            source.item_counter += 1
            created = now if started is None else min(started, now)
            seg = Segment(f'{source.id}-{source.item_counter}', self._next_seq,
                          source.id, item_id, created, now, now)
            self._next_seq += 1
            self._by_item[key] = seg
            self.segments[seg.id] = seg
            self.order.append(seg)
            self._live.add(seg.id)
        return seg

    def _on_partial(self,
                    source: Source,
                    item_id: str,
                    text: str,
                    now: float,
                    started: Optional[float] = None) -> None:
        if not item_id or not text:
            return
        seg = self._segment_for(source, item_id, now, started)
        if seg.final or seg.dropped:
            return
        text = text[:MAX_TEXT_CHARS]
        if len(text) < len(seg.raw) and seg.raw.startswith(text):
            return  # 乱序到达的旧快照
        changed = text != seg.raw
        seg.raw = text
        if changed:
            seg.updated_at = now
        self._advance(seg, now)
        self._touch(seg)

    def _on_drop(self, source: Source, item_id: str) -> None:
        seg = self._by_item.get((source.id, item_id))
        if seg is None or seg.final or seg.dropped:
            return
        seg.dropped = True
        self._live.discard(seg.id)
        self._touch(seg, force=True)

    def _on_final(self,
                  source: Source,
                  item_id: str,
                  text: str,
                  now: float,
                  started: Optional[float] = None) -> None:
        if not item_id:
            return
        seg = self._segment_for(source, item_id, now, started)
        if seg.final or seg.dropped:
            return
        text = (text or '').strip()[:MAX_TEXT_CHARS] or seg.raw.strip()
        seg.final = True
        seg.updated_at = now
        self._live.discard(seg.id)

        if not text or is_hallucination(text):
            seg.dropped = True
            self._touch(seg, force=True)
            return

        offset = aligned_offset(text, seg.raw[:seg.consumed])
        if offset is None:
            self._reset_chunks_to_final(seg, source, text)
            needs_turn = True
            seg.raw = text
            seg.consumed = len(text)
            self._evaluate_duplicate(seg, now)
        else:
            seg.raw = text
            seg.consumed = offset
            self._advance(seg, now)
            needs_turn = len(seg.chunks) > 1

        if seg.dup_of is None:
            self._schedule_finish(seg, needs_turn)
        self._maybe_done(seg)
        self._touch(seg, force=True)

    def _reset_chunks_to_final(self, seg: Segment, source: Source, text: str) -> None:
        """定稿和已翻译部分对不上：原文立刻换成定稿，已有译文先留着等整轮定稿覆盖。"""
        fixed = self.brief.terms.fix(text)
        guess = classify(fixed, self.codes, source.last_lane)
        lane = guess.lane if guess.lane is not None else (source.last_lane or 0)
        out = {
            index: join_parts(code, [chunk.out.get(index, '') for chunk in seg.chunks])
            for index, code in enumerate(self.codes)
        }
        out[lane] = fixed
        seg.chunks = [Chunk(fixed, lane, False, out)]

    # ---- 去重 ----

    def _multi_source(self) -> bool:
        return sum(1 for item in self.sources.values() if not item.stopped) >= 2

    def _candidates(self, seg: Segment) -> list[Candidate]:
        """时间上和 seg 重叠的、其他音源的更早发言。"""
        output = []
        for other in reversed(self.order):
            if other.seq >= seg.seq:
                continue
            if other.created_at < seg.created_at - DEDUPE_SCAN_MARGIN_SECONDS:
                break  # order 按创建顺序排列，再往前不可能重叠
            if (other.source_id == seg.source_id or other.dropped
                    or other.dup_of is not None):
                continue
            starts_too_late = seg.created_at > other.updated_at + DEDUPE_TRAIL_SECONDS
            starts_too_early = seg.created_at < other.created_at - DEDUPE_LEAD_SECONDS
            if starts_too_late or starts_too_early:
                continue
            if not other.tokens or not other.final:
                other.tokens = _comparable_tokens(other)
            output.append(
                Candidate(other.id, other.source_id, other.tokens, not other.final))
        output.reverse()
        return output

    def _evaluate_duplicate(self, seg: Segment, _now: float) -> None:
        """判断这段发言是否是别的音源已经说过的。一直评估到定稿，判错了还能翻回来。"""
        if seg.dropped:
            return
        seg.tokens = _comparable_tokens(seg)
        candidates = self._candidates(seg)
        if not candidates:
            if self._multi_source() and not seg.final and speech_units(
                    seg.raw) < HOLD_UNITS:
                return
            seg.released = True
            seg.dup_of = None
            return
        if not seg.final and (speech_units(seg.raw) < HOLD_UNITS or len(
                seg.tokens) < MIN_TOKENS_FOR_FUZZY or needs_more_evidence(candidates)):
            return  # 对方正在说话，再多听几个词才判断得准
        seg.dup_of = find_duplicate(seg.tokens,
                                    seg.source_id,
                                    candidates,
                                    final=seg.final)
        seg.released = True

    # ---- 切分与翻译 ----

    def _advance(self, seg: Segment, now: float) -> bool:
        """推进切分，返回是否切出了新子句。"""
        before = len(seg.chunks)
        self._evaluate_duplicate(seg, now)
        if seg.dropped or seg.dup_of is not None or not seg.released:
            return False
        source = self.sources[seg.source_id]
        idle = now - seg.updated_at
        age = now - seg.last_cut_at
        while True:
            tail = seg.raw[seg.consumed:]
            if not tail.strip():
                break
            guess = classify(tail, self.codes, source.last_lane)
            code = self.codes[guess.lane if guess.lane is not None else 0]
            cut = next_cut(tail,
                           policy_for(code),
                           final=seg.final,
                           idle_seconds=idle,
                           age_seconds=age)
            if cut <= 0:
                break
            self._emit_chunk(seg, source, seg.consumed, seg.consumed + cut, now)
            age = 0.0
        return len(seg.chunks) != before

    def _emit_chunk(self, seg: Segment, source: Source, start: int, end: int,
                    now: float) -> None:
        seg.consumed = end
        seg.last_cut_at = now
        text = self.brief.terms.fix(seg.raw[start:end]).strip()
        if not text:
            return
        guess = classify(text, self.codes, source.last_lane)
        lane = guess.lane if guess.lane is not None else (source.last_lane or 0)
        if not guess.mixed or source.last_lane is None:
            source.last_lane = lane
        chunk = Chunk(text, lane, guess.mixed, {lane: text})
        if len(self.codes) == 2:
            chunk.todo = {0, 1} if guess.mixed else {1 - lane}
        seg.chunks.append(chunk)
        for target in sorted(chunk.todo):
            self._start_pump(seg, target)

    def _start_pump(self, seg: Segment, lane: int) -> None:
        if lane not in seg.pumping:
            seg.pumping.add(lane)
            self._submit(self._pump, seg, lane)

    def _submit(self, func: Callable, *args) -> None:
        self._jobs += 1

        def runner():
            try:
                func(*args)
            except Exception:  # pylint: disable=broad-exception-caught
                logger.exception('字幕后台任务失败 room=%s', self.id)
            finally:
                with self.cond:
                    self._jobs -= 1
                    self.cond.notify_all()

        self.hub.executor.submit(runner)

    def _next_batch(self, seg: Segment, lane: int) -> tuple[list[Chunk], str]:
        """取连续的待翻译子句，并给出它们之前已有的译文。

        只合并连续的：中间夹着一段已经是目标语言的原文时必须分开，否则顺序会错。
        """
        batch: list[Chunk] = []
        before: list[str] = []
        for chunk in seg.chunks:
            if lane in chunk.todo:
                batch.append(chunk)
            elif batch:
                break
            else:
                before.append(chunk.out.get(lane, ''))
        return batch, join_parts(self.codes[lane], before)

    def _pump(self, seg: Segment, lane: int) -> None:
        """把一个 segment 在某一栏的待译子句依次翻完。同一栏串行，保证译文顺序。"""
        code = self.codes[lane]
        while True:
            with self.lock:
                batch, so_far = self._next_batch(seg, lane)
                if not batch or seg.dropped or seg.dup_of is not None:
                    seg.pumping.discard(lane)
                    self._maybe_done(seg)
                    self._touch(seg, force=True)
                    return
                for chunk in batch:
                    chunk.todo.discard(lane)
                    chunk.running.add(lane)
                target = batch[-1]
                fragment = join_parts(self.codes[target.lane], [c.text for c in batch])
                job = ChunkJob(self.brief, code, fragment, so_far,
                               tuple(self._recent_lines(seg)))
                # 混说子句在原文所在栏已有文本，等译完再整体替换，避免内容先变短再变长。
                stream_to_cell = lane not in target.out

            def on_delta(text: str, cell=target, enabled=stream_to_cell) -> None:
                if not enabled:
                    return
                with self.lock:
                    cell.out[lane] = text
                    self._touch(seg)

            try:
                output = self.hub.translator.translate_chunk(job, on_delta)
                error = None if output else '空译文'
            except Exception as exc:  # pylint: disable=broad-exception-caught
                output, error = '', str(exc)

            with self.lock:
                for chunk in batch:
                    chunk.running.discard(lane)
                if error:
                    logger.warning('子句翻译失败 room=%s seg=%s lane=%s: %s', self.id, seg.id,
                                   code, error)
                    for chunk in batch:
                        chunk.failed.add(lane)
                else:
                    for chunk in batch[:-1]:
                        chunk.out.pop(lane, None)
                    target.out[lane] = output
                self._touch(seg, force=True)

    def _recent_lines(self, seg: Segment) -> list[str]:
        lines: list[str] = []
        for other in reversed(self.order):
            if other is seg or other.hidden or not other.final:
                continue
            lines.append(self.brief.terms.fix(other.raw.strip())[:RECENT_LINE_CHARS])
            if len(lines) >= RECENT_LINES:
                break
        lines.reverse()
        return lines

    # ---- 定稿 ----

    def _schedule_finish(self, seg: Segment, needs_turn: bool) -> None:
        if len(self.codes) == 2 and needs_turn:
            seg.finishing = True
            self._submit(self._render_turn, seg)
        elif self.brief.terms and speech_units(seg.raw) >= POLISH_MIN_UNITS:
            if self._origin_lane(seg) is not None:
                seg.finishing = True
                self._submit(self._polish, seg)

    def _origin_lane(self, seg: Segment) -> Optional[int]:
        lanes = {chunk.lane for chunk in seg.chunks}
        if len(lanes) != 1 or any(chunk.mixed for chunk in seg.chunks):
            return None
        return lanes.pop()

    def _render_turn(self, seg: Segment) -> None:
        with self.lock:
            job = TurnJob(self.brief, self.brief.terms.fix(seg.raw),
                          tuple(self._recent_lines(seg)))
        try:
            lanes = self.hub.translator.render_turn(job)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.warning('整轮定稿失败 room=%s seg=%s: %s', self.id, seg.id, exc)
            lanes = None
        with self.lock:
            seg.finishing = False
            if lanes is not None:
                self._apply_rendered(seg, lanes)
            self._maybe_done(seg)
            self._touch(seg, force=True)

    def _apply_rendered(self, seg: Segment, lanes: list[str]) -> None:
        origin = self._origin_lane(seg)
        rendered = []
        for index, code in enumerate(self.codes):
            current = join_parts(code,
                                 [chunk.out.get(index, '') for chunk in seg.chunks])
            candidate = (lanes[index] if index < len(lanes) else '').strip()
            if index == origin:
                # 原文栏以转写为准，模型只能改术语；没有术语表就一个字都不动。
                keep = not self.brief.terms or not _accept_polish(
                    current, candidate, self.brief.terms)
                rendered.append(current if keep else candidate)
            else:
                rendered.append(candidate or current)
        seg.rendered = rendered

    def _polish(self, seg: Segment) -> None:
        with self.lock:
            lane = self._origin_lane(seg)
            text = join_parts(self.codes[lane],
                              [c.out.get(lane, '') for c in seg.chunks])
            job = PolishJob(self.brief, text)
        try:
            polished = self.hub.translator.polish(job)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.warning('术语校正失败 room=%s seg=%s: %s', self.id, seg.id, exc)
            polished = None
        with self.lock:
            seg.finishing = False
            if polished and polished != text and _accept_polish(
                    text, polished, self.brief.terms):
                for index, chunk in enumerate(seg.chunks):
                    chunk.out[lane] = polished if index == 0 else ''
            self._maybe_done(seg)
            self._touch(seg, force=True)

    def _maybe_done(self, seg: Segment) -> None:
        if (seg.final and not seg.done and not seg.pumping and not seg.finishing
                and not any(chunk.todo for chunk in seg.chunks)):
            seg.done = True
            if not seg.hidden:
                self._append_record(seg)

    # ---- 视图 ----

    def _lane_view(self, seg: Segment, lane: int) -> dict:
        code = self.codes[lane]
        if seg.rendered is not None:
            return {'text': seg.rendered[lane], 'tail': '', 'wait': False, 'err': False}
        text = join_parts(code, [chunk.out.get(lane, '') for chunk in seg.chunks])
        tail_text = self.brief.terms.fix(seg.raw[seg.consumed:]).strip()
        waiting = any(lane in chunk.todo or lane in chunk.running
                      for chunk in seg.chunks)
        tail = ''
        if tail_text:
            source = self.sources.get(seg.source_id)
            guess = classify(tail_text, self.codes,
                             source.last_lane if source else None)
            tail_lane = guess.lane if guess.lane is not None else 0
            if tail_lane == lane:
                tail = tail_text
            else:
                waiting = True
        failed = any(lane in chunk.failed for chunk in seg.chunks)
        return {'text': text, 'tail': tail, 'wait': waiting, 'err': failed}

    def _view(self, seg: Segment) -> dict:
        if seg.hidden:
            return {'id': seg.id, 'seq': seg.seq, 'hidden': True}
        return {
            'id': seg.id,
            'seq': seg.seq,
            'source': seg.source_id,
            't': seg.created_at,
            'final': seg.final,
            'done': seg.done,
            'origin': self._origin_lane(seg),
            'lanes': [self._lane_view(seg, index) for index in range(len(self.codes))],
        }

    def state(self) -> dict:
        """房间状态（不含 key）。"""
        return {
            'id':
            self.id,
            'title':
            self.title,
            'status':
            self.status,
            'languages': [{
                'code': code,
                'label': LANGUAGES[code].label,
                'short': LANGUAGES[code].short,
            } for code in self.codes],
            'sources': [item.state() for item in self.sources.values()],
            'startedAt':
            self.started_at,
            'endedAt':
            self.ended_at,
            'termCount':
            len(self.brief.terms),
        }

    def _touch(self, seg: Segment, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - seg.last_push < PUSH_INTERVAL_SECONDS:
            seg.dirty = True
            return
        seg.last_push = now
        seg.dirty = False
        self.rev += 1
        seg.rev = self.rev
        self._changed[seg.id] = None
        self._changed.move_to_end(seg.id)
        self.cond.notify_all()

    def _touch_state(self) -> None:
        self.rev += 1
        self.state_rev = self.rev
        self.cond.notify_all()

    def snapshot(self, since: int = 0) -> dict:
        """取 since 之后的全部变化。since 比当前新（服务重启过）时退回全量。"""
        with self.lock:
            if since > self.rev:
                since = 0
            segs = []
            for seg_id in reversed(self._changed):
                seg = self.segments[seg_id]
                if seg.rev <= since:
                    break
                if since == 0 and seg.hidden:
                    continue
                segs.append(self._view(seg))
            segs.sort(key=lambda view: view['seq'])
            payload = {'rev': self.rev, 'segs': segs}
            if since == 0 or self.state_rev > since:
                payload['state'] = self.state()
            return payload

    def wait_changes(self, since: int, timeout: float) -> Optional[dict]:
        """阻塞到有新变化；超时返回 None（调用方用来发心跳）。"""
        with self.cond:
            if since > self.rev:
                return self.snapshot(0)
            self.cond.wait_for(lambda: self.rev > since, timeout=timeout)
            if self.rev <= since:
                return None
            return self.snapshot(since)

    def _record(self, seg: Segment) -> dict:
        source = self.sources.get(seg.source_id)
        lanes = [self._lane_view(seg, index) for index in range(len(self.codes))]
        return {
            'id':
            seg.id,
            'seq':
            seg.seq,
            'source':
            seg.source_id,
            'sourceLabel':
            source.label if source else seg.source_id,
            't':
            seg.created_at,
            'end':
            seg.updated_at,
            'raw':
            seg.raw,
            'origin':
            self._origin_lane(seg),
            'lanes': [(lane['text'] +
                       (' ' + lane['tail'] if lane['tail'] else '')).strip()
                      for lane in lanes],
        }

    def records(self) -> list[dict]:
        """全部可见发言，用于导出。"""
        with self.lock:
            return [self._record(seg) for seg in self.order if not seg.hidden]

    # ---- 生命周期 ----

    def tick(self, now: float) -> None:
        """后台时钟：处理靠“没有新事件”才能触发的切分和超时。"""
        with self.lock:
            if self.status != 'open':
                return
            for seg_id in list(self._live):
                seg = self.segments[seg_id]
                source = self.sources[seg.source_id]
                if now - seg.updated_at > STALE_PARTIAL_SECONDS:
                    self._on_final(source, seg.item_id, seg.raw, now)
                    continue
                released_before = seg.released
                if self._advance(seg, now) or seg.released != released_before:
                    self._touch(seg, force=True)
            for seg_id in self._dirty_ids():
                self._touch(self.segments[seg_id], force=True)
            for source in self.sources.values():
                if source.online and not source.stopped and (now - source.last_seen
                                                             > SOURCE_OFFLINE_SECONDS):
                    source.online = False
                    source.speaking = False
                    self._touch_state()

    def _dirty_ids(self) -> list[str]:
        """被节流、尚未推送的 segment。只有最近活跃的才可能处于这个状态。"""
        return [seg.id for seg in self.order[-32:] if seg.dirty]

    def end(self) -> None:
        """结束会议：定稿所有未完成发言，后台任务跑完后回调 hub 做收尾。"""
        with self.lock:
            if self.status == 'ended':
                return
            for source in self.sources.values():
                self._finalize_source(source)
                source.stopped = True
                source.speaking = False
                source.status = 'stopped'
            self.status = 'ended'
            self.ended_at = self.hub.now()
            self._save_meta()
            self._touch_state()
        threading.Thread(target=self.hub.finish_room, args=(self, ),
                         daemon=True).start()

    def wait_idle(self, timeout: float = 30.0) -> bool:
        """等后台翻译任务全部结束。"""
        with self.cond:
            return self.cond.wait_for(lambda: self._jobs == 0, timeout=timeout)
