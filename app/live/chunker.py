"""把流式转写切成可翻译的子句。

策略是只追加（append-only）：一个子句一旦送去翻译，译文就接在后面、不再回改，整轮
说完才做一次定稿。AlignAtt4LLM（IWSLT 2026）和 rma131/live-captions 的结论都是——
反复重译半句会闪烁，甚至把意思翻反，读字幕的人跟不上。

切分优先级：句末标点 > 足够长时的逗号 > 太长强切 > 说话停顿过久。
"""
from dataclasses import dataclass

from app.live.langs import LANGUAGES, speech_units

_HARD_CJK = '。！？；…'
_HARD_ASCII = '.!?;'
_SOFT = '，,、：:—'
_CLOSERS = '"\'”’）)」』】》]'
_ABBREVIATIONS = {
    'e.g', 'i.e', 'etc', 'vs', 'mr', 'mrs', 'ms', 'dr', 'prof', 'inc', 'ltd'
}
# 句末的英文句点要等一下才能确认（"3." 可能变成 "3.14"）。
_TRAILING_DOT_SETTLE_SECONDS = 0.35


@dataclass(frozen=True)
class ChunkPolicy:
    """切分阈值，单位是 langs.speech_units（约 4~5 个单位/秒）。"""
    soft_min: int = 12
    force: int = 36
    stall_min: int = 6
    stall_seconds: float = 2.2


DEFAULT_POLICY = ChunkPolicy()
# 日语、韩语动词在句末：过早切分的译文可能和整句意思相反。
VERB_FINAL_POLICY = ChunkPolicy(soft_min=20, force=44, stall_min=10, stall_seconds=3.5)


def policy_for(code: str) -> ChunkPolicy:
    """取某种语言的切分策略。"""
    lang = LANGUAGES.get(code)
    return VERB_FINAL_POLICY if lang is not None and lang.verb_final else DEFAULT_POLICY


def _word_before(text: str, index: int) -> str:
    start = index
    while start > 0 and not text[start - 1].isspace():
        start -= 1
    return text[start:index].lower()


def _skip_closers(text: str, index: int) -> int:
    while index < len(text) and text[index] in _CLOSERS:
        index += 1
    return index


def _last_sentence_cut(tail: str, idle_seconds: float) -> int:
    """最后一个已确认的句子边界（切点位于标点之后），没有则返回 0。"""
    cut = 0
    for index, char in enumerate(tail):
        if char in _HARD_CJK:
            cut = _skip_closers(tail, index + 1)
        elif char in _HARD_ASCII:
            after = _skip_closers(tail, index + 1)
            if after >= len(tail):
                if idle_seconds >= _TRAILING_DOT_SETTLE_SECONDS:
                    cut = after
                continue
            next_char = tail[after]
            if not next_char.isspace() and next_char.isascii():
                continue  # 3.14、v1.2、example.com
            if char == '.' and _word_before(tail, index) in _ABBREVIATIONS:
                continue
            cut = after
    return cut


def _last_soft_cut(tail: str, minimum_units: int) -> int:
    """最后一个逗号类边界，且它之前已经积累了足够的内容。"""
    for index in range(len(tail) - 1, -1, -1):
        if tail[index] not in _SOFT:
            continue
        following = tail[index + 1] if index + 1 < len(tail) else ''
        if following.isdigit():
            continue  # 1,000
        if speech_units(tail[:index + 1]) >= minimum_units:
            return index + 1
    return 0


def _is_word_char(char: str) -> bool:
    """会被空格分词的字符：ASCII 字母数字、带重音的拉丁字母、西里尔字母。"""
    if char.isascii():
        return char.isalnum()
    return char.isalpha() and (char < '\u0250' or '\u0400' <= char <= '\u04ff')


def _word_boundary_cut(tail: str) -> int:
    """在词边界切，避免把还没说完的单词送去翻译。

    结尾是 CJK 字符时整段可切；结尾是拉丁字母时退到最后一个非单词字符之后。
    """
    if not tail or not _is_word_char(tail[-1]):
        return len(tail)
    for index in range(len(tail) - 1, -1, -1):
        if not _is_word_char(tail[index]):
            return index + 1
    return 0


def next_cut(tail: str,
             policy: ChunkPolicy = DEFAULT_POLICY,
             *,
             final: bool = False,
             idle_seconds: float = 0.0,
             age_seconds: float = 0.0) -> int:
    """返回 tail 中应切出的前缀长度；还不该切则返回 0。

    :param tail: 尚未送去翻译的转写文本
    :param final: 这一轮已定稿，剩余内容全部切出
    :param idle_seconds: 距离文本上次增长的时间
    :param age_seconds: 距离上一次切分（或本轮开始）的时间
    """
    if not tail.strip():
        return 0
    if final:
        return len(tail)

    sentence = _last_sentence_cut(tail, idle_seconds)
    if sentence:
        return sentence

    units = speech_units(tail)
    if units >= policy.soft_min:
        soft = _last_soft_cut(tail, policy.soft_min)
        if soft:
            return soft
    if units >= policy.force:
        return _word_boundary_cut(tail)
    if units >= policy.stall_min and age_seconds >= policy.stall_seconds:
        return _word_boundary_cut(tail)
    return 0
