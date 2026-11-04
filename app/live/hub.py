"""本进程内的所有房间：创建、查找、后台时钟、回收。"""
from concurrent.futures import ThreadPoolExecutor
import fcntl
import logging
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Callable, Optional

from app.live.room import Room
from app.live.settings import LiveSettings
from app.live.translator import OpenAITranslator, Translator

logger = logging.getLogger('meeting_agent.live.hub')

ROOM_ID_PATTERN = re.compile(r'^[A-Za-z0-9_-]{6,32}$')
TICK_SECONDS = 0.25
IDLE_END_SECONDS = 6 * 3600
EVICT_AFTER_END_SECONDS = 2 * 3600


class HubUnavailable(Exception):
    """同一份数据目录已被另一个进程占用。"""


class Hub:
    """本进程内所有房间。

    状态在内存里，所以只能跑在单个进程中（gunicorn -w 1 --threads N）。多个 worker
    会各有一份房间，音源和观看者落到不同 worker 就彼此看不见——这里用文件锁把这种
    部署错误变成明确的报错，而不是静默的“字幕没有出现”。
    """

    def __init__(self,
                 settings: LiveSettings,
                 translator: Optional[Translator] = None,
                 executor=None,
                 clock: Callable[[], float] = time.time,
                 on_room_finished: Optional[Callable[[Room], None]] = None):
        self.settings = settings
        self.data_dir = Path(settings.data_dir)
        self.translator = translator or OpenAITranslator(settings)
        self.executor = executor or ThreadPoolExecutor(
            max_workers=settings.translate_workers, thread_name_prefix='live-translate')
        self.now = clock
        self.on_room_finished = on_room_finished
        self.rooms: dict[str, Room] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._ticker: Optional[threading.Thread] = None
        self._lock_file = None

    def _ensure_singleton(self) -> None:
        if self._lock_file is not None:
            return
        self.data_dir.mkdir(parents=True, exist_ok=True)
        handle = open(self.data_dir / '.hub.lock', 'w', encoding='utf-8')  # pylint: disable=consider-using-with
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            raise HubUnavailable('实时房间只能运行在单个进程中，请用 gunicorn -w 1 --threads N 启动'
                                 '（仓库里的 gunicorn.conf.py 已配置好）') from exc
        self._lock_file = handle

    def _start_ticker(self) -> None:
        if self._ticker is None:
            self._ticker = threading.Thread(target=self._tick_loop,
                                            name='live-ticker',
                                            daemon=True)
            self._ticker.start()

    def _tick_loop(self) -> None:
        while not self._stop.wait(TICK_SECONDS):
            now = self.now()
            with self._lock:
                rooms = list(self.rooms.values())
            for room in rooms:
                try:
                    room.tick(now)
                    self._retire(room, now)
                except Exception:  # pylint: disable=broad-exception-caught
                    logger.exception('房间时钟失败 room=%s', room.id)

    def _retire(self, room: Room, now: float) -> None:
        if room.status == 'open' and now - room.last_activity > IDLE_END_SECONDS:
            logger.info('房间空闲过久，自动结束 room=%s', room.id)
            room.end()
        elif (room.status == 'ended' and room.ended_at
              and now - room.ended_at > EVICT_AFTER_END_SECONDS):
            with self._lock:
                self.rooms.pop(room.id, None)

    def create_room(self, **kwargs) -> Room:
        """新建房间。"""
        with self._lock:
            self._ensure_singleton()
            room = Room(self, secrets.token_urlsafe(9), secrets.token_urlsafe(18),
                        **kwargs)
            self.rooms[room.id] = room
            room._save_meta()  # pylint: disable=protected-access
            self._start_ticker()
            return room

    def get_room(self, room_id: str) -> Optional[Room]:
        """取房间，内存里没有就尝试从磁盘恢复。"""
        if not ROOM_ID_PATTERN.match(room_id or ''):
            return None
        with self._lock:
            room = self.rooms.get(room_id)
            if room is not None:
                return room
            self._ensure_singleton()
            room = Room.load(self, room_id)
            if room is not None:
                self.rooms[room_id] = room
                self._start_ticker()
            return room

    def finish_room(self, room: Room) -> None:
        """等翻译收尾后调用收尾回调（如写入项目会议目录）。"""
        room.wait_idle()
        if self.on_room_finished:
            try:
                self.on_room_finished(room)
            except Exception:  # pylint: disable=broad-exception-caught
                logger.exception('房间收尾失败 room=%s', room.id)

    def shutdown(self) -> None:
        """停止后台线程（测试用）。"""
        self._stop.set()
        self.executor.shutdown(wait=True)
        if self._lock_file is not None:
            self._lock_file.close()
            self._lock_file = None
