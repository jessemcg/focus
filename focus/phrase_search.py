"""Find's phrase engine. Positions are raw Unicode offsets until presentation."""
from __future__ import annotations

import hashlib
import re
import unicodedata
from bisect import bisect_left, bisect_right
from collections import defaultdict, deque
from dataclasses import dataclass
from functools import cached_property

from .quote_navigation import normalize_source_display
from .transcript_reading import search_layout, search_projection

MAX_BREAKS = 2
MAX_INTERWORD_NUMERIC_INSERTS = 1
MAX_INTERWORD_NUMERIC_DIGITS = 8
NORMALIZE_REPLACEMENTS = {
    '’': "'", '‘': "'", '“': '"', '”': '"', '–': '-', '—': '-',
    '\u00A0': ' ', '·': ' ', '•': ' ', '|': ' ',
}


def normalize_quotes_dashes(text: str) -> str:
    text = unicodedata.normalize('NFKC', text)
    for src, dst in NORMALIZE_REPLACEMENTS.items():
        text = text.replace(src, dst)
    return text


def normalize_text_for_search(text: str) -> str:
    return normalize_quotes_dashes(text.replace('\r\n', '\n').replace('\r', '\n'))


def normalize_text_for_search_with_map(text: str) -> tuple[str, list[int]]:
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    normalized = normalize_quotes_dashes(text)
    if text.isascii():
        return normalized, list(range(len(text)))
    return normalized, _offsets(text, normalized)[0]


def preprocess_phrase(phrase: str) -> str:
    return normalize_quotes_dashes(phrase)


def build_word_pattern(word: str) -> str:
    parts = []
    for i, ch in enumerate(word):
        if ch == '-':
            parts.append(r'\-(?:[ ]*\n[ ]*)?')
        elif ch in ("'", '"'):
            parts.append(r"['\"]")
        else:
            parts.append(re.escape(ch))
        if ch.isalnum() and i + 1 < len(word) and word[i + 1].isalnum():
            parts.append(r'(?:[ ]+)?')
    return ''.join(parts)


def build_pattern(phrase: str, max_breaks: int = MAX_BREAKS) -> str:
    words = [build_word_pattern(w) for w in re.split(r'\s+', phrase) if w]
    newline_alts = [r'(?:[ \t]*\n)' * count + r'[ \t]*' for count in range(1, max_breaks + 1)]
    sep_base = '(?:' + '|'.join([r'(?:[ \t]+)', *newline_alts]) + ')'
    numeric_bridge = (rf'(?:\d{{1,{MAX_INTERWORD_NUMERIC_DIGITS}}}[ \t]*)'
                      rf'{{0,{MAX_INTERWORD_NUMERIC_INSERTS}}}')
    optional_quotes = r"['\"]*"
    sep = optional_quotes + sep_base + numeric_bridge + optional_quotes
    return '(?x)' + sep.join(words)


@dataclass(frozen=True)
class Query:
    regex: re.Pattern[str]
    multiple: bool
    required: str = ''


def compile_query(text: str) -> Query | None:
    phrase = preprocess_phrase(text)
    words = phrase.split()
    if not words:
        return None
    # Every ASCII letter run is literal except for optional ASCII spaces.
    runs = re.findall('[a-zA-Z]{3,}', phrase) if phrase.isascii() else []
    return Query(re.compile(build_pattern(phrase), re.I | re.S), len(words) > 1,
                 max(runs, key=len, default='').lower())


def link_queries(phrases, split_link_phrase):
    compiled = {}
    result = {}
    for original in phrases:
        clean = split_link_phrase(original)[0]
        if clean not in compiled:
            compiled[clean] = compile_query(clean)
        result[original] = compiled[clean]
    return result


def _offsets(text, normalized):
    if text.isascii():
        return range(len(text)), None
    chars, offsets = [], []
    for i, char in enumerate(text):
        for part in unicodedata.normalize('NFKC', char):
            chars.append(NORMALIZE_REPLACEMENTS.get(part, part))
            offsets.append(i)
    if ''.join(chars) == normalized:
        return offsets, None
    # NFKC can compose across codepoints (including Hangul) and reorder marks.
    # Equal decomposed characters preserve their order under canonical sorting.
    positions = defaultdict(deque)
    for index, char in enumerate(text):
        for part in unicodedata.normalize('NFKD', char):
            positions[part].append(index)
    starts, ends = [], []
    for char in unicodedata.normalize('NFKC', text):
        indices = [positions[p].popleft() for p in unicodedata.normalize('NFKD', char)]
        for _ in NORMALIZE_REPLACEMENTS.get(char, char):
            starts.append(min(indices))
            ends.append(max(indices) + 1)
    return starts, ends


class Page:
    def __init__(self, number, raw, hearing, digest=None):
        self.number = number
        self.raw = raw
        self._digest = digest
        self.text = raw.replace('\r\n', '\n').replace('\r', '\n')
        self.layout = search_layout(self.text) if hearing else None
        self.projected = (search_projection(self.text, layout=self.layout)[0]
                          if self.layout else self.text)
        self.normalized = normalize_text_for_search(self.projected)

    @cached_property
    def digest(self):
        return self._digest or hashlib.sha256(self.raw.encode()).hexdigest()

    @cached_property
    def newlines(self):
        return normalize_source_display(self.raw)[1] if '\r' in self.raw else None

    @cached_property
    def projection(self):
        if self.projected != self.text:
            return search_projection(self.text, mapped=True, layout=self.layout)[1]
        return None

    @cached_property
    def offsets(self):
        return _offsets(self.projected, self.normalized)

    def display(self, span):
        if self.newlines is None:
            return span
        return self.newlines[span[0]], self.newlines[span[1]]

    def original(self, start, end):
        offsets, ends = self.offsets
        if ends is None:
            a, b = offsets[start], offsets[end - 1] + 1
        else:
            a, b = min(offsets[start:end]), max(ends[start:end])
        if self.projection:
            a, b = self.projection.source_span(a, b)
        if self.newlines is not None:
            a, b = bisect_right(self.newlines, a) - 1, bisect_left(self.newlines, b)
        return a, b


class View:
    """One page, or one authorized pair with page-local normalized bounds."""
    def __init__(self, left, right=None, bounds=None):
        self.left, self.right = left, right
        self.text = left.normalized
        if right is not None:
            (self.start, end), (self.skip, stop) = bounds
            self.text = self.text[self.start:end]
            self.seam = len(self.text)
            self.text += '\n' + right.normalized[self.skip:stop]

    @cached_property
    def compact(self):
        return self.text.lower().replace(' ', '') if self.text.isascii() else None

    @cached_property
    def absent(self):
        return set()

    def occurrences(self, query, *, filtered=True):
        if query is None or (self.right is not None and not query.multiple):
            return
        if filtered and query.required and self.compact is not None:
            if query.required in self.absent:
                return
            if query.required not in self.compact:
                self.absent.add(query.required)
                return
        for match in query.regex.finditer(self.text):
            a, b = match.span()
            if b <= a:
                continue
            if self.right is None:
                yield self.left.original(a, b), None
            elif a < self.seam < b - 1:
                yield (self.left.original(self.start + a, self.start + self.seam),
                       self.right.original(self.skip, self.skip + b - self.seam - 1))
