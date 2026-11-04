"""术语表。

术语在三个地方起作用：

1. 识别时：canonical 作为 keywords 下发给 gpt-live-transcribe（openai_session）。
2. 上屏前：已知别名（历史识别错误）在这里做确定性替换，零延迟、零成本。
3. 翻译/定稿时：prompt_block() 进入翻译模型提示，处理音译类的未知错误。

别名绝不作为 keywords 下发——它们是已知的错误拼写，喂给 ASR 只会强化错误。
"""
from dataclasses import dataclass, field
import re
from typing import Iterable, Optional

_MAX_ENTRIES = 300
_MAX_PROMPT_ENTRIES = 200


@dataclass
class Term:
    """一条术语。"""
    canonical: str
    aliases: list[str] = field(default_factory=list)


def _alias_pattern(alias: str) -> str:
    pieces = [re.escape(piece) for piece in alias.split()]
    body = r'\s+'.join(pieces)
    # 拉丁词要有词边界（alias=“ez” 不能命中 “breezy”），CJK 没有词边界可言。
    prefix = r'(?<![A-Za-z0-9])' if alias[0].isascii() and alias[0].isalnum() else ''
    suffix = r'(?![A-Za-z0-9])' if alias[-1].isascii() and alias[-1].isalnum() else ''
    return f'{prefix}{body}{suffix}'


def _safe_to_normalize_case(canonical: str) -> bool:
    """只归一化不可能是普通单词的写法。

    meetingez -> MeetingEZ、gpt6 -> GPT6 是安全的；但术语表里的 Go、Slack、REST 不能
    这样做，否则 “we should go” 会被改成 “we should Go”。
    """
    return (canonical.isascii() and len(canonical) >= 4
            and re.search(r'[a-z][A-Z]|\d', canonical) is not None)


class TermBook:
    """一场会议的术语快照，创建后不再变化，可安全跨线程读取。"""

    def __init__(self, terms: Iterable[Term] = ()):
        merged: dict[str, Term] = {}
        for term in terms:
            canonical = (term.canonical or '').strip()
            if not canonical:
                continue
            existing = merged.setdefault(canonical.lower(), Term(canonical))
            for alias in term.aliases or []:
                alias = (alias or '').strip()
                if alias and alias.lower() != canonical.lower():
                    existing.aliases.append(alias)
            if len(merged) >= _MAX_ENTRIES:
                break
        self.terms = list(merged.values())
        self._replacements: dict[str, str] = {}
        self._regex = self._compile()

    def _compile(self) -> Optional[re.Pattern]:
        sources: list[str] = []
        for term in self.terms:
            for alias in term.aliases:
                if len(alias) >= 2:
                    self._replacements[re.sub(r'\s+', ' ',
                                              alias.lower())] = term.canonical
                    sources.append(alias)
            if _safe_to_normalize_case(term.canonical):
                self._replacements.setdefault(term.canonical.lower(), term.canonical)
                sources.append(term.canonical)
        if not sources:
            return None
        # 长的优先，避免短别名抢先命中长别名的前缀。
        sources.sort(key=len, reverse=True)
        return re.compile('|'.join(_alias_pattern(item) for item in sources),
                          re.IGNORECASE)

    def __bool__(self) -> bool:
        return bool(self.terms)

    def __len__(self) -> int:
        return len(self.terms)

    def fix(self, text: str) -> str:
        """把已知别名替换为标准写法。"""
        if not text or self._regex is None:
            return text
        return self._regex.sub(
            lambda match: self._replacements.get(
                re.sub(r'\s+', ' ',
                       match.group(0).lower()), match.group(0)), text)

    def prompt_block(self) -> str:
        """给翻译模型的术语段落；空表返回空串。"""
        lines = []
        for term in self.terms[:_MAX_PROMPT_ENTRIES]:
            if term.aliases:
                lines.append(f'- {term.canonical} (may be misheard as: '
                             f'{", ".join(term.aliases[:5])})')
            else:
                lines.append(f'- {term.canonical}')
        return '\n'.join(lines)


def parse_terms_text(text: Optional[str]) -> list[Term]:
    """解析手填术语：一行一条，``标准写法 | 别名 | 别名``。"""
    terms = []
    for line in (text or '').splitlines():
        parts = [part.strip() for part in line.split('|')]
        if parts and parts[0]:
            terms.append(Term(parts[0], [part for part in parts[1:] if part]))
    return terms
