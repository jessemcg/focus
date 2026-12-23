"""Display-only record margins. Never supplies exclusions to Find or research."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import re
from threading import Event

from . import page_furniture_contract as contract
from . import margin_patterns as patterns
from .quote_navigation import _read_inside

_PRINTED = re.compile(r'\d{1,4}[-/]\d{1,2}[-/]\d{1,4}\s+\d{1,2}:\d{2}(?::\d{2})?\s*(?:[ap]\.?m\.?)?', re.I)


def _repeated_footer(root: Path, page: int, footer: str) -> bool:
    # Only probe neighbors for a standalone date + time, never for ordinary dates.
    for neighbor in (page - 1, page + 1):
        if neighbor < 1:
            continue
        try:
            raw = _read_inside(root, f'text_pages/{neighbor:04}.txt', 256 * 1024)
            if raw.decode().rstrip().splitlines()[-1].strip() == footer:
                return True
        except (OSError, ValueError, IndexError):
            continue
    return False


def simple_margins(text: str, root: Path, page: int, label, reporter: bool, *, lines=None) -> list[tuple[int, int]]:
    if lines is None:
        lines = patterns.rows(text)
    if len(lines) < 2:
        return []
    spans = patterns.structural(lines, page, label, text)
    bottom = lines[-1]
    if _PRINTED.fullmatch(bottom.value) and ((reporter and spans) or _repeated_footer(root, page, bottom.value)):
        spans.append((bottom.start, bottom.end))
    return spans


@dataclass(frozen=True)
class ReviewedMargins:
    digest: bytes
    lines: frozenset[str]

    def spans(self, page: int, text: str) -> list[tuple[int, int]]:
        if sha256(text.encode()).digest() != self.digest:
            return []
        # Contract line IDs count nonblank rows, independent of CRLF conversion.
        return [(row['start'], row['end']) for row in contract.lines(page, text)
                if row['id'] in self.lines]


def load_reviewed(root: Path, pages: tuple[int, ...], cancel: Event, *,
                  reserved: dict[int, set[int]] | None = None) -> dict[int, ReviewedMargins]:
    """Validate the optional evidence off the UI thread, retaining no page text."""
    digests = {}
    evidence = _read_inside(root, contract.PATH, 64 * 1024 * 1024)

    def stop():
        if cancel.is_set():
            raise InterruptedError

    def read(path):
        stop()
        if path == contract.PATH:
            return evidence
        if not path.startswith('text_pages/'):
            return _read_inside(root, path, 64 * 1024 * 1024)
        raw = _read_inside(root, path, 16 * 1024 * 1024)
        normalized = raw.replace(b'\r\n', b'\n').replace(b'\r', b'\n')
        digests[int(Path(path).stem)] = sha256(normalized).digest()
        return raw

    decisions = contract.load(read, pages, stop)
    # Only consume documents whose full payload the shared validator rebuilt.
    # At interior edges honor the corresponding break veto independently.
    approved = {doc['identity'] for doc in decisions.documents.values()}
    result = {}
    for doc in contract.decode(evidence)['documents']:
        stop()
        if not isinstance(doc, dict):
            continue
        if reserved is not None:
            # The local detector cannot overrule a keep, uncertainty, or veto.
            # Reserve all assessed lines; only the validator can restore positives.
            for group in doc.get('groups', {}).values():
                for line in group['instances']:
                    match = re.fullmatch(r'p(\d+)l(\d+)', line)
                    if match:
                        reserved.setdefault(int(match[1]), set()).add(int(match[2]))
        if not isinstance(doc.get('identity'), str) or doc['identity'] not in approved:
            continue
        for row in doc['pages']:
            n = row['file_page']
            if row['review'] != 'reviewed':
                continue
            allowed = set()
            if n == doc['first'] or n - 1 in decisions.documents:
                allowed.add('top')
            if n == doc['last'] or n in decisions.documents:
                allowed.add('bottom')
            lines = frozenset(s['line'] for s in row['excluded_spans']
                              if doc['groups'][s['group']]['edge'] in allowed)
            if lines:
                result[n] = ReviewedMargins(digests[n], lines)
    return result
