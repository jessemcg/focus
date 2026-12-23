from pathlib import Path
from threading import Event
import json

import pytest

from focus import app, page_furniture_contract as c
from focus.answer_sources import Inventory, resolve, revalidate, stale_split
from focus.core import _resolve_record_layout
from focus.phrase_search import compile_query
from furniture_fixture import bundle, agent, wrapped_report, wrapped_agent


def test_vendored_contract():
    sibling = Path(__file__).resolve().parents[2] / 'RecordPrep'
    if not sibling.exists():
        pytest.skip('no sibling checkout')
    assert Path(c.__file__).read_bytes() == (sibling / 'recordprep/page_furniture_contract.py').read_bytes()
    assert Path(__file__).with_name('furniture_fixture.py').read_bytes() == (sibling / 'tests/furniture_fixture.py').read_bytes()


def prepared(tmp_path, kind, internal=False):
    if internal == 'wrapped':
        wrapped_report(tmp_path)
    else:
        bundle(tmp_path, kind)
    if internal == 'edges':
        for n, marker in enumerate(('–81–', '◆ B', '§C'), 1):
            path = tmp_path / 'text_pages' / f'{n:04}.txt'
            path.write_bytes(path.read_bytes().replace(str(80+n).encode(), marker.encode()))
    if internal is True:
        for n in range(1, 4):
            path = tmp_path / 'text_pages' / f'{n:04}.txt'
            path.write_bytes(path.read_bytes().replace(str(80+n).encode(), f'Footer\r\n{n}'.encode()))
    read = lambda path: (tmp_path / path).read_bytes()
    pages = (1, 2, 3)
    docs, numbers, *_ = c.inventory(read, pages)
    doc, = docs.values()
    tables, hashes, groups = c.materialize(doc, numbers, read, agent_edges=internal == 'edges')
    if internal == 'edges':
        roles = {f'p{n}l{i}': role for n in pages for i, role in enumerate(('running_header', 'keep', 'pagination'))}
        analysis = dict(groups=roles, keep=[], breaks={'1': 'ordinary', '2': 'ordinary'})
    else:
        assess = wrapped_agent if internal == 'wrapped' else agent
        analysis = assess(dict(phase='analysis', groups=groups, breaks=['1', '2']), None, None)
    if internal is True:
        for gid, group in groups.items():
            if group['edge'] == 'bottom':
                analysis['groups'][gid] = 'pagination' if group['basis'] == 'report_counter' else 'running_footer'
    lines = [i for gid, group in groups.items() if analysis['groups'][gid] != 'keep' for i in group['instances']]
    safety = agent(dict(phase='safety', lines=lines, breaks=['1', '2']), None, None)
    item = c.assemble(doc, tables, hashes, groups, analysis, safety)
    data = dict(contract=c.CONTRACT, schema_version=1, generation={'method': c.CONTRACT}, documents=[item])
    if internal == 'edges':
        data['generation']['agent_edges'] = True
    elif internal:
        data['generation']['report_counters'] = True
        if internal == 'wrapped':
            data['generation']['wrapped_blocks'] = True
    layout = _resolve_record_layout(tmp_path)
    inv = Inventory(layout, tuple((n, layout.text_dir / f'{n:04}.txt') for n in pages))
    return inv, data


@pytest.mark.parametrize('kind,internal', [(kind, mode) for kind in c.KINDS for mode in (False, 'edges')] + [('report', True), ('report', 'wrapped')])
def test_join(tmp_path, kind, internal, monkeypatch):
    inv, data = prepared(tmp_path, kind, internal)
    if internal == 'edges':
        monkeypatch.setattr(c, 'propose', lambda *_: pytest.fail('legacy proposal used'))
    elif internal:
        assert any(g['basis'] == 'report_counter' for g in data['documents'][0]['groups'].values())
    item, = data['documents']
    pages, layout = [1, 2, 3], inv.layout
    phrase = 'will return for a review'
    assert not resolve(inv, [phrase], Event()).results[phrase].badges
    layout.page_furniture_path.write_text(json.dumps(data))
    scan = resolve(inv, [phrase], Event())
    hit = scan.results[phrase].badges[0].hit
    assert hit.source.category == kind
    shown = revalidate(inv, scan, phrase, hit, Event())
    assert [t[slice(*s)] for t, s in shown.values()] == ['will return for', 'a 3 review']
    class Worker:
        def _on_grep_search_finished(self, gen, hits, pages, *, tails, digests):
            self.results = hits, tails
    monkeypatch.setattr(app.GLib, 'idle_add', lambda fn, *args: fn(*args))
    worker = Worker()
    query = compile_query(phrase)
    app.Focus._grep_search_worker(worker, query.regex, 1, Event(), pages, dict(inv.pages),
                                 frozenset(), layout, query)
    assert worker.results == ({1: [shown[1][1]]}, {2: [shown[2][1]]})
    item['breaks'][0]['veto'] = True
    layout.page_furniture_path.write_text(json.dumps(data))
    assert stale_split(shown.guards, 2)
    with pytest.raises(ValueError):
        revalidate(inv, scan, phrase, hit, Event())
    assert not resolve(inv, [phrase], Event()).results[phrase].badges
    item['breaks'][0]['veto'] = False
    item['pages'][0]['excluded_spans'][-1]['start'] -= 1
    layout.page_furniture_path.write_text(json.dumps(data))
    assert not resolve(inv, [phrase], Event()).results[phrase].badges


def test_live_and_saved_assisted_highlights(tmp_path, monkeypatch):
    import os
    from focus import core
    from focus.saved_answers import AgentAnswerSnapshot, new_answer_id
    from test_answer_badges import wait
    if not core.Gdk.Display.get_default():
        pytest.skip('needs display')
    inv, data = prepared(tmp_path, 'report')
    inv.layout.page_furniture_path.write_text(json.dumps(data))
    monkeypatch.setattr(core, 'CONFIG_FILE', tmp_path / 'config.json')
    monkeypatch.setattr(app, 'APPLICATION_ID', f'com.mcglaw.Focus.Furniture.p{os.getpid()}')
    viewer = app.Focus(input_override=tmp_path)
    assert viewer.register(None)
    viewer.activate()
    badges = viewer._answer_badges
    phrase = 'will return for a review'
    live = AgentAnswerSnapshot(new_answer_id(), f'Test “{phrase}”.', 'Test', 'Subtitle', 'complete',
                               'submit_tool', 'answered', 'toolUse', 'What happened?')
    def highlighted():
        buf = viewer.textview.get_buffer()
        tag = buf.get_tag_table().lookup('match-highlight')
        if tag is None:
            return ''
        return ''.join(it.get_char() for it in map(buf.get_iter_at_offset, range(buf.get_char_count()))
                       if it.has_tag(tag))
    try:
        wait(lambda: viewer._margin_cancel is None)
        buf = viewer.textview.get_buffer()
        margin = buf.get_tag_table().lookup('record-margin')
        assert margin and buf.get_start_iter().has_tag(margin)
        assert not buf.get_iter_at_offset(8).has_tag(margin)
        viewer._set_ai_view(core.AI_VIEW_AGENT_QA)
        viewer._ai_panel_revealer.set_reveal_child(True)
        for saved in (False, True):
            viewer._set_transcript_view('readable' if saved else 'original')
            snap = AgentAnswerSnapshot.from_saved(live.to_saved()) if saved else live
            viewer._display_agent_snapshot(snap, is_saved=saved)
            wait(lambda: badges.anchors)
            button = badges.anchors[0][1].get_widgets()[0]
            assert 'Find match' in button.get_tooltip_text()
            button.emit('clicked')
            wait(lambda: highlighted() == 'will return for')
            viewer._go_next()
            assert highlighted() == 'a 3 review'
            viewer._activate_link(('phrase', phrase))
            wait(lambda: viewer._grep_active and highlighted() == 'will return for')
            viewer._go_next()
            assert highlighted() == 'a 3 review'
        data['documents'][0]['breaks'][0]['veto'] = True
        inv.layout.page_furniture_path.write_text(json.dumps(data))
        viewer._go_prev()
        assert not highlighted() and not viewer._grep_active
        assert not buf.get_start_iter().has_tag(margin)
    finally:
        viewer.win.close()
        badges.close()
        viewer.quit()
