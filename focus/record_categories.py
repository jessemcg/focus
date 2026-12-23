"""Read-only file-page classification and hearing metadata for phrase search."""
from __future__ import annotations

import bisect
import json
from collections import defaultdict
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Iterable

if TYPE_CHECKING:
    from .core import RecordLayout, TocCategory


class Category(StrEnum):
    HEARING = "hearing"
    REPORT = "report"
    MOTION = "motion"
    MINUTE_ORDER = "minute_order"
    FORM = "form"
    UNKNOWN = "unknown"


PALETTE = {
    Category.HEARING: ("#3F6696", "#8EB3D8"),
    Category.REPORT: ("#2C7A70", "#79B9AA"),
    Category.MOTION: ("#A04F5F", "#E39AA8"),
    Category.MINUTE_ORDER: ("#8A6944", "#C8AC84"),
    Category.FORM: ("#78618F", "#B6A1CD"),
}
LABELS = {Category.HEARING: "Hearing", Category.REPORT: "Report", Category.MOTION: "Motion",
          Category.MINUTE_ORDER: "Minute order", Category.FORM: "Procedural filing"}
PAGE_TYPES = {
    "rt_body": Category.HEARING, "rt_body_first_page": Category.HEARING,
    "ct_report": Category.REPORT, "ct_report_first_page": Category.REPORT,
    "ct_motion": Category.MOTION, "ct_motion_first_page": Category.MOTION,
    "ct_minute_order": Category.MINUTE_ORDER,
    "ct_minute_order_first_page": Category.MINUTE_ORDER,
    "ct_form": Category.FORM, "ct_form_first_page": Category.FORM,
}
HEADINGS = {"hearings": Category.HEARING, "reports": Category.REPORT, "motions": Category.MOTION,
            "minute orders": Category.MINUTE_ORDER, "forms": Category.FORM,
            "procedural filings": Category.FORM}

# Sidebar display order: Procedural filings stays on top, then the record categories in the
# same order as the Case Tools summary strip.
SIDEBAR_CATEGORY_ORDER = {
    Category.FORM: 0,
    Category.HEARING: 1,
    Category.REPORT: 2,
    Category.MOTION: 3,
    Category.MINUTE_ORDER: 4,
}


def sidebar_category_rank(title: object) -> int:
    return SIDEBAR_CATEGORY_ORDER.get(heading_category(title), len(SIDEBAR_CATEGORY_ORDER))


def normalize(value: object) -> str:
    return value.strip().lower() if isinstance(value, str) else ""


def positive_page(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isascii() and value.strip().isdigit():
        try:
            page = int(value.strip())
            return page if page > 0 else None
        except ValueError:
            pass
    return None


def heading_category(title: object) -> Category:
    return HEADINGS.get(normalize(title), Category.UNKNOWN)


def display_heading(title: str) -> str:
    """Translate only known headings; never rename source documents or stored keys."""
    return "PROC. FILINGS" if heading_category(title) == Category.FORM else title


@dataclass(frozen=True)
class Classification:
    category: Category = Category.UNKNOWN
    provenance: str = "none"
    status: str = "unknown"  # classified, unknown, or conflict
    record_type: str = ""

    @property
    def caption(self) -> str:
        label = LABELS.get(self.category, "Other" if self.record_type else "Unclassified")
        return f"{label} · {self.record_type}" if self.record_type else label


def _read_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None


def _page_rows(data: object, key: str) -> list[dict]:
    if not isinstance(data, dict) or not isinstance(data.get(key), list):
        return []
    return [row for row in data[key] if isinstance(row, dict)]


def parse_ranges(data: object) -> tuple[tuple[int, int], ...]:
    """Dates (including report_date) deliberately play no role here."""
    spans = []
    for row in data if isinstance(data, list) else []:
        if not isinstance(row, dict):
            continue
        start, end = positive_page(row.get("start_page")), positive_page(row.get("end_page"))
        if start is not None and end is not None:
            spans.append((min(start, end), max(start, end)))
    return tuple(spans)


def _resolve(categories: set[Category], provenance: str, identities: set[str]) -> Classification:
    category = next(iter(categories)) if len(categories) == 1 else Category.UNKNOWN
    expected = "RT" if category == Category.HEARING else "CT" if category in PALETTE else ""
    conflict = len(categories) > 1 or len(identities) > 1 or bool(
        expected and identities and expected not in identities
    )
    identity = next(iter(identities)) if len(identities) == 1 else ""
    if conflict:
        return Classification(Category.UNKNOWN, provenance, "conflict", identity)
    return Classification(category, provenance,
                          "classified" if category != Category.UNKNOWN else "unknown", identity)


def with_toc_fallback(index: dict[int, Classification], toc: Iterable[TocCategory]) -> dict[int, Classification]:
    """Apply only accepted TOC metadata to an index without previous TOC guesses."""
    candidates: dict[int, set[Category]] = {}
    for section in toc:
        category = heading_category(section.title)
        if category == Category.UNKNOWN:
            continue
        for bookmark in section.bookmarks:
            page = positive_page(bookmark.page)
            if page in index:
                candidates.setdefault(page, set()).add(category)
    result = dict(index)
    for page, categories in candidates.items():
        base = index[page]
        if base.provenance == "none" and base.status != "conflict":
            result[page] = _resolve(categories, "toc", {base.record_type} if base.record_type else set())
    return result


@dataclass(frozen=True)
class HearingPage:
    span: tuple[int, int]
    first: bool


def hearing_pages(reading_pages: Iterable[int], transcript: object, mapping: object,
                  boundaries: object) -> dict[int, HearingPage]:
    """Resolve strict RT pages to one physical hearing, even before map generation."""
    pages = sorted(reading_pages)
    if not pages:
        return {}
    ranges = defaultdict(list)
    for row in boundaries if isinstance(boundaries, list) else ():
        if not isinstance(row, dict):
            continue
        start, end = positive_page(row.get('start_page')), positive_page(row.get('end_page'))
        if start and end and start <= end:
            for page in pages[bisect.bisect_left(pages, start):bisect.bisect_right(pages, end)]:
                if len(ranges[page]) < 2:
                    ranges[page].append((start, end))
    docs = {}
    by_span = defaultdict(set)
    for doc in _page_rows(mapping, 'documents'):
        key = doc.get('id')
        if not isinstance(key, str) or not key.strip():
            continue
        span = positive_page(doc.get('start_page')), positive_page(doc.get('end_page'))
        if doc.get('type') == 'hearing' and all(span):
            by_span[span].add(key)
            docs[key] = span if key not in docs else None
        else:
            docs[key] = None
    mapped = {}
    bad = set()
    for row in _page_rows(mapping, 'pages'):
        page = positive_page(row.get('file_page'))
        if page in mapped:
            bad.add(page)
        mapped[page] = row
    starts = {positive_page(row.get('file_page'))
              for row in _page_rows(transcript, 'entries') + list(mapped.values())
              if normalize(row.get('page_type')) == 'rt_body_first_page'}
    result = {}
    for page in pages:
        if page in bad or len(ranges[page]) > 1:
            continue
        span = ranges[page][0] if ranges[page] else None
        ids = mapped.get(page, {}).get('document_ids')
        if ids is not None and ids != []:
            if not isinstance(ids, list) or len(ids) != 1 or not isinstance(ids[0], str):
                continue
            doc = docs.get(ids[0])
            if not doc or not doc[0] <= page <= doc[1] or (span and span != doc):
                continue
            span = doc
        if not span or len(by_span[span]) > 1:
            continue
        result[page] = HearingPage(span, page in starts)
    return result


def load_category_inputs(layout: RecordLayout) -> tuple[object, object, dict[Category, object]]:
    boundaries = {Category.HEARING: _read_json(layout.hearing_boundaries_path),
                  Category.REPORT: _read_json(layout.report_boundaries_path),
                  Category.MOTION: _read_json(layout.motion_boundaries_path),
                  Category.MINUTE_ORDER: _read_json(layout.minutes_boundaries_path)}
    return _read_json(layout.transcript_page_numbers_path), _read_json(layout.source_map_path), boundaries


def load_category_index(layout: RecordLayout, file_pages: Iterable[int],
                        toc: Iterable[TocCategory] = (), *,
                        require_nonconflicting_body: bool = False,
                        generic_identity_only: bool = False) -> dict[int, Classification]:
    return classify_pages(file_pages, *load_category_inputs(layout), toc,
                          require_nonconflicting_body=require_nonconflicting_body,
                          generic_identity_only=generic_identity_only)


def classify_pages(file_pages: Iterable[int], transcript: object, source_map: object,
                   boundaries: dict[Category, object], toc: Iterable[TocCategory] = (), *,
                   require_nonconflicting_body: bool = True,
                   generic_identity_only: bool = False) -> dict[int, Classification]:
    pages = sorted({page for value in file_pages if (page := positive_page(value)) is not None})
    known = set(pages)
    types: list[dict[int, set[Category]]] = [{}, {}]
    identities: dict[int, set[str]] = {}
    for tier, (data, key) in enumerate(((transcript, "entries"), (source_map, "pages"))):
        # Never associate an unkeyed page (including synthetic document evidence)
        # with the last series. Keep conflicting declarations visible.
        series: dict[tuple[str, str], set[str]] = {}
        for row in _page_rows(data, "citation_series") + _page_rows(data, "sequences"):
            key_id = str(row.get("citation_series_id") or row.get("series_id") or "").strip()
            sequence = str(row.get("sequence_id") or "").strip()
            identity = normalize(row.get("record_type")).upper()
            for namespace, identifier in (("series", key_id), ("sequence", sequence)):
                if identifier and identity in ("RT", "CT"):
                    series.setdefault((namespace, identifier), set()).add(identity)
        for row in _page_rows(data, key):
            page = positive_page(row.get("file_page"))
            if page not in known:
                continue
            values = identities.setdefault(page, set())
            identity = normalize(row.get("record_type")).upper()
            if identity in ("RT", "CT"):
                values.add(identity)
            for field in ("citation_series_id", "series_id", "sequence_id"):
                namespace = "sequence" if field == "sequence_id" else "series"
                values.update(series.get((namespace, str(row.get(field) or "").strip()), ()))
            raw_type = row.get("page_type")
            if raw_type is None or (isinstance(raw_type, str) and not raw_type.strip()):
                continue
            token = normalize(raw_type)
            # Type prefixes themselves are metadata evidence, even on index/other pages.
            prefix = token.split("_", 1)[0].upper()
            if prefix in ("RT", "CT"):
                values.add(prefix)
            # Legacy generic labels give record identity, not a display category.
            # Badge and reader fallback keep the identity and all other strict checks.
            if (generic_identity_only or not require_nonconflicting_body) and token in ("ct_page", "rt_page"):
                continue
            types[tier].setdefault(page, set()).add(PAGE_TYPES.get(token, Category.UNKNOWN))
    ranges: dict[int, set[Category]] = {}
    for category, rows in boundaries.items():
        for start, end in parse_ranges(rows):
            for page in pages[bisect.bisect_left(pages, start):bisect.bisect_right(pages, end)]:
                ranges.setdefault(page, set()).add(category)
    index = {}
    for page in pages:
        category_set, provenance = set(), "none"
        for source, name in ((types[0], "transcript"), (types[1], "source_map"), (ranges, "boundary")):
            if page in source:
                category_set, provenance = source[page], name
                break
        if require_nonconflicting_body:
            # Reading requires agreement, unlike the historical sidebar's tier
            # precedence. Explicit cover/index/unknown types veto boundary guesses.
            evidence = [source[page] for source in (*types, ranges) if page in source]
            category_set = set().union(*evidence) if evidence else set()
        index[page] = _resolve(category_set, provenance, identities.get(page, set()))
    return with_toc_fallback(index, toc)
