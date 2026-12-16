"""Read-only occurrence evidence for Agent answers, independent of Find and retrieval."""
from __future__ import annotations

import hashlib
import os
import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from threading import Event

from .core import (PAGE_RE, RecordLayout, normalize_text_for_search,
                   normalize_text_for_search_with_map)
from .profile_artifacts import source_map_profile_metadata
from .profile_contract import _json
from .quote_navigation import _read_inside, _relative, normalize_source_display
from .record_categories import Category, HearingPage, classify_pages, hearing_pages, positive_page
from .transcript_reading import search_projection

PAGE_LIMIT = 16 * 1024 * 1024
METADATA_LIMIT = 64 * 1024 * 1024
MONTHS = 'january february march april may june july august september october november december'.split()
TYPES = {c.value: c for c in Category} | {'minutes': Category.MINUTE_ORDER}


@dataclass(frozen=True)
class Inventory:
    layout: RecordLayout
    pages: tuple[tuple[int, Path], ...]


@dataclass(frozen=True)
class Source:
    category: Category = Category.UNKNOWN
    identity: str | tuple = ''
    when: date | None = None
    title: str = ''
    citation: str = ''
    hearing: HearingPage | None = None


@dataclass(frozen=True)
class Hit:
    source: Source
    page: int
    span: tuple[int, int]
    digest: str
    continuation: Hit | None = None

    @property
    def order(self):
        return self.source.when is None, self.source.when or date.max, self.page, self.span[0]


@dataclass(frozen=True)
class Badge:
    hit: Hit
    count: int | None
    undated: bool


@dataclass
class _Group:
    """Retain one destination, not a list of every matching page."""
    first: Hit | None = None
    identities: set = field(default_factory=set)
    undated: bool = False

    def add(self, hit: Hit) -> None:
        if self.first is None or hit.order < self.first.order:
            self.first = hit
        self.identities.add(hit.source.identity)
        self.undated |= hit.source.when is None

    def badge(self, incomplete: bool) -> Badge:
        assert self.first is not None
        count = None if incomplete or '' in self.identities else len(self.identities)
        return Badge(self.first, count, self.undated)


@dataclass(frozen=True)
class Result:
    badges: tuple[Badge, ...] = ()
    unclassified: bool = False
    partial: bool = False


@dataclass(frozen=True)
class Scan:
    results: dict[str, Result]
    fingerprint: tuple


def _date(value: object) -> date | None:
    if not isinstance(value, str):
        return None
    value = value.strip().lower()
    try:
        if re.fullmatch(r'\d{4}-\d\d-\d\d', value):
            return date.fromisoformat(value)
        if match := re.fullmatch(r'(\d{1,2})[./-](\d{1,2})[./-](\d{4})', value):
            month, day, year = map(int, match.groups())
            return date(year, month, day)
        if match := re.fullmatch(r'([a-z]+)\.?\s+(\d{1,2}),?\s+(\d{4})', value):
            name, day, year = match.groups()
            for month, full in enumerate(MONTHS, 1):
                if name in (full, full[:3]) or (month == 9 and name == 'sept'):
                    return date(int(year), month, int(day))
    except ValueError:
        pass
    return None


def _range(row):
    return positive_page(row.get('start_page')), positive_page(row.get('end_page'))


def _label(row, *keys) -> str:
    for key in keys:
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return ' '.join(value[:256].replace('\x00', '').split()).encode('utf-8', 'replace').decode()
    return ''


def _sources(pages, transcript, mapping, boundaries, paths):
    # Physical membership is evidence, never the logical motion packet or its lead.
    docs = {}
    for doc in mapping.get('documents', []):
        key = doc.get('id')
        if isinstance(key, str) and key.strip():
            docs[key] = doc if key not in docs else None
    rows = {}
    evidence = []
    members = {}
    bad = set()
    for row in mapping['pages']:
        page = positive_page(row.get('file_page'))
        if page not in paths:
            continue
        filename = Path(paths[page]).name
        if (page in rows or row.get('text_path', paths[page]) != paths[page]
                or row.get('file_name', filename) != filename):
            bad.add(page)
        rows[page] = row
        ids = row.get('document_ids', [])
        if ids == [] or ids is None:
            continue
        if not isinstance(ids, list) or len(ids) != 1 or not isinstance(ids[0], str):
            bad.add(page)
            continue
        doc = docs.get(ids[0])
        if not doc:
            bad.add(page)
            continue
        kind = TYPES.get(str(doc.get('type')), Category.UNKNOWN)
        first, last = _range(doc)
        if kind == Category.UNKNOWN or not first or not last or not first <= page <= last:
            bad.add(page)
            continue
        members[page] = doc
        evidence.append({'file_page': page, 'page_type': 'RT_body' if kind == Category.HEARING
                         else 'CT_' + kind.value})
    strict = classify_pages(pages, transcript, mapping | {'pages': mapping['pages'] + evidence}, boundaries)
    hearings = hearing_pages((p for p in pages if strict[p].category == Category.HEARING),
                             transcript, mapping, boundaries[Category.HEARING])
    fallback = defaultdict(list)
    for records in boundaries.values():
        for record in records:
            first, last = _range(record)
            if first and last and first <= last:
                for page in pages[bisect_left(pages, first):bisect_right(pages, last)]:
                    # Only distinguish zero, one, and ambiguous boundary matches.
                    if len(fallback[page]) < 2:
                        fallback[page].append(record)
    # Reconcile a boundary-only page with an explicitly identified sibling page.
    by_range = defaultdict(set)
    for page, doc in members.items():
        by_range[strict[page].category, *_range(doc)].add(doc['id'])
    sources = {}
    for page in pages:
        kind = strict[page].category
        if page in bad or kind == Category.UNKNOWN:
            sources[page] = Source()
            continue
        row = rows.get(page, {})
        doc = members.get(page, {})
        candidates = fallback[page]
        boundary = candidates[0] if len(candidates) == 1 else {}
        if ((doc and boundary and _range(doc) != _range(boundary))
                or (strict[page].provenance == 'boundary' and not boundary)):
            sources[page] = Source()
            continue
        identity = doc.get('id', '')
        if not doc and boundary:
            key = (kind, *_range(boundary))
            known = by_range[key]
            if len(known) == 1:
                identity = next(iter(known))
                doc = docs[identity]
            elif not known:
                identity = key
        dates = {parsed for item in (doc, boundary, row)
                 for field in ('date', 'hearing_date', 'report_date', 'motion_date')
                 if (parsed := _date(item.get(field)))}
        titles = ('title', 'report_name', 'motion_name', 'form_name', 'source_title', 'label')
        title = _label(doc, *titles) or _label(boundary, *titles)
        sources[page] = Source(kind, identity, next(iter(dates)) if len(dates) == 1 else None,
                               title, _label(row, 'citation_label'), hearings.get(page))
    return sources


def _metadata(inventory: Inventory):
    layout = inventory.layout
    root = layout.root
    hashes = []

    def read(path, default):
        relative = _relative(path, root)
        try:
            data = _read_inside(root, relative, METADATA_LIMIT)
        except FileNotFoundError:
            hashes.append((relative, None))
            return default
        hashes.append((relative, hashlib.sha256(data).digest()))
        return _json(data, 'source_metadata')

    manifest = read(root / 'manifest.json', {})
    files = manifest.get('files', {})

    # Check lexical paths before using layout paths (older layout readers resolve links).
    def checked(key, path, section=files):
        raw = section.get(key)
        if isinstance(raw, str) and raw.strip() and root / raw.strip() != path:
            raise ValueError('Layout changed or indirect path')
        return path

    checked('text_pages', layout.text_dir, manifest.get('dirs', {}))
    relative = {n: _relative(p, root) for n, p in inventory.pages}
    mapping = read(checked('source_map', layout.source_map_path,
                           files if 'source_map' in files else manifest.get('paths', {})), {'pages': []})
    source_map_profile_metadata(mapping)
    transcript = read(checked('transcript_page_numbers', layout.transcript_page_numbers_path), {})
    motion = files.get('motion_boundaries') or 'artifacts/motion_boundaries.json'
    boundaries = {kind: read(checked(key, path), []) for kind, key, path in (
        (Category.MOTION, 'motion_boundaries', root / motion),
        (Category.REPORT, 'report_boundaries', layout.report_boundaries_path),
        (Category.HEARING, 'hearing_boundaries', layout.hearing_boundaries_path),
        (Category.MINUTE_ORDER, 'minutes_boundaries', layout.minutes_boundaries_path))}
    for table in [mapping['pages'], mapping.get('documents', []), transcript.get('entries', []), *boundaries.values()]:
        if not isinstance(table, list) or not all(isinstance(row, dict) for row in table):
            raise ValueError('Invalid source metadata')
    return tuple(hashes), _sources(sorted(relative), transcript, mapping, boundaries, relative)


def _inventory_stamps(inventory: Inventory, cancel: Event):
    layout = inventory.layout
    # No recursive traversal and no following a replaced directory or page link.
    parts = Path(_relative(layout.text_dir, layout.root)).parts
    if ('..' in parts or any(part.lower() in {'summaries', 'artifacts', '.focus'} for part in parts)
            or (not parts and layout.root.name != 'text_record')):
        raise ValueError('Invalid text directory')
    if parts not in ((), ('text_pages',), ('text_record',)):
        # A custom text directory must itself be authorized, not the resolved
        # target of a manifest link (even if that target is inside the case).
        manifest = _json(_read_inside(layout.root, 'manifest.json', METADATA_LIMIT), 'manifest')
        dirs = manifest.get('dirs') if isinstance(manifest, dict) else None
        raw = dirs.get('text_pages') if isinstance(dirs, dict) else None
        if not isinstance(raw, str) or layout.root / raw.strip() != layout.text_dir:
            raise ValueError('Indirect text directory')
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(layout.root, flags)
    try:
        for part in parts:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        stamps = {}
        with os.scandir(fd) as entries:
            for entry in entries:
                if cancel.is_set():
                    raise InterruptedError
                if PAGE_RE.fullmatch(entry.name):
                    info = entry.stat(follow_symlinks=False)
                    stamps[entry.name] = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    finally:
        os.close(fd)
    return stamps


def _snapshot(inventory: Inventory, cancel: Event):
    stamps = _inventory_stamps(inventory, cancel)
    try:
        hashes, sources = _metadata(inventory)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        hashes, sources = None, {}
    return (stamps, hashes), sources


def _unchanged(inventory: Inventory, fingerprint: tuple, cancel: Event) -> bool:
    """Close the scan without decoding and classifying the whole map twice."""
    stamps, hashes = fingerprint
    for relative, original in hashes or ():
        if cancel.is_set():
            raise InterruptedError
        try:
            digest = hashlib.sha256(_read_inside(inventory.layout.root, relative, METADATA_LIMIT)).digest()
        except FileNotFoundError:
            digest = None
        if digest != original:
            return False
    return stamps == _inventory_stamps(inventory, cancel)


def _read_page(inventory: Inventory, page: int, path: Path) -> tuple[str, str]:
    layout = inventory.layout
    if path != layout.text_dir / f'{page:04d}.txt':
        raise ValueError('Invalid page')
    data = _read_inside(layout.root, _relative(path, layout.root), PAGE_LIMIT)
    text = data.decode('utf-8')
    if '\x00' in text:
        raise ValueError('Invalid text')
    return text, hashlib.sha256(data).hexdigest()


def _literal(text: str) -> str:
    return ' '.join(normalize_text_for_search(text).casefold().split())


def document_sources(inventory: Inventory) -> dict[int, Source]:
    """Missing or ambiguous metadata never authorizes joining adjacent pages."""
    try:
        return _metadata(inventory)[1]
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return {}


def same_document(left: Source, right: Source) -> bool:
    if left.category == Category.HEARING:
        if not left.hearing or not right.hearing or right.hearing.first or left.hearing.span != right.hearing.span:
            return False
    return bool(left.identity and left.identity == right.identity and left.category == right.category)


def passage_bounds(text: str, source: Source) -> tuple[int, int]:
    """Trim only whitespace and standalone page labels confirmed by metadata."""
    start, end = len(text) - len(text.lstrip()), len(text.rstrip())
    label = source.citation
    if start < end and re.fullmatch(r'(?:Page|(?:\d+\s*)?[RC]T(?:\s+p\.)?)\s+\d+', label, re.I):
        first = text.find('\n', start, end)
        if first >= 0 and _literal(text[start:first]) == _literal(label):
            start = end - len(text[first + 1:end].lstrip())
        last = text.rfind('\n', start, end)
        if last >= 0 and _literal(text[last + 1:end]) == _literal(label):
            end = start + len(text[start:last].rstrip())
    return start, max(start, end)


@dataclass(frozen=True)
class _Page:
    number: int
    source: Source
    raw: str
    digest: str
    projected: str
    key: str
    body: str

    @classmethod
    def prepare(cls, number, source, raw, digest):
        text = raw.replace('\r\n', '\n').replace('\r', '\n')
        projected = search_projection(text)[0] if source.category == Category.HEARING else text
        a, b = passage_bounds(projected, source)
        key = _literal(projected)
        body = key if (a, b) == (0, len(projected)) else _literal(projected[a:b])
        return cls(number, source, raw, digest, projected, key, body)

    def hit(self, span, continuation=None):
        return Hit(self.source, self.number, span, self.digest, continuation)


def _matches(page: _Page, phrases: dict[str, str], *, edge: str = ''):
    raw, projected = page.raw, page.projected
    candidates = [(phrase, key) for phrase, key in phrases.items() if key and key in page.key]
    if not candidates:
        return
    text = raw.replace('\r\n', '\n').replace('\r', '\n')
    projection = search_projection(text, mapped=True)[1] if projected != text else None
    start, end = passage_bounds(projected, page.source) if edge else (0, len(projected))
    normalized, offsets = normalize_text_for_search_with_map(projected[start:end])
    chars, positions = [], []
    for char, offset in zip(normalized, offsets):
        if char.isspace():
            if not chars or chars[-1] == ' ':
                continue
            char = ' '
        for folded in char.casefold():
            chars.append(folded)
            positions.append(start + offset)
    verified = ''.join(chars)
    newlines = normalize_source_display(raw)[1] if '\r' in raw else None
    for phrase, key in candidates:
        pattern = r'(?<!\w)' + re.escape(key) + r'(?!\w)'
        if edge == 'start':
            pattern = r'\A' + pattern
        elif edge == 'end':
            pattern += r' *\Z'
        match = re.search(pattern, verified)
        if not match:
            continue
        a, b = positions[match.start()], positions[match.start() + len(key) - 1] + 1
        if projection:
            a, b = projection.source_span(a, b)
        if newlines:
            a, b = bisect_right(newlines, a) - 1, bisect_left(newlines, b)
        yield phrase, (a, b)


def _across(left: _Page, right: _Page, phrases: dict[str, str]):
    if right.number != left.number + 1 or not same_document(left.source, right.source):
        return
    # Split only at the physical seam. Verify each edge independently so gutter
    # detection, newline conversion and raw offsets remain page-local.
    joined = left.body + ' ' + right.body
    seam = len(left.body)
    for phrase, key in phrases.items():
        if ' ' not in key:
            continue
        # At least one character must match on each side of the separator.
        start = joined.find(key, max(0, seam - len(key) + 2), seam + len(key) - 1)
        while start >= 0:
            cut = seam - start
            first = dict(_matches(left, {phrase: key[:cut]}, edge='end'))
            second = dict(_matches(right, {phrase: key[cut+1:]}, edge='start'))
            if phrase in first and phrase in second:
                yield phrase, left.hit(first[phrase], right.hit(second[phrase]))
                break
            start = joined.find(key, start + 1, seam + len(key) - 1)


def resolve(inventory: Inventory, phrases: Iterable[str], cancel: Event) -> Scan:
    keys = {phrase: _literal(phrase) for phrase in dict.fromkeys(phrases)}
    hits = defaultdict(lambda: defaultdict(_Group))
    unknown = set()
    fingerprint, sources = _snapshot(inventory, cancel)
    stamps, hashes = fingerprint
    partial = hashes is None or set(stamps) != {p.name for _, p in inventory.pages}
    previous = None
    for page, path in sorted(inventory.pages):
        if cancel.is_set():
            raise InterruptedError
        try:
            text, digest = _read_page(inventory, page, path)
        except (OSError, ValueError):
            partial = True
            continue
        source = sources.get(page, Source())
        current = _Page.prepare(page, source, text, digest)
        if previous:
            for phrase, hit in _across(previous, current, keys):
                hits[phrase][source.category].add(hit)
        previous = current
        for phrase, span in _matches(current, keys):
            if source.category == Category.UNKNOWN:
                unknown.add(phrase)
            else:
                hits[phrase][source.category].add(Hit(source, page, span, digest))
    if not _unchanged(inventory, fingerprint, cancel):
        raise ValueError('Record changed')
    results = {}
    for phrase in keys:
        badges = [group.badge(partial or phrase in unknown) for group in hits[phrase].values()]
        results[phrase] = Result(tuple(sorted(badges, key=lambda b: b.hit.order)), phrase in unknown, partial)
    return Scan(results, fingerprint)


def revalidate(inventory: Inventory, scan: Scan, phrase: str, hit: Hit,
               cancel: Event) -> dict[int, tuple[str, tuple[int, int]]]:
    fingerprint, sources = _snapshot(inventory, cancel)
    if fingerprint != scan.fingerprint or sources.get(hit.page) != hit.source:
        raise ValueError('Stale source')
    paths = dict(inventory.pages)
    pages = []
    display = {}
    for part in (hit, hit.continuation):
        if part is None:
            continue
        if sources.get(part.page) != part.source:
            raise ValueError('Stale source')
        raw, digest = _read_page(inventory, part.page, paths[part.page])
        if digest != part.digest:
            raise ValueError('Stale passage')
        pages.append(_Page.prepare(part.page, part.source, raw, digest))
        text, mapping = normalize_source_display(raw)
        display[part.page] = text, (mapping[part.span[0]], mapping[part.span[1]])
    keys = {phrase: _literal(phrase)}
    if hit.continuation:
        valid = dict(_across(*pages, keys)).get(phrase) == hit
    else:
        valid = dict(_matches(pages[0], keys)).get(phrase) == hit.span
    if not valid or not _unchanged(inventory, fingerprint, cancel):
        raise ValueError('Stale passage')
    return display
