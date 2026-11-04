"""语言表、脚本分析和按语种归栏。

gpt-live-transcribe 不返回检测语言，而字幕必须知道一段话该放哪一栏。这里用脚本
特征做零延迟判断：跨脚本语对（中/英、日/英……）几乎不会错，同脚本语对（英/法……）
退回停用词统计；判断不了就标 ``mixed``，交给翻译模型同时渲染两栏。
"""
from dataclasses import dataclass
import re
from typing import Optional


@dataclass(frozen=True)
class Language:
    """一种会议语言。"""
    code: str
    label: str  # 给人看的名字
    short: str  # 窄屏上的切换按钮
    prompt_name: str  # 给翻译模型看的名字
    asr_code: str  # gpt-live-transcribe 的 languages 取值
    script: str  # han / kana / hangul / cyrillic / latin
    verb_final: bool = False  # 动词在句末，半句翻译容易翻反，切分要更保守


LANGUAGES = {
    lang.code: lang
    for lang in (
        Language('zh', '中文（简体）', '中', 'Simplified Chinese', 'zh', 'han'),
        Language('zh-tw', '中文（繁體）', '繁', 'Traditional Chinese', 'zh-tw', 'han'),
        Language('en', 'English', 'EN', 'English', 'en', 'latin'),
        Language('ja', '日本語', '日', 'Japanese', 'ja', 'kana', verb_final=True),
        Language('ko', '한국어', '한', 'Korean', 'ko', 'hangul', verb_final=True),
        Language('es', 'Español', 'ES', 'Spanish', 'es', 'latin'),
        Language('fr', 'Français', 'FR', 'French', 'fr', 'latin'),
        Language('de', 'Deutsch', 'DE', 'German', 'de', 'latin'),
        Language('pt', 'Português', 'PT', 'Portuguese', 'pt', 'latin'),
        Language('ru', 'Русский', 'RU', 'Russian', 'ru', 'cyrillic'),
    )
}

_STOPWORDS = {
    'en': {
        'the', 'a', 'an', 'is', 'are', 'was', 'were', 'and', 'or', 'but', 'of', 'to',
        'in', 'on', 'for', 'with', 'that', 'this', 'it', 'we', 'you', 'i', 'they',
        'have', 'has', 'do', 'does', 'not', 'will', 'can', "let's", 'so', 'what'
    },
    'es': {
        'el', 'la', 'los', 'las', 'un', 'una', 'es', 'son', 'y', 'o', 'pero', 'de',
        'en', 'para', 'con', 'que', 'esto', 'nosotros', 'no', 'por', 'se', 'lo', 'muy'
    },
    'fr': {
        'le', 'la', 'les', 'un', 'une', 'des', 'est', 'sont', 'et', 'ou', 'mais', 'de',
        'du', 'en', 'pour', 'avec', 'que', 'ce', 'cette', 'nous', 'vous', 'je', 'pas',
        'ne', 'sur', 'dans'
    },
    'de': {
        'der', 'die', 'das', 'ein', 'eine', 'ist', 'sind', 'und', 'oder', 'aber', 'von',
        'zu', 'in', 'für', 'mit', 'dass', 'wir', 'sie', 'ich', 'nicht', 'auf', 'den'
    },
    'pt': {
        'o', 'a', 'os', 'as', 'um', 'uma', 'é', 'são', 'e', 'ou', 'mas', 'de', 'em',
        'para', 'com', 'que', 'isso', 'nós', 'não', 'por', 'se', 'muito', 'do', 'da'
    },
}

_LATIN_WORD = re.compile(r"[^\W\d_]+(?:'[^\W\d_]+)?", re.UNICODE)


def normalize_language(value: Optional[str]) -> Optional[str]:
    """把 zh-CN / zh_TW / en-US 这类写法归一到 LANGUAGES 的键；不认识返回 None。"""
    code = (value or '').strip().lower().replace('_', '-')
    if not code:
        return None
    if code in ('zh-tw', 'zh-hk', 'zh-hant'):
        return 'zh-tw'
    base = code.split('-')[0]
    return base if base in LANGUAGES else None


def _is_han(char: str) -> bool:
    return '一' <= char <= '鿿' or '㐀' <= char <= '䶿'


def _is_kana(char: str) -> bool:
    return '぀' <= char <= 'ヿ'


def _is_hangul(char: str) -> bool:
    return '가' <= char <= '힯' or 'ᄀ' <= char <= 'ᇿ'


def _is_cyrillic(char: str) -> bool:
    return 'Ѐ' <= char <= 'ӿ'


def _is_ascii_or_latin_letter(char: str) -> bool:
    return char.isalpha() and char < 'ɐ'


@dataclass(frozen=True)
class ScriptProfile:
    """一段文本的脚本计数。"""
    han: int = 0
    kana: int = 0
    hangul: int = 0
    cyrillic: int = 0
    latin_words: int = 0


def profile(text: str) -> ScriptProfile:
    """统计各脚本的字符/词数。"""
    han = kana = hangul = cyrillic = 0
    latin_only = []
    for char in text:
        if _is_han(char):
            han += 1
        elif _is_kana(char):
            kana += 1
        elif _is_hangul(char):
            hangul += 1
        elif _is_cyrillic(char):
            cyrillic += 1
        latin_only.append(
            char if _is_ascii_or_latin_letter(char) or char == "'" else ' ')
    words = len(''.join(latin_only).split())
    return ScriptProfile(han, kana, hangul, cyrillic, words)


def speech_units(text: str) -> int:
    """粗略的“说话量”：表意/音节字 1 个单位，拉丁/西里尔词 2 个单位（约等于同等时长）。"""
    prof = profile(text)
    cyrillic_words = len(re.findall(r'[Ѐ-ӿ]+', text))
    return prof.han + prof.kana + prof.hangul + 2 * (prof.latin_words + cyrillic_words)


def _script_score(lang: Language, prof: ScriptProfile) -> float:
    """这段文本里有多少是用该语言的脚本写的（与 speech_units 同量纲）。"""
    if lang.script == 'han':
        return float(prof.han)
    if lang.script == 'kana':
        # 没有假名的纯汉字可能是日语也可能是中文，给低权重，靠对方语种裁决。
        return prof.kana + prof.han * (1.0 if prof.kana else 0.3)
    if lang.script == 'hangul':
        return float(prof.hangul)
    if lang.script == 'cyrillic':
        return float(prof.cyrillic) * 0.4
    return prof.latin_words * 2.0


@dataclass(frozen=True)
class LaneGuess:
    """归栏结果。``lane`` 为 None 表示完全判断不了（如只有数字）。"""
    lane: Optional[int]
    mixed: bool


def _stopword_score(code: str, text: str) -> int:
    words = _STOPWORDS.get(code)
    if not words:
        return 0
    return sum(1 for word in _LATIN_WORD.findall(text.lower()) if word in words)


def classify(text: str, codes: list[str], sticky: Optional[int] = None) -> LaneGuess:
    """判断一段文本属于哪一栏。

    ``mixed=True`` 表示两种语言都有明显成分或无法判断，这时两栏都由翻译模型渲染，
    而不是把原文直接放进其中一栏。``sticky`` 是该音源上一段话的栏位，用作平局兜底。
    """
    if len(codes) < 2:
        return LaneGuess(0, False)

    first, second = LANGUAGES[codes[0]], LANGUAGES[codes[1]]
    prof = profile(text)

    if first.script == second.script:
        return _classify_same_script(text, codes, sticky)

    # 中文 vs 日文：有假名就是日文，没有就是中文。
    if {first.script, second.script} == {'han', 'kana'}:
        lane = (0 if first.script == 'kana' else 1) if prof.kana else (
            0 if first.script == 'han' else 1)
        if not prof.han and not prof.kana:
            return LaneGuess(sticky, sticky is None)
        return LaneGuess(lane, False)

    score_a = _script_score(first, prof)
    score_b = _script_score(second, prof)
    total = score_a + score_b
    if total == 0:
        return LaneGuess(sticky, sticky is None)
    lane = 0 if score_a >= score_b else 1
    minority = min(score_a, score_b)
    # 中文里夹一两个英文词（sprint、deadline）不算混说：原文仍然可以直接上屏。
    return LaneGuess(lane, minority / total >= 0.3 and minority >= 5)


def _classify_same_script(text: str, codes: list[str],
                          sticky: Optional[int]) -> LaneGuess:
    score_a = _stopword_score(codes[0], text)
    score_b = _stopword_score(codes[1], text)
    if score_a == score_b:
        return LaneGuess(sticky if sticky is not None else 0, True)
    lane = 0 if score_a > score_b else 1
    return LaneGuess(lane, min(score_a, score_b) * 2 > max(score_a, score_b))


def join_parts(code: str, parts: list[str]) -> str:
    """拼接同一栏的多个片段：无空格语言直接连，其余在需要时补空格。"""
    lang = LANGUAGES.get(code)
    no_space = lang is not None and lang.script in ('han', 'kana')
    output = ''
    for part in parts:
        piece = (part or '').strip()
        if not piece:
            continue
        if not output:
            output = piece
        elif no_space and not (output[-1].isascii() and piece[0].isascii()):
            output += piece
        else:
            output += ' ' + piece
    return output
