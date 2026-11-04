"""跨音源去重。

多个共用音源几乎必然串音：同一间会议室的两支麦、把远端声音外放的会议室麦和直接
采集的会议 App 音频，都会把同一句话各转写一遍。没有跨设备的音频时钟，也没有声纹，
能依赖的只有“时间重叠 + 文本高度重合”。

误判的代价不对称：多显示一行重复只是有点烦，藏掉一句真话是丢内容。对话里复述对方
的词很常见（“下周必须确认吗？”“下周必须确认。”），所以两条都要满足：

- 时间上必须重叠（调用方负责筛选候选）：串音和原声同时发生，复述发生在对方说完之后。
- 文本上用 token 序列的连续匹配块判断，要求按序出现、长度至少为 2 的连续块，比词袋
  相似度更能抵抗“都是常用词”造成的误判。
"""
from difflib import SequenceMatcher
from typing import Iterable, NamedTuple, Optional
import unicodedata

DUPLICATE_THRESHOLD = 0.7
# 比这更短的片段证据不足，只有完全相同才算重复。
MIN_TOKENS_FOR_FUZZY = 3
_MIN_BLOCK = 2
MIN_LIVE_TOKENS = 2


class Candidate(NamedTuple):
    """另一路音源的一段转写。live 表示还没定稿，后面还会有内容。"""
    segment_id: str
    source_id: str
    tokens: list[str]
    live: bool = False


def tokenize(text: str) -> list[str]:
    """CJK 按字、拉丁按词，统一小写、丢弃标点。"""
    tokens: list[str] = []
    word: list[str] = []
    for char in unicodedata.normalize('NFKC', text or '').lower():
        if char.isascii() or 'À' <= char <= 'ɏ' or 'Ѐ' <= char <= 'ӿ':
            if char.isalnum() or char == "'":
                word.append(char)
                continue
        if word:
            tokens.append(''.join(word))
            word = []
        if unicodedata.category(char)[0] == 'L':
            tokens.append(char)
    if word:
        tokens.append(''.join(word))
    return tokens


def _coverage(tokens: list[str], window: list[str]) -> float:
    """tokens 中有多大比例，能在 window 里按序找到连续块。"""
    if not tokens or not window:
        return 0.0
    matcher = SequenceMatcher(None, tokens, window, autojunk=False)
    matched = sum(block.size for block in matcher.get_matching_blocks()
                  if block.size >= _MIN_BLOCK)
    return matched / len(tokens)


def _score(tokens: list[str], group: list[Candidate], final: bool) -> float:
    """tokens 和同一音源的这组候选段的重合度。

    对方已经说完时，直接比较全部内容。

    对方还在说时，只比较它已经说到的部分：两路转写不会同步，这一路领先几个词不代表内容
    不同。这段话可能从任何一个候选段开始对应（前面的段也许是刚结束的上一句），所以每个
    起点都要试，不能让上一句的长度把截断撑没了。

    这一路已经定稿就不会再评估了，判错没有机会翻回来。对方才开了个头的时候，这点证据
    不足以藏掉一句话：两个人同时说“好的”，后面完全可以是两句不同的话。
    """
    if not group[-1].live:
        return _coverage(tokens, [token for item in group for token in item.tokens])
    best = 0.0
    for start in range(len(group)):
        window = [token for item in group[start:] for token in item.tokens]
        if final and len(window) * 2 < len(tokens):
            continue
        best = max(best, _coverage(tokens[:len(window)], window))
    return best


def needs_more_evidence(candidates: Iterable[Candidate]) -> bool:
    """对方刚开口，几乎还没有内容可比：再等等，别急着判定“不重复”。"""
    return any(item.live and len(item.tokens) < MIN_LIVE_TOKENS for item in candidates)


def find_duplicate(tokens: list[str],
                   source_id: str,
                   candidates: Iterable[Candidate],
                   threshold: float = DUPLICATE_THRESHOLD,
                   final: bool = False) -> Optional[str]:
    """判断 tokens 是否已被其他音源说过，返回对应 segment id。

    按音源把候选段拼起来比较，因为两路的断句未必一致：A 路一段长话，可能对应 B 路
    连续两段短话。final 表示 tokens 这段话已经定稿。
    """
    by_source: dict[str, list[Candidate]] = {}
    for candidate in candidates:
        if candidate.source_id != source_id and candidate.tokens:
            by_source.setdefault(candidate.source_id, []).append(candidate)
    if not tokens or not by_source:
        return None

    if len(tokens) < MIN_TOKENS_FOR_FUZZY:
        for group in by_source.values():
            for candidate in group:
                if candidate.tokens == tokens:
                    return candidate.segment_id
        return None

    best_score, best_group = 0.0, None
    for group in by_source.values():
        score = _score(tokens, group, final)
        if score > best_score:
            best_score, best_group = score, group
    if best_group is None or best_score < threshold:
        return None
    return max(best_group, key=lambda item: _coverage(tokens, item.tokens)).segment_id
