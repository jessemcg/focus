"""Native, wrapping answer tables attached to the existing linked text buffer."""
from collections.abc import Callable, Iterable
from math import sqrt

from gi.repository import Gtk, Pango

from .answer_tables import TableLayout, table_layouts


def text_iter_at_point(view: Gtk.TextView, x: float, y: float) -> Gtk.TextIter | None:
    """Hit-test selectable child cells before the underlying paragraph anchor."""
    picked = view.pick(x, y, Gtk.PickFlags.DEFAULT)
    while picked is not None and picked != view:
        if picked.has_css_class('answer-source'):
            return None
        if isinstance(picked, Gtk.TextView) and picked.has_css_class('answer-table-cell'):
            point = view.translate_coordinates(picked, x, y)
            if point is None:
                return None
            view, (x, y) = picked, point
            break
        picked = picked.get_parent()
    bx, by = view.window_to_buffer_coords(Gtk.TextWindowType.WIDGET, int(x), int(y))
    success, it = view.get_iter_at_location(bx, by)
    return it if success else None


def install_tables(view: Gtk.TextView, spans: Iterable[tuple[int, int, str]],
                   selection_changed: Callable[[], None]) -> list[tuple[int, int, Gtk.TextView, int]]:
    """Return source ranges and their visible cell and local start offset."""
    fragments = []
    if view is None:
        return fragments
    # Leave oversized tables as ordinary linked answer text rather than creating
    # unbounded GTK widgets on the main loop from model-supplied Markdown.
    remaining_cells = 512
    for layout in table_layouts(spans):
        count = sum(map(len, layout.rows))
        if count <= remaining_cells:
            _attach(view, layout, selection_changed, fragments)
            remaining_cells -= count
    return fragments


def _attach(view: Gtk.TextView, layout: TableLayout, selection_changed: Callable[[], None],
            fragments: list[tuple[int, int, Gtk.TextView, int]]) -> None:
    source = view.get_buffer()
    at = source.get_iter_at_offset
    tags = source.get_tag_table()
    hidden = tags.lookup('answer-table-source') or source.create_tag('answer-table-source', invisible=True)
    header = tags.lookup('answer-table-heading') or source.create_tag('answer-table-heading', weight=Pango.Weight.BOLD)
    grid = Gtk.Grid(column_homogeneous=True, valign=Gtk.Align.START)
    grid.add_css_class('answer-table')
    signals = []
    cell_buffers = set()

    def selected(buf: Gtk.TextBuffer, _pspec: object) -> None:
        if buf.get_has_selection():
            view._selected_table_cell = buf
        elif getattr(view, '_selected_table_cell', None) is buf:
            view._selected_table_cell = None
        selection_changed()

    # Assign more room to long explanations, without squeezing short headings
    # to a sliver. Homogeneous grid tracks share the actual viewport width.
    weights = [max(1, min(8, round(sqrt(max(sum(b-a for a, b in cell) for cell in column)))))
               for column in zip(*layout.rows)]
    for r, row in enumerate(layout.rows):
        col = 0
        for weight, ranges in zip(weights, row):
            buf = Gtk.TextBuffer(tag_table=tags)
            local = []
            for a, b in ranges:
                if a == b:
                    continue
                if buf.get_char_count():
                    buf.insert(buf.get_end_iter(), ' ')
                # Copy existing emphasis and the original phrase/page tag identities.
                local.append((a, b, buf.get_char_count()))
                buf.insert_range(buf.get_end_iter(), at(a), at(b))
            if r == 0:
                buf.apply_tag(header, *buf.get_bounds())
            cell = Gtk.TextView(buffer=buf, editable=False, cursor_visible=False,
                                wrap_mode=Gtk.WrapMode.WORD_CHAR, left_margin=7,
                                right_margin=7, top_margin=4, bottom_margin=4)
            for name in view.get_css_classes():
                cell.add_css_class(name)
            cell.add_css_class('answer-table-cell')
            fragments.extend((a, b, cell, start) for a, b, start in local)
            signals.append((buf, buf.connect('notify::has-selection', selected)))
            cell_buffers.add(buf)
            frame = Gtk.Frame()
            frame.set_child(cell)
            grid.attach(frame, col, r, weight, 1)
            col += weight

    # Replace only a synthetic delimiter, so all source/tag offsets remain valid.
    source.delete(at(layout.start), at(layout.start + 1))
    anchor = source.create_child_anchor(at(layout.start))
    source.apply_tag(hidden, at(layout.start + 1), at(layout.end))
    view.add_child_at_anchor(grid, anchor)

    adjust = view.get_hadjustment()

    def fit(*_: object) -> None:
        width = int(adjust.get_page_size()) or view.get_width()
        grid.set_size_request(max(1, width - view.get_left_margin() - view.get_right_margin() - 4), -1)

    signals.append((adjust, adjust.connect('notify::page-size', fit)))

    def detach(widget: Gtk.Grid, _pspec: object) -> None:
        if widget.get_parent() is None:
            for obj, ident in signals:
                obj.disconnect(ident)
            signals.clear()
            if getattr(view, '_selected_table_cell', None) in cell_buffers:
                view._selected_table_cell = None
                selection_changed()

    grid.connect('notify::parent', detach)
    fit()
