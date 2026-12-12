"""Answer-only formatting, with the same buffer/link identities after reflow."""
from types import SimpleNamespace

import pytest

from focus import core
from focus.answer_tables import table_layouts
from focus.answer_table_view import install_tables
from focus.app import Focus


@pytest.mark.parametrize('raw', [
    'Item | Result\n--- | ---\n**Test** | notice given\n\nAfter.',
    '┌───────────┬────────┐\n│ Item      │ Result │\n├───────────┼────────┤\n'
    '│ Test      │ notice │\n│           │ given  │\n└───────────┴────────┘\n\nAfter.',
])
def test_answer_layout_and_offsets(raw):
    text, spans, offsets = core._render_markdown_text(raw, answer_tables=True)
    assert len(offsets) == len(raw) + 1 and offsets == sorted(offsets)
    for word in ('Item', 'Result', 'Test', 'notice', 'given', 'After.'):
        a = raw.index(word)
        assert text[offsets[a]:offsets[a + len(word)]] == word
    layout, = table_layouts(spans)
    assert [[(' '.join(text[a:b] for a, b in cell if a != b)) for cell in row]
            for row in layout.rows] == [['Item', 'Result'], ['Test', 'notice given']]
    # The normal transcript and summary formatter must not acquire answer widgets.
    assert not list(table_layouts(core._render_markdown_text(raw)[1]))


def test_cell_selection_and_link_hit_testing():
    if core.Gdk.Display.get_default() is None:
        pytest.skip('requires a graphical display')
    raw = '| Reference | Finding |\n| --- | --- |\n| Page one | Verified text |'
    text, spans, _ = core._render_markdown_text(raw, answer_tables=True)
    view = core.Gtk.TextView(wrap_mode=core.Gtk.WrapMode.WORD_CHAR)
    view.add_css_class('ai-output-view')
    source = view.get_buffer()
    source.set_text(text)
    a = text.index('Page one')
    tag = source.create_tag(None, weight=700)
    source.apply_tag(tag, source.get_iter_at_offset(a), source.get_iter_at_offset(a + 8))
    scroll = core.Gtk.ScrolledWindow()
    scroll.set_child(view)
    window = core.Gtk.Window(title='Focus synthetic table link check')
    window.set_child(scroll)
    window.set_default_size(420, 250)
    try:
        install_tables(view, spans, lambda: None)
        window.present()
        grid = view.get_first_child()
        cell = grid.get_child_at(0, 1).get_child()
        import time
        until = time.monotonic() + 3
        while cell.get_width() < 2 and time.monotonic() < until:
            core.GLib.MainContext.default().iteration(False)
            time.sleep(.005)
        assert cell.get_width() > 1 and cell.has_css_class('ai-output-view')
        buf = cell.get_buffer()
        rect = cell.get_iter_location(buf.get_iter_at_offset(1))
        xy = cell.buffer_to_window_coords(core.Gtk.TextWindowType.WIDGET, rect.x + 1, rect.y + rect.height // 2)
        x, y = cell.translate_coordinates(view, *xy)
        assert Focus._ai_link_at_coords(None, view, x, y, {tag: ('page', '1')}) == ('page', '1')
        buf.select_range(*buf.get_bounds())
        panel = SimpleNamespace(_agent_subview_name=core.AGENT_SUBVIEW_ANSWER,
                                _ai_outputs={core.AI_VIEW_AGENT_QA: SimpleNamespace(view=view, buffer=source)},
                                _get_buffer_selection=lambda b: Focus._get_buffer_selection(None, b))
        assert Focus._get_agent_panel_selection(panel) == 'Page one'
        source.set_text('Another answer')
        assert grid.get_parent() is None and Focus._get_agent_panel_selection(panel) == ''
    finally:
        window.destroy()
