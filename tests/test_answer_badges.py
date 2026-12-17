"""In-process synthetic GTK exercise; no model or installed app state."""
import os
import time
from dataclasses import replace

import pytest

from focus import core, answer_badges, app as module
from focus.answer_badges import display_offset, logical_offset
from focus.saved_answers import AgentAnswerSnapshot, new_answer_id, save_saved_answer
from test_answer_sources import PHRASE, record


def wait(until, seconds=6):
    deadline = time.monotonic() + seconds
    while not until():
        assert time.monotonic() < deadline, 'timed out waiting for GTK'
        core.GLib.MainContext.default().iteration(False)
        time.sleep(.003)


def plain_copy(buffer):
    """Exercise GTK's clipboard writer without modifying the desktop clipboard."""
    stream = core.Gio.MemoryOutputStream.new_resizable()
    value = core.GObject.Value(core.Gtk.TextBuffer, buffer)
    done = []
    core.Gdk.content_serialize_async(stream, 'text/plain;charset=utf-8', value, 0, None,
                                     lambda _, result: done.append(result))
    wait(lambda: done)
    assert core.Gdk.content_serialize_finish(done[0])
    stream.close(None)
    return stream.steal_as_bytes().get_data().decode()


def test_agent_badges(tmp_path, monkeypatch):
    if not core.Gdk.Display.get_default():
        pytest.skip('needs display')
    monkeypatch.setattr(core, 'CONFIG_FILE', tmp_path / 'config.json')
    monkeypatch.setattr(module, 'APPLICATION_ID', f'com.mcglaw.Focus.Badges.p{os.getpid()}')
    inv = record(tmp_path)
    left, right = (path for _, path in inv.pages[:2])
    left.write_text(left.read_text() + '\nA continuous passage\nPage 1\n')
    right.write_text('\nPage 2\nacross 2 pages. ' + right.read_text() + '\nDifferent physical')
    third = inv.pages[2][1]
    third.write_text('documents. ' + third.read_text() + '\nDifferent physical documents.')
    markdown = ('# Test “protected”\n*Subtitle "protected too"*\n\n'
                'The report says “return for a review”. **Bold only** [See](page: 1)\n\n'
                '| Event | Instructions |\n| --- | --- |\n'
                '| Review | "return for a review", cell ending |\n\n'
                '“missing words”“traffic rules”. Answer ending.')
    live = AgentAnswerSnapshot(new_answer_id(), markdown, 'Test', 'Subtitle', 'complete',
                               'submit_tool', 'answered', 'toolUse', 'What happened?')
    saved = replace(live, answer_id=new_answer_id(), status='partial', capture='assistant_fallback',
                    stop_reason='length').to_saved()
    save_saved_answer(tmp_path, saved)
    def contents():
        return {p: p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    original = contents()
    app = module.Focus(input_override=tmp_path)
    assert app.register(None)
    app.activate()
    badges = app._answer_badges
    try:
        app._set_ai_view(core.AI_VIEW_AGENT_QA)
        app._ai_panel_revealer.set_reveal_child(True)
        app._agent_live_snapshot = live
        app._display_agent_snapshot(live, is_saved=False)
        cancelled = badges.cancel
        publish = badges._publish
        selected = []

        def with_selection(scan):
            buf.select_range(*buf.get_bounds())
            publish(scan)
            selected.append(buf.get_text(*buf.get_selection_bounds(), True))

        monkeypatch.setattr(badges, '_publish', with_selection)
        app._display_agent_snapshot(AgentAnswerSnapshot.from_saved(saved), is_saved=True)
        assert cancelled.is_set()
        state = app._ai_outputs[core.AI_VIEW_AGENT_QA]
        buf = state.buffer
        before = buf.get_text(*buf.get_bounds(), True)
        wait(lambda: badges.anchors and state.view.get_mapped())
        monkeypatch.setattr(badges, '_publish', publish)
        assert set(badges.scan.results) == {PHRASE, 'missing words', 'traffic rules'}
        assert selected == [before] and buf.get_text(*buf.get_bounds(), True) == before
        assert before.endswith('Answer ending.')
        assert display_offset(buf, len(before)+1) == buf.get_char_count()
        assert logical_offset(buf, buf.get_char_count()) == len(before)+1
        assert ('phrase', 'Bold only') in state.link_lookup.values()
        assert ('page', '0001') in state.link_lookup.values()
        assert len(badges.anchors) == 12
        cells = {b for b, _ in badges.anchors if b != buf}
        cell, = cells
        assert cell.get_text(*cell.get_bounds(), True) == PHRASE + ', cell ending'
        cell.select_range(*cell.get_bounds())
        assert app._get_agent_panel_selection() == PHRASE + ', cell ending'
        assert plain_copy(cell) == PHRASE + ', cell ending'
        cell.place_cursor(cell.get_start_iter())
        buf.place_cursor(buf.get_start_iter())
        def widgets(buffer):
            return [a.get_widgets()[0] for b, a in reversed(badges.anchors) if b == buffer]
        buttons = widgets(cell)
        assert [w.get_label() for w in buttons] == ['Hearing', 'Minutes', 'Filing', 'Report ×2', 'Motion ×2']
        assert 'first in file order' in buttons[-1].get_tooltip_text()
        assert widgets(buf)[-2].get_label() == 'Unverified'
        assert buf.get_iter_at_child_anchor(next(a for b, a in reversed(badges.anchors) if b == buf)).get_offset() == before.index('. Bold') + 1
        stamp = badges.cancel
        app._refresh_ai_quote_colors()
        app._on_ai_output_view_mapped(None, core.AI_VIEW_AGENT_QA)
        assert stamp is badges.cancel
        wait(lambda: buttons[0].get_width() > 0)
        table_view = buttons[0].get_ancestor(core.Gtk.TextView)
        assert table_view.get_hadjustment().get_upper() <= table_view.get_width() + 1
        app.win.set_title('Focus Synthetic Source Badges')
        if os.environ.get('FOCUS_BADGE_HOLD'):
            state.view.scroll_to_iter(buf.get_iter_at_offset(before.index('The report')), 0, True, 0, 0)
        hold = time.monotonic() + float(os.environ.get('FOCUS_BADGE_HOLD', '0'))
        wait(lambda: time.monotonic() >= hold, 60)
        x, y = buttons[0].translate_coordinates(state.view, 4, 4)
        assert app._ai_link_at_coords(state.view, x, y, state.link_lookup) is None
        app._set_transcript_view('readable')
        assert buttons[0].grab_focus() and buttons[0].activate()
        wait(lambda: app._current_page_number() == 5)
        assert not app._grep_active
        def highlighted():
            source = app.textview.get_buffer()
            tag = source.get_tag_table().lookup('match-highlight')
            return ''.join(it.get_char() for it in map(source.get_iter_at_offset, range(source.get_char_count()))
                           if it.has_tag(tag))
        assert highlighted().lower() == 'return for a review'
        app._activate_link(('phrase', PHRASE))
        wait(lambda: app._grep_active and app._current_page_number() == 1)
        assert {n for n, _ in app._grep_match_order} == set(range(1, 9))
        buttons[3].emit('clicked')
        wait(lambda: app._current_page_number() == 3)
        assert highlighted() == PHRASE and not app._grep_match_order
        buttons[0].emit('clicked')
        app._show_page_from_link('2')
        wait(lambda: badges.pending.done())
        assert app._current_page_number() == 2
        assert contents() == original
        inv.pages[4][1].write_text('changed')
        previous = badges.scan
        buttons[0].emit('clicked')
        wait(lambda: badges.scan is not None and badges.scan is not previous)
        assert 'Hearing' not in [w.get_label() for w in widgets(cell)]
        assert app._current_page_number() == 2
        app._on_latest_answer_clicked(None)
        wait(lambda: badges.scan is not None)
        assert badges.identity[1:3] == (live.answer_id, False)
        # A quote in the second fragment must appear after the join, not in
        # the hidden box source. Limit only widgets, not ordinary links.
        monkeypatch.setattr(answer_badges, 'LIMIT', 2)
        notices = []
        monkeypatch.setattr(app, '_ai_transient_toast', notices.append)
        followup = replace(live, answer_id=new_answer_id(), markdown=(
            '┌───────────┬──────────────────────┐\n│ Item      │ Result               │\n'
            '├───────────┼──────────────────────┤\n│ Review    │ They should          │\n'
            '│           │ “return for a review”. │\n└───────────┴──────────────────────┘\n\n'
            'Another “missing phrase”.'))
        app._display_agent_snapshot(followup, is_saved=False)
        wait(lambda: badges.scan is not None)
        assert len(badges.anchors) == 2 and len(notices) == 1
        joined, anchor = badges.anchors[-1]
        assert joined != buf and joined.get_text(*joined.get_bounds(), True) == 'They should ' + PHRASE + '.'
        assert joined.get_iter_at_child_anchor(anchor).get_offset() == len('They should ' + PHRASE + '.')
        assert ('phrase', 'missing phrase') in state.link_lookup.values()
        phrase = 'continuous passage across pages'
        split = replace(live, answer_id=new_answer_id(), markdown=f'Test “{phrase}”.')
        app._display_agent_snapshot(split, is_saved=False)
        wait(lambda: badges.scan and phrase in badges.scan.results)
        button, = widgets(buf)
        assert button.get_label() == 'Report'
        assert 'File pages 1–2' in button.get_tooltip_text()
        button.emit('clicked')
        wait(lambda: app._current_page_number() == 1 and highlighted() == 'continuous passage')
        app._go_next()
        assert highlighted() == 'across 2 pages'
        if os.environ.get('FOCUS_SPLIT_HOLD'):
            app.win.set_title('Synthetic Split Passage')
            until = time.monotonic() + float(os.environ['FOCUS_SPLIT_HOLD'])
            wait(lambda: time.monotonic() >= until, 60)
        app._go_last()
        assert not highlighted()
        app._show_page_from_link('2')
        assert highlighted() == 'across 2 pages'
        app._go_prev()
        assert highlighted() == 'continuous passage'
        app._activate_link(('phrase', phrase))
        wait(lambda: app._grep_active)
        assert app._grep_match_order == [(1, 0)]
        assert highlighted() == 'continuous passage'
        app._go_next()
        assert highlighted() == 'across 2 pages'
        app._go_next()
        assert not highlighted()
        app._go_first()
        assert highlighted() == 'continuous passage' and app._grep_active
        app._activate_link(('phrase', 'different physical documents'))
        wait(lambda: app._grep_active and app._current_page_number() == 3)
        assert app._grep_match_order == [(3, 0)]  # Never join different documents.
        assert highlighted() == 'Different physical documents'
        app._go_first()
        assert not highlighted() and app._grep_active
        app._go_last()
        app._navigate_grep_match(1, wrap=True)
        assert app._current_page_number() == 3 and highlighted() == 'Different physical documents'
        app._on_grep_stop_search(None)
        assert not highlighted()
        app._go_next()
        assert not highlighted()
        button.emit('clicked')
        wait(lambda: app._current_page_number() == 1 and highlighted() == 'continuous passage')
        right.write_text('Changed continuation.')
        app._go_next()
        assert not highlighted() and not app._record_highlights
        app._display_agent_snapshot(live, is_saved=False)
        other = tmp_path / 'other'
        other.mkdir()
        record(other)
        pending = badges.cancel
        app._apply_input_dir(other, persist=False)
        assert pending.is_set() and not badges.anchors
    finally:
        app.win.close()
        badges.close()
        app.quit()
