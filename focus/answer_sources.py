"""Read-only Find occurrence evidence for Agent answers, independent of retrieval."""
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

from .core import PAGE_RE, RecordLayout, normalize_text_for_search, split_link_phrase
from .phrase_search import Page, View, link_queries
from . import page_furniture_contract as furniture
from .profile_artifacts import source_map_profile_metadata
from .profile_contract import _json
from .quote_navigation import _read_inside, _relative, normalize_source_display
from .record_categories import Category, HearingPage, classify_pages, hearing_pages, normalize, positive_page


PAGE_LIMIT = 16 * 1024 * 1024
METADATA_LIMIT = 64 * 1024 * 1024
MONTHS = 'january february march april may june july august september october november december'.split()
TYPES = {c.value: c for c in Category} | {'minutes': Category.MINUTE_ORDER}


@dataclass(frozen=True)
class Inventory:
    layout: RecordLayout
    pages: tuple[tuple[int, Path], ...]
    reading_pages: frozenset[int] | None = None

    def hearing(self, page, source):
        if self.reading_pages is not None:
            return page in self.reading_pages
        return source.category == Category.HEARING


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


def _sources(pages, transcript, mapping, boundaries, paths, *, badge_fallback=False):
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
    strict = classify_pages(pages, transcript, mapping | {'pages': mapping['pages'] + evidence}, boundaries,
                            generic_identity_only=badge_fallback)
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
        if ((badge_fallback and (len(candidates) > 1 or not (doc or boundary)))
                or (doc and boundary and _range(doc) != _range(boundary))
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


class Sources(dict):
    decisions = None
    badge_overrides = None


def _badge_source(sources, page):
    overrides = getattr(sources, 'badge_overrides', None)
    if overrides and page in overrides:
        return overrides[page]
    return sources.get(page, Source())


class Guarded(dict):
    guards = None


def _stamp(path):
    try:
        s = path.lstat()
        return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns
    except FileNotFoundError:
        return None


def split_guards(inventory, fingerprint, sources, tails):
    stamps, hashes = fingerprint
    metadata = [(inventory.layout.root / path, _stamp(inventory.layout.root / path))
                for path, _ in hashes or ()]
    guards = defaultdict(list)
    for n in tails:
        doc = sources.decisions.documents.get(n-1) if sources.decisions else None
        pages = range(doc['first'], doc['last'] + 1) if doc else (n-1, n)
        inputs = metadata + [(inventory.layout.text_dir / f'{p:04}.txt', stamps[f'{p:04}.txt'])
                             for p in pages]
        for page in (n-1, n):
            guards[page].extend(inputs)
    return guards


def stale_split(guards, page):
    try:
        return guards and any(_stamp(path) != expected for path, expected in guards.get(page, ()))
    except OSError:
        return True


def _metadata(inventory: Inventory, cancel=None, *, badges=False):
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
    sources = Sources(_sources(sorted(relative), transcript, mapping, boundaries, relative))
    watched = {}

    def read_evidence(path):
        if path.startswith('text_pages/'):
            return _read_inside(root, path, PAGE_LIMIT)
        try:
            raw = _read_inside(root, path, METADATA_LIMIT)
        except FileNotFoundError:
            watched[path] = None
            raise
        watched[path] = hashlib.sha256(raw).digest()
        return raw

    def stop():
        if cancel and cancel.is_set():
            raise InterruptedError

    if layout.text_dir == root / 'text_pages':
        sources.decisions = furniture.load(read_evidence, relative, stop)
        assisted = {doc['identity']: doc for doc in sources.decisions.documents.values()}
        generic = {n: doc for doc in assisted.values() for n in range(doc['first'], doc['last'] + 1)
                   if sources[n].category == Category.UNKNOWN}
        if generic:
            # Only for contract-confirmed ownership. Do not change sidebar/gutter eligibility.
            def typed(row):
                doc = generic.get(positive_page(row.get('file_page')))
                if doc and str(row.get('page_type')).lower() in ('ct_page', 'rt_page'):
                    return row | {'page_type': furniture.KINDS[doc['kind']]}
                return row
            resolved = _sources(sorted(relative), transcript | {'entries': [typed(r) for r in transcript['entries']]},
                                mapping | {'pages': [typed(r) for r in mapping['pages']]}, boundaries, relative)
            for n, doc in generic.items():
                sources[n] = (resolved[n] if resolved[n].category.value == doc['kind'] else
                              Source(Category(doc['kind']), doc['identity']))
    # Recover ownership only for badges. Find, gutter handling and page joins
    # must continue to use the original strict sources and furniture decisions.
    if badges:
        legacy = {page for table in (mapping['pages'], transcript.get('entries', [])) for row in table
                  if normalize(row.get('page_type')) in ('ct_page', 'rt_page')
                  and (page := positive_page(row.get('file_page'))) in sources
                  and sources[page].category == Category.UNKNOWN}
        if legacy:
            recovered = _sources(sorted(relative), transcript, mapping, boundaries, relative, badge_fallback=True)
            sources.badge_overrides = {n: recovered[n] for n in legacy if recovered[n].category != Category.UNKNOWN}
    return tuple(hashes + list(watched.items())), sources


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


def _snapshot(inventory: Inventory, cancel: Event, *, badges=False):
    stamps = _inventory_stamps(inventory, cancel)
    try:
        hashes, sources = _metadata(inventory, cancel, badges=badges)
    except InterruptedError:
        raise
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


def pair_view(left, right, sources):
    if left is None or right.number != left.number + 1:
        return None
    first = sources.get(left.number, Source())
    last = sources.get(right.number, Source())
    decisions = getattr(sources, 'decisions', None)
    decision = (decisions.decision(left.number) if decisions and
                first.category not in (Category.MINUTE_ORDER, Category.FORM) else 'legacy')
    if decision is None:
        return None
    if decision != 'legacy':
        end, start, _ = decision
        a = (furniture.projected_boundary(left.raw, end, left.layout, normalize_text_for_search)
             if end is not None else len(left.normalized))
        b = furniture.projected_boundary(right.raw, start, right.layout, normalize_text_for_search)
        ltext, rtext = left.normalized[:a], right.normalized[b:]
        return View(left, right, ((len(ltext) - len(ltext.lstrip()), len(ltext.rstrip())),
                                  (len(right.normalized) - len(rtext.lstrip()), b + len(rtext.rstrip()))))
    if same_document(first, last):
        return View(left, right, (passage_bounds(left.normalized, first),
                                  passage_bounds(right.normalized, last)))
    return None


def _hits(view, query, sources):
    left, right = view.left, view.right
    for span, tail in view.occurrences(query):
        continuation = (Hit(sources[right.number], right.number, tail, right.digest)
                        if tail else None)
        yield Hit(_badge_source(sources, left.number), left.number, span, left.digest, continuation)


def resolve(inventory: Inventory, phrases: Iterable[str], cancel: Event) -> Scan:
    keys = link_queries(phrases, split_link_phrase)
    hits = defaultdict(lambda: defaultdict(_Group))
    unknown = set()
    fingerprint, sources = _snapshot(inventory, cancel, badges=True)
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
        current = Page(page, text, inventory.hearing(page, source), digest)
        for view in (pair_view(previous, current, sources), View(current)):
            if view is None:
                continue
            for phrase, query in keys.items():
                if cancel.is_set():
                    raise InterruptedError
                # Later occurrences on this page cannot improve this group's order.
                hit = next(_hits(view, query, sources), None)
                if hit is not None:
                    if hit.source.category == Category.UNKNOWN:
                        unknown.add(phrase)
                    else:
                        hits[phrase][hit.source.category].add(hit)
        previous = current
    if not _unchanged(inventory, fingerprint, cancel):
        raise ValueError('Record changed')
    results = {}
    for phrase in keys:
        badges = [group.badge(partial or phrase in unknown) for group in hits[phrase].values()]
        results[phrase] = Result(tuple(sorted(badges, key=lambda b: b.hit.order)), phrase in unknown, partial)
    return Scan(results, fingerprint)


def revalidate(inventory: Inventory, scan: Scan, phrase: str, hit: Hit,
               cancel: Event) -> dict[int, tuple[str, tuple[int, int]]]:
    fingerprint, sources = _snapshot(inventory, cancel, badges=True)
    if fingerprint != scan.fingerprint:
        raise ValueError('Stale source')
    paths = dict(inventory.pages)
    pages = []
    display = Guarded()
    if hit.continuation:
        display.guards = split_guards(inventory, fingerprint, sources, [hit.continuation.page])
    for part in (hit, hit.continuation):
        if part is None:
            continue
        if _badge_source(sources, part.page) != part.source:
            raise ValueError('Stale source')
        raw, digest = _read_page(inventory, part.page, paths[part.page])
        if digest != part.digest:
            raise ValueError('Stale passage')
        pages.append(Page(part.page, raw, inventory.hearing(part.page, sources[part.page]), digest))
        text, mapping = normalize_source_display(raw)
        display[part.page] = text, (mapping[part.span[0]], mapping[part.span[1]])
    query = link_queries([phrase], split_link_phrase)[phrase]
    view = pair_view(*pages, sources) if hit.continuation else View(pages[0])
    valid = view is not None and hit in _hits(view, query, sources)
    if not valid or not _unchanged(inventory, fingerprint, cancel):
        raise ValueError('Stale passage')
    return display
