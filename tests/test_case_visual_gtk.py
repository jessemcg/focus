"""Exercise real local Pi, GTK, VTE and the offline viewer in a disposable checkout."""
import os
from pathlib import Path
from time import monotonic, sleep

import pytest

from test_case_visual_pi import scripted
from focus import app as module, core
from focus.case_visual_store import load

SOURCE = '''root = Stack([Text("Review scheduled; dismissal not decided.","heading"), panels])
panels = Tabs([TabItem("Dispute",[claim,events,events,events,events]), TabItem("Next",[nextStep]), TabItem("Long",[longList])])
claim = Metric("Claim","$70",null,null,[Tooltip("Claim","Disputed","The other account says $90.")])
events = Table(["Event","Status"],[["Dismissal","Requested"],["Review","Scheduled"]])
nextStep = Faq([FaqItem("Was relief granted?","No disposition appears in the available report.")],false)
longList = Stack([''' + ','.join(['events'] * 20) + '])'


def wait(predicate, secs=8):
    end = monotonic() + secs
    while not predicate():
        core.GLib.MainContext.default().iteration(False)
        sleep(.002)
        assert monotonic() < end, predicate


def test_overview_transaction(tmp_path, scripted, monkeypatch):
    if not core.Gtk.init_check() or not core.Vte:
        pytest.skip('GTK/VTE required')
    requests, script = scripted
    from focus.research_skills import SkillPreferences, save_preferences
    save_preferences(SkillPreferences(str(tmp_path / 'skills'), ('fiction', 'reasoner'), 'high'), 'missing')
    monkeypatch.setattr(module, 'APPLICATION_ID', 'com.mcglaw.Focus.VisualSynthetic')
    (tmp_path / 'text_pages').mkdir()
    (tmp_path / 'text_pages/0001.txt').write_text('Fictional record page.')
    (tmp_path / 'case_name.txt').write_text('Synthetic Visual Check')
    (tmp_path / 'image_pages').mkdir()
    image = core.GdkPixbuf.Pixbuf.new(core.GdkPixbuf.Colorspace.RGB, False, 8, 425, 550)
    image.fill(0xDDEEFFFF)
    image.savev(str(tmp_path / 'image_pages/0001.png'), 'png', [], [])
    other = tmp_path / 'other'
    (other / 'text_pages').mkdir(parents=True)
    (other / 'text_pages/0001.txt').write_text('Unrelated fictional record.')
    app = module.Focus(input_override=tmp_path)
    assert app.register(None)
    app.activate()
    v = app._case_visual
    button = app._ai_view_buttons[core.AI_VIEW_CASE_OVERVIEW]

    def open_view():
        wait(button.get_visible)
        button.set_active(True)
        wait(lambda: v.active and v.make.get_mapped())

    def authorize():
        assert not any(word in v.message.get_label() for word in ('fiction/', 'Charges', 'Sends'))
        v.make.emit('clicked')
        assert v.running and app.app_update_blocked()
        assert v.spinner.get_spinning() and v.spinner.get_mapped()

    def drawn():
        return (v.grid and v.grid.painted and not v.grid.waiting and v.grid.frame.width == v.grid._width()
                and v.grid.frame.serial == v.grid.painted[0])

    try:
        open_view()
        assert not requests and not v.grid
        script.extend(['delay', dict(reference=True), dict(source=SOURCE)])
        authorize()
        wait(lambda: len(requests) == 1)
        v.cancel.emit('clicked')
        wait(lambda: not v.running)
        assert not v.spinner.get_spinning() and not v.spinner.get_visible()
        assert not load(tmp_path).artifact
        app._agent_question_entry.set_text('Unsent draft')
        authorize()
        app._set_ai_view(core.AI_VIEW_AGENT_QA)
        wait(lambda: not v.running)
        assert not v.active and not v.grid and v.saved.artifact, v.feedback
        assert not v.spinner.get_spinning() and not v.spinner.get_visible()
        assert app._agent_question_entry.get_text() == 'Unsent draft'
        assert v.saved.artifact['model']['model'] == 'reasoner'
        open_view()
        wait(drawn)
        grid = v.grid
        width = grid.frame.width
        wait(lambda: app._image_preview_button.get_mapped() and v.scroller.get_height() > 0)
        normal = v.scroller.get_height()
        assert grid.terminal.get_char_height() == app._agent_terminal.get_char_height()
        if os.getenv('FOCUS_VISUAL_INSPECT'):
            print('Synthetic visual ready', os.getpid(), flush=True)
            end = monotonic() + 90
            wait(lambda: monotonic() >= end or (tmp_path.parent / 'resume').exists(), 95)
            if v.expanded:
                v._expand()
        v.expand.emit('clicked')
        wait(lambda: drawn() and v.scroller.get_max_content_height() > normal)
        wait(lambda: v.scroller.get_height() >= min(grid.terminal.get_height(), v.scroller.get_max_content_height()))
        assert v.expanded and grid.frame.width == width and grid.widget.get_root() is app.win
        assert v.expand.get_label() == 'Collapse'
        long_tab = next(t for t in grid.frame.hits if t.label == 'Long')
        grid.controls[long_tab.id].emit('clicked')
        wait(lambda: drawn() and len(grid.frame.rows) > 80 and v.scroller.get_height() < grid.terminal.get_height())
        rail = app._image_preview_rail
        minimum = rail.measure(core.Gtk.Orientation.VERTICAL, rail.get_width())[0]
        wait(lambda: abs(rail.get_height() - minimum) <= 2)
        assert app._image_preview_button.get_height() >= 270
        assert v.scroller.get_vadjustment().get_upper() > v.scroller.get_vadjustment().get_page_size()
        title = next(t for t in grid.frame.hits if t.label == 'Next')
        grid.controls[title.id].grab_focus()
        grid.controls[title.id].emit('clicked')
        wait(lambda: drawn() and any(t.kind == 'faq' for t in grid.frame.hits))
        assert app.win.get_focus() is grid.controls[title.id]
        core.Adw.StyleManager.get_default().set_color_scheme(core.Adw.ColorScheme.FORCE_DARK)
        v.expand.emit('clicked')
        assert not v.expanded and v.expand.get_label() == 'Expand'
        wait(lambda: drawn() and grid.frame.width == width)
        assert v.grid is grid and any(t.kind == 'faq' for t in grid.frame.hits)
        app._apply_input_dir(other, persist=False)
        assert not v.grid and not button.get_visible()
        with monkeypatch.context() as offline:
            offline.setenv('PI_CODING_AGENT_DIR', str(tmp_path / 'no-pi'))
            offline.setattr(app, '_resolve_agent_command', lambda _: pytest.fail('No Pi during reopen'))
            app._apply_input_dir(tmp_path, persist=False)
            open_view()
            wait(drawn)
            assert len(requests) == 3
            text = tmp_path / 'artifacts/case_overview.md'
            text.parent.mkdir(exist_ok=True)
            text.write_bytes((Path(__file__).parent / 'fixtures/case_overview_v1.md').read_bytes())
            app._refresh_case_overview()
            wait(lambda: v.text.get_visible())
            v.text.emit('clicked')
            wait(lambda: app._overview_scroller.get_mapped())
            assert not v.showing
            app._set_ai_view(core.AI_VIEW_AGENT_QA)
            open_view()
            assert not v.showing
            v.visual.emit('clicked')
            wait(drawn)
            cell_height = v.grid.terminal.get_char_height()
            app._set_font_preferences(ai_font_size_pt=18, persist=False)
            wait(drawn)
            assert v.grid.terminal.get_char_height() == cell_height
            assert len(requests) == 3
        (tmp_path / 'summaries/motions_sum.md').write_text('Withdrawal requested.')
        app._refresh_case_overview()
        wait(lambda: not v.current)
        assert not v.showing and v.visual.get_label() == 'Previous visual'
        previous = load(tmp_path)
        script.extend([dict(reference=True), dict(source=SOURCE)])
        authorize()
        wait(lambda: not v.running)
        wait(drawn)
        assert load(tmp_path).revision != previous.revision and len(requests) == 5
        script.append('delay')
        authorize()
        wait(lambda: len(requests) == 6)
        app._apply_input_dir(other, persist=False)
        wait(lambda: not v.running)
        assert not load(other).artifact and not v.grid
        with monkeypatch.context() as missing:
            missing.setattr('focus.ui.case_visual.node_path', lambda: None)
            app._apply_input_dir(tmp_path, persist=False)
            open_view()
            wait(lambda: v.message.get_visible() and not v.make.get_sensitive())
            assert not v.grid and app._overview_markdown and len(requests) == 6
    finally:
        v.reset()
        app._stop_ai_panel_resize_tracking()
        app.win.destroy()
        app.quit()
