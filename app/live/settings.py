"""实时字幕配置，全部来自环境变量。"""
from dataclasses import dataclass
import os
from pathlib import Path

TRANSCRIPTION_DELAY_OPTIONS = ('minimal', 'low', 'medium', 'high', 'xhigh')
_REPO_ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class LiveSettings:
    """一次进程生命周期内不变的配置。"""
    api_key: str = ''
    base_url: str = 'https://api.openai.com/v1'
    transcribe_model: str = 'gpt-live-transcribe'
    transcribe_delay: str = 'medium'
    translate_model: str = 'gpt-6-luna'
    translate_effort: str = 'none'
    # 翻译成本远低于转写（见 docs/AUDIO_ARCHITECTURE.md），默认用 Fast 换首字延迟。
    translate_tier: str = 'fast'
    translate_workers: int = 12
    data_dir: Path = _REPO_ROOT / 'data' / 'live'

    @classmethod
    def from_env(cls) -> 'LiveSettings':
        """读取环境变量；非法的 delay 回退默认值，避免一条配置拖垮整场会议。"""
        delay = os.getenv('TRANSCRIPTION_DELAY', 'medium').strip().lower()
        if delay not in TRANSCRIPTION_DELAY_OPTIONS:
            delay = 'medium'
        data_dir = os.getenv('LIVE_DATA_DIR', '').strip()
        return cls(
            api_key=os.getenv('OPENAI_API_KEY', '').strip(),
            base_url=(os.getenv('OPENAI_BASE_URL', '').strip()
                      or 'https://api.openai.com/v1').rstrip('/'),
            transcribe_model=os.getenv('TRANSCRIPTION_MODEL',
                                       'gpt-live-transcribe').strip(),
            transcribe_delay=delay,
            translate_model=os.getenv('LIVE_TRANSLATE_MODEL', 'gpt-6-luna').strip(),
            translate_effort=os.getenv('LIVE_TRANSLATE_REASONING_EFFORT',
                                       'none').strip(),
            translate_tier=os.getenv('LIVE_TRANSLATE_SERVICE_TIER', 'fast').strip(),
            translate_workers=max(1, int(os.getenv('LIVE_TRANSLATE_WORKERS', '12'))),
            data_dir=Path(data_dir) if data_dir else _REPO_ROOT / 'data' / 'live',
        )
