"""Bounded page-edge recognition for the record viewer only."""
from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
import re
from threading import Event
import unicodedata

from .page_furniture_contract import official
from .quote_navigation import _read_inside, _relative

EDGE = 8
MAX_BYTES = 256 * 1024
_PEERS = 16
_DASH = r'[-‐‑‒–—―−]'
_DECORATED = re.compile(rf'{_DASH}+\s*(\d{{1,7}})\s*{_DASH}+')
_PAGE = re.compile(r'(?:(page)(?:\s*(:)\s*|\s+)|((?:\d+\s*)?[rc]t)\s+)?(\d{1,7})(?:\s*(?:of|/)\s*(\d{1,7}))?', re.I)
_TRAILING = re.compile(r'\bpage(?:\s*:\s*|\s+)\d{1,7}(?:\s*(?:of|/)\s*\d{1,7})?\s*[*_]*$', re.I)
_FIELDS = re.compile(r'\b(?:case|date|time|dept|department|division|no)\b', re.I)
_PRINT = re.compile(r'(?:printed|generated)(?:\s+(?:on|at))?\s*:?\s*\d{1,4}[-/]\d{1,2}[-/]\d{1,4}'
                    r'(?:\s+(?:at\s+)?\d{1,2}:\d{2}(?::\d{2})?\s*(?:[ap]\.?m\.?)?)?', re.I)
_MARK = re.compile(r'(?:continued on (?:the )?next page|end of (?:order|report|document|minutes|transcript))', re.I)
_TITLE = re.compile(r'(?:minute orders?|minutes|report|motion|proof of service|court minutes)', re.I)
# These are positive families, not a generic test for repeated text. In particular,
# even identical findings on every page must never qualify by repetition alone.
_COURT = re.compile(r'(?:the )?(?:superior|district|juvenile|municipal|appellate|supreme|united states district) court\b')
_NOTICE = re.compile(r'\b(?:confidential(?:ity)?|disclos\w*|disseminat\w*|redistribut\w*|unlawful|prohibited)\b')
_CERT = re.compile(r'^(?:i |i hereby )?(?:certif\w+|attest\w*)\b')
_BODY = re.compile(r'\b(?:orders?|ordered|finds?|findings?|hearing|appearances?|present|counsel|judge|'
                   r'petitioner|respondent|testimony|witness|continued|remain|effective|signed|served|'
                   r'visitation|custody|shall|must|directed|advised|advisement|proceedings|evidence)\b')
_FORM = re.compile(r'(?:judicial council of [a-z ]+|(?:form (?:no )?)?[a-z]{1,8} ?\d{2,6}[a-z]?) '
                   r'(?:rev(?:ised)?|eff|form|adopted|optional|mandatory)\b')
_CLOCK = re.compile(r'\d{1,2}/\d{1,2}/\d{4}\s*\d{1,2}:\d{2}:\d{2}(?:\s+[a-z0-9]{1,12})?', re.I)


@dataclass(frozen=True)
class Row:
    value: str
    start: int
    end: int

    @property
    def plain(self) -> str:
        return ' '.join(self.value.strip('*_ ').split())


def rows(text: str) -> list[Row]:
    if len(text) > MAX_BYTES:
        return []
    result = []
    for match in re.finditer(r'[^\r\n]+', text):
        value = match[0].strip()
        if value:
            start = match.start() + match[0].index(value)
            result.append(Row(value, start, start + len(value)))
    return result


def structural(lines: list[Row], page: int, label, text: str) -> list[tuple[int, int]]:
    if len(lines) < 2:
        return []
    spans = []
    last = len(lines) - 1
    pagination = set()
    for i in sorted(set(range(min(EDGE, last + 1))) | set(range(max(0, last + 1 - EDGE), last + 1))):
        row = lines[i]
        if len(row.value) > 512:
            continue
        value = row.plain
        outer = i in (0, last)
        bottom = i > last - EDGE
        decorated = _DECORATED.fullmatch(value)
        number = decorated[1] if decorated else value
        match = _PAGE.fullmatch(number)
        if match:
            name, colon, record, current, total = match.groups()
            confirmed = label and official(number, vars(label))
            padded = i == 0 and value == f'{page:04}' and value.startswith('0') and text[row.end:].startswith('\n\n')
            # Bare fractions can be dates or scores. Require pagination context.
            after_title = i > 0 and _TITLE.fullmatch(lines[i-1].plain)
            counter = (total and 0 < int(current) <= int(total) and
                       (name or 'of' in value.lower() and (outer or after_title)))
            if (counter or record or (name and not total and (outer or colon or after_title)) or padded
                    or (confirmed and (outer or decorated)) or (decorated and outer and not label)):
                pagination.add(i)
                spans.append((row.start, row.end))
        elif bottom and (_PRINT.fullmatch(value) or _MARK.fullmatch(value)):
            spans.append((row.start, row.end))
        elif i < EDGE:
            suffix = _TRAILING.search(row.value)
            if suffix and len(set(_FIELDS.findall(row.value[:suffix.start()].lower()))) >= 2:
                spans.append((row.start + suffix.start(), row.end))
    for i in pagination:
        # A title at the beginning of a short order is not a footer.
        if i >= max(2, len(lines) // 2, len(lines) - EDGE + 1) and _TITLE.fullmatch(lines[i-1].plain):
            spans.append((lines[i-1].start, lines[i-1].end))
    return sorted(spans)


@dataclass(frozen=True)
class Block:
    kind: str
    key: str
    start: int
    end: int


def _key(value: str) -> str:
    value = unicodedata.normalize('NFKC', value).casefold()
    return ' '.join(re.findall(r'[^\W_]+', value))


def candidates(lines: list[Row]) -> list[Block]:
    """Only complete administrative rows. Never expand through intervening prose."""
    blocks = []
    n = len(lines)
    if n < 3:
        return blocks
    for i in sorted(set(range(min(n, EDGE))) | set(range(max(0, n - EDGE), n))):
        if len(lines[i].value) > 512:
            continue
        for j in range(i, min(i + 4, n)):
            if len(lines[j].value) > 512:
                break
            key = _key(' '.join(line.plain for line in lines[i:j+1]))
            if not key or len(key) > 600:
                break
            # A statutory notice may regulate both use and disclosure. Allow
            # only those two obligations, not general judicial directions.
            guarded = key
            if key.startswith('pursuant ') and 'code' in key:
                guarded = re.sub(r'\b(?:shall|must) (?:be used only\b|not (?:be )?'
                                 r'(?=disclos|disseminat|redistribut))', '', key)
            if _BODY.search(guarded):
                continue
            kind = None
            end = lines[j].end
            if i < 3 and j < EDGE and _COURT.match(key):
                if not re.search(r'\b(?:case|no|date|time|department|division|page|filed|number)\b|\d', key):
                    if j == i or re.match(r'^(?:of|county|court of|district of)\b', _key(lines[j].plain)):
                        kind = 'court'
            elif i >= n - EDGE and i > 0:
                if (_NOTICE.search(key) and re.match(r'^(?:pursuant|confidential|notice|warning|this (?:document|report))\b', key)
                        and re.search(r'\b(?:code|rule|law|unauthorized|prohibited|prohibits|penalty)\b', key)
                        and lines[j].plain.endswith(('.', '!'))):
                    kind = 'notice'
                elif (_CERT.search(key) and 'copy' in key and 'original' in key and
                      key.endswith('clerk of the superior court') and i >= 3 and j + 3 == n - 1
                      and any(len(row.value.split()) >= 7 for row in lines[:i])):
                    by, clock, distribution = lines[j+1:j+4]
                    if (re.fullmatch(r'by\s*_{4,}', by.value, re.I) and _CLOCK.fullmatch(clock.plain)
                            and distribution.value.count('___') >= 3 and not _BODY.search(_key(clock.value))
                            and re.fullmatch(r'[A-Za-z ]{1,20}:?(?:\s*_{2,}[A-Za-z]{1,10}){3,}\.?', distribution.value)):
                        kind = 'certificate'
                        end = distribution.end
                elif _FORM.match(key) and j == i and len(key) <= 110:
                    kind = 'form'
            if kind:
                blocks.append(Block(kind, key, lines[i].start, end))
                if kind != 'court':
                    break
    return blocks


def peer_paths(page: int, peers: list[int], pages: list[int], paths: dict[int, Path]) -> list[Path]:
    """Prefer similar records but allow nearby physical pages across bad boundaries."""
    chosen = {}
    for group, limit in ((peers, 12), (pages, _PEERS)):
        at = bisect_left(group, page)
        nearby = group[max(0, at - _PEERS):at + _PEERS + 1]
        for n in sorted(nearby, key=lambda other: abs(other - page)):
            if n != page and n in paths:
                chosen[n] = paths[n]
            if len(chosen) >= limit:
                break
    return list(chosen.values())


def repeated(blocks: list[Block], root: Path, peers: list[Path], cancel: Event) -> list[tuple[int, int]]:
    votes = dict.fromkeys(blocks, 0)
    for path in peers:
        if cancel.is_set():
            return []
        try:
            text = _read_inside(root, _relative(path, root), MAX_BYTES).decode()
        except (ValueError, OSError):
            continue
        others = candidates(rows(text))
        for block, count in votes.items():
            if count >= 2:
                continue
            for other in others:
                if other.kind != block.kind:
                    continue
                a, b = block.key, other.key
                if a == b or (min(len(a), len(b)) >= 30 and abs(len(a)-len(b)) <= 6
                              and SequenceMatcher(None, a, b, autojunk=False).ratio() >= 0.94):
                    votes[block] += 1
                    break
        if all(count >= 2 for count in votes.values()):
            break
    return [(block.start, block.end) for block, count in votes.items() if count >= 2]
