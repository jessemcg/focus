"""Bounded presentation and lifetime of one displayed answer's source links."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from concurrent.futures import ThreadPoolExecutor
from threading import Event

from gi.repository import GLib, Gtk

from .answer_sources import Hit, Inventory, Result, Scan, resolve, revalidate
from .core import AI_VIEW_AGENT_QA, LINK_TRAILING_PUNCTUATION
from .record_categories import Category, LABELS

LIMIT = 512
SHORT = LABELS | {Category.MINUTE_ORDER: 'Minutes', Category.FORM: 'Filing'}


def logical_offset(buffer: Gtk.TextBuffer, offset: int) -> int:
    """Exclude badge anchors only; a table anchor replaces an existing character."""
    return offset - bisect_left(getattr(buffer, '_source_offsets', ()), offset)


def display_offset(buffer: Gtk.TextBuffer, offset: int) -> int:
    for anchor in getattr(buffer, '_source_offsets', ()):
        if anchor > offset:
            break
        offset += 1
    return offset


def _describe(widget: Gtk.Widget, text: str) -> None:
    widget.update_property([Gtk.AccessibleProperty.DESCRIPTION], [text])


def _placements(view, quotes, fragments):
    fragments.sort(key=lambda f: f[0])
    starts = [f[0] for f in fragments]
    parent = view.get_buffer()
    hidden = parent.get_tag_table().lookup('answer-table-source')
    for end, phrase in quotes:
        target = view
        index = bisect_right(starts, end - 1) - 1
        if index >= 0 and end <= fragments[index][1]:
            a, _, target, local = fragments[index]
            end = local + end - a
        elif hidden and parent.get_iter_at_offset(end - 1).has_tag(hidden):
            continue
        it = target.get_buffer().get_iter_at_offset(end)
        while not it.is_end() and it.get_char() in LINK_TRAILING_PUNCTUATION + '…':
            it.forward_char()
        yield target, it.get_offset(), phrase


def _widgets(result, activate):
    partial = ' Coverage incomplete; earliest among checked matches only.' if result.partial else ''
    for badge in result.badges:
        hit = badge.hit
        source = hit.source
        label = SHORT[source.category]
        if badge.count and badge.count > 1:
            label += f' ×{badge.count}'
        when = source.when.isoformat() if source.when else 'Date unavailable · first in file order'
        if source.when and badge.undated:
            when += ' · other matches undated'
        pages = (f'File pages {hit.page}–{hit.continuation.page}' if hit.continuation
                 else f'File page {hit.page}')
        description = ' · '.join(filter(None, (LABELS[source.category], source.title, when,
                                               source.citation, pages)))
        button = Gtk.Button(label=label, focusable=True)
        button.add_css_class('flat')
        button.add_css_class('focus-doc-' + source.category.value)
        button.connect('clicked', activate, hit)
        yield button, 'Find match · ' + description + '. Formatting, numbers and partial words may differ.' + partial
    if result.unclassified or not result.badges:
        marker = Gtk.Label(label='Unclassified' if result.unclassified else 'Unverified')
        marker.add_css_class('dim-label')
        reason = ('Wording matched, but the source type is missing or conflicting.' if result.unclassified
                  else 'No Find match on the pages checked. Click the words to search again.')
        yield marker, reason + partial


class AnswerBadges:
    def __init__(self, app):
        self.app = app
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='answer-sources')
        self.pending = None
        self.cancel = Event()
        self.navigation = 0
        self.anchors = []
        self.places = []
        self.identity = None

    def reset(self) -> None:
        self.cancel.set()
        if self.pending:
            self.pending.cancel()
            self.pending = None
        self.identity = None
        self.inventory = None
        self.scan = None
        self.navigation += 1
        self.places.clear()
        for buffer, anchor in self.anchors:
            buffer._source_offsets = ()
            if not anchor.get_deleted():
                it = buffer.get_iter_at_child_anchor(anchor)
                buffer.delete(it, buffer.get_iter_at_offset(it.get_offset() + 1))
        self.anchors.clear()

    def close(self) -> None:
        self.reset()
        self.pool.shutdown(wait=False, cancel_futures=True)

    def current(self) -> bool:
        return self.identity is not None and self.identity == self._identity()

    def _identity(self):
        app = self.app
        snapshot = app._agent_displayed_snapshot
        state = app._ai_outputs.get(AI_VIEW_AGENT_QA)
        if snapshot and state and state.view:
            return (app._case_generation, snapshot.answer_id, app._agent_displayed_is_saved,
                    state.buffer, state.view.get_buffer())
        return None

    def _run(self, task, publish):
        self.cancel.set()
        if self.pending:
            self.pending.cancel()
        event = self.cancel = Event()

        # Each submission owns a fresh event, including same-text answer switches.
        def deliver(value) -> bool:
            if not event.is_set() and self.current():
                publish(value)
            return False

        def worker() -> None:
            try:
                value = task(event)
            except (OSError, ValueError, KeyError, RecursionError):
                value = None
            if not event.is_set():
                GLib.idle_add(deliver, value)

        self.pending = self.pool.submit(worker)

    def render(self, view: Gtk.TextView, quotes: list[tuple[int, str]], fragments, text: str) -> None:
        self.reset()
        self.identity = self._identity()
        _describe(view, text)
        if not self.identity or not quotes:
            return
        self.places = list(_placements(view, quotes[:LIMIT], fragments))
        self.overflow = len(quotes) > LIMIT
        self.notified = False
        self._scan()

    def _scan(self) -> None:
        inventory = self.inventory = Inventory(self.app._record_layout, tuple(self.app.page_to_path.items()),
                                                self.app._reading_pages)
        phrases = tuple(dict.fromkeys(p for _, _, p in self.places))
        self._run(lambda event: resolve(inventory, phrases, event), self._publish)

    def _publish(self, scan: Scan | None) -> None:
        self.scan = scan
        app = self.app
        view = app._ai_outputs[AI_VIEW_AGENT_QA].view
        buffer = view.get_buffer()
        mark = None
        if view.get_mapped() and not app._answer_position_pending and view.get_visible_rect().y > 0:
            rect = view.get_visible_rect()
            _, it = view.get_iter_at_location(max(rect.x, view.get_left_margin()), rect.y)
            mark = buffer.create_mark(None, it, True)
        grouped = {}
        remaining = LIMIT
        for target, offset, phrase in self.places:
            if not remaining:
                self.overflow = True
                break
            result = scan.results[phrase] if scan else Result(partial=True)
            for widget, tooltip in _widgets(result, lambda _, hit, p=phrase: self._click(scan, p, hit)):
                if not remaining:
                    self.overflow = True
                    break
                remaining -= 1
                widget.add_css_class('answer-source')
                widget.set_tooltip_text(tooltip)
                _describe(widget, tooltip)
                grouped.setdefault(target, []).append((offset, widget))
        for target, entries in grouped.items():
            buf = target.get_buffer()
            if target != view:
                _describe(target, buf.get_text(*buf.get_bounds(), True))
            self._attach(target, entries)
        if mark:
            view.scroll_to_mark(mark, 0.0, True, 0.0, 0.0)
            buffer.delete_mark(mark)
        if self.overflow and not self.notified:
            self.notified = True
            app._ai_transient_toast('Some source badges omitted. Quoted words still open Find.')

    def _attach(self, target: Gtk.TextView, entries: list[tuple[int, Gtk.Widget]]) -> None:
        buf = target.get_buffer()
        selection = []
        if buf.get_has_selection():
            selection = [buf.create_mark(None, buf.get_iter_at_mark(m), True)
                         for m in (buf.get_insert(), buf.get_selection_bound())]
        entries.sort(key=lambda item: item[0])
        buf._source_offsets = tuple(pos + n for n, (pos, _) in enumerate(entries))
        # Insert backwards, but parent buttons in reading order for accessibility.
        anchors = [buf.create_child_anchor(buf.get_iter_at_offset(pos)) for pos, _ in reversed(entries)]
        for (_, widget), anchor in zip(entries, reversed(anchors)):
            target.add_child_at_anchor(widget, anchor)
        self.anchors.extend((buf, anchor) for anchor in anchors)
        if selection:
            buf.select_range(*(buf.get_iter_at_mark(m) for m in selection))
            for m in selection:
                buf.delete_mark(m)

    def _click(self, scan: Scan, phrase: str, hit: Hit) -> None:
        if not self.current() or self.scan is not scan:
            return
        app = self.app
        inventory = self.inventory

        def navigation():
            return (self.navigation, app._grep_search_generation, app._answer_navigation_generation,
                    app._ai_active_view, app._agent_subview_name, app._show_image)

        before = navigation()

        def finish(verified: dict[int, tuple[str, tuple[int, int]]] | None) -> None:
            if before != navigation():
                return
            if not verified or inventory != Inventory(app._record_layout, tuple(app.page_to_path.items()), app._reading_pages):
                app._ai_transient_toast('Record changed. Refreshing source badges.')
                places, identity = self.places.copy(), self.identity
                self.reset()
                self.places, self.identity = places, identity
                self._scan()
                return
            app._open_answer_passage(hit.page, verified)

        self._run(lambda event: revalidate(inventory, scan, phrase, hit, event), finish)
