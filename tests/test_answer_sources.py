"""Synthetic, read-only physical-source checks."""
import json
from threading import Event

import pytest

from focus.answer_sources import Inventory, resolve, revalidate
from focus.core import _resolve_record_layout


PHRASE = 'return for a review'


def record(root):
    (root / 'text_pages').mkdir()
    (root / 'artifacts').mkdir()
    layout = _resolve_record_layout(root)
    docs, rows, pages = [], [], []
    for i, (kind, first, last, date) in enumerate([
        ('report', 1, 2, '12/20/2025'), ('report', 3, 3, 'Feb. 3, 2025'),
        ('minute_order', 4, 4, 'January 6, 2025'), ('hearing', 5, 5, '2025-01-05'),
        ('motion', 6, 6, 'undated'), ('motion', 7, 7, 'not known'),
        ('form', 8, 8, '01/06/2025'), ('report', 9, 9, 'February 31, 2024'),
    ]):
        key = f'd{i}'
        docs.append(dict(id=key, type=kind, label=f'Title {i}', date=date,
                         start_page=first, end_page=last, date_key='1900-01-01'))
        for page in range(first, last+1):
            path = layout.text_dir / f'{page:04d}.txt'
            text = 'First: return for a review. Again: return for a review.'
            if page == 5:
                text = ' 9 | THE COURT:\r\n10 | RETURN FOR\r\n11 | A REVIEW.\r\n12 | Traﬃc|rules.'
            if page == 9:
                text = 'every 2 weeks, do not go, w ords, weeks, every: week'
            path.write_bytes(text.encode())
            pages.append((page, path))
            rows.append(dict(file_page=page, document_ids=[key], citation_label=f'Page {page}',
                             page_type='RT_body' if kind == 'hearing' else 'CT_' + kind + '_first_page'))
    layout.source_map_path.write_text(json.dumps(dict(schema_version=2, pages=rows, documents=docs)))
    return Inventory(layout, tuple(pages))


def test_legacy_badges_preserve_find_and_navigation(tmp_path):
    inv = record(tmp_path)
    layout = inv.layout
    mapping = json.loads(layout.source_map_path.read_text())
    for row in mapping['pages']:
        row['page_type'] = 'RT_page' if row['file_page'] == 5 else ' ct_page '
    layout.source_map_path.write_text(json.dumps(mapping))
    layout.transcript_page_numbers_path.write_text(json.dumps({'entries': mapping['pages']}))
    layout.minutes_boundaries_path.write_text(json.dumps([dict(start_page='0004', end_page='0004')]))
    # Generic ownership must not authorize a new join, even within one report.
    inv.pages[0][1].write_text(PHRASE + ' left side')
    inv.pages[1][1].write_text('right side ' + PHRASE)
    split = 'left side right side'
    scan = resolve(inv, [PHRASE, split, 'traffic rules'], Event())
    assert not scan.results[split].badges and not scan.results[split].unclassified
    result = scan.results[PHRASE]
    assert not result.unclassified
    assert {b.hit.source.category for b in result.badges} == {'report', 'minute_order', 'motion', 'form', 'hearing'}
    minute = next(b for b in result.badges if b.hit.source.category == 'minute_order')
    assert minute.count == 1 and minute.hit.page == 4
    assert revalidate(inv, scan, PHRASE, minute.hit, Event())[4][1] == minute.hit.span
    hearing, = scan.results['traffic rules'].badges
    assert hearing.hit.source.category == 'hearing'
    assert 5 in revalidate(inv, scan, 'traffic rules', hearing.hit, Event())


@pytest.mark.parametrize('case', ['boundary', 'missing', 'opposite', 'cover', 'conflict',
                                  'range', 'overlap', 'invalid_id', 'modern'])
def test_minute_badge_ownership(tmp_path, case):
    inv = record(tmp_path)
    layout = inv.layout
    phrase = 'unique minute passage'
    inv.pages[3][1].write_text(phrase)
    mapping = json.loads(layout.source_map_path.read_text())
    row = mapping['pages'][3]
    if case != 'modern':
        row['page_type'] = 'ct_page'
    if case in ('boundary', 'missing'):
        row.pop('document_ids')
    if case == 'invalid_id':
        row['document_ids'] = ['missing']
    layout.source_map_path.write_text(json.dumps(mapping))
    token = {'opposite': 'rt_page', 'cover': 'CT_cover', 'conflict': 'CT_report',
             'modern': 'CT_minute_order'}.get(case, 'ct_page')
    layout.transcript_page_numbers_path.write_text(json.dumps({
        'entries': [dict(file_page='0004', page_type=token)]}))
    if case != 'missing':
        bounds = [dict(start_page=4, end_page=5 if case == 'range' else 4)]
        layout.minutes_boundaries_path.write_text(json.dumps(bounds * (2 if case == 'overlap' else 1)))
    result = resolve(inv, [phrase], Event()).results[phrase]
    if case in ('boundary', 'modern'):
        badge, = result.badges
        assert badge.hit.source.category == 'minute_order' and not result.unclassified
    else:
        assert result.unclassified and not result.badges


def test_physical_sources(tmp_path):
    inv = record(tmp_path)
    scan = resolve(inv, [PHRASE, 'traffic rules', 'every week', 'do go', 'words', 'week', 'every weeks'], Event())
    badges = scan.results[PHRASE].badges
    assert [(b.hit.source.category, b.hit.page, b.count) for b in badges] == [
        ('hearing', 5, 1), ('minute_order', 4, 1), ('form', 8, 1), ('report', 3, 2), ('motion', 6, 2)]
    assert badges[-1].undated and badges[-1].hit.source.title == 'Title 4'
    assert badges[3].hit.span == (7, 26)
    hit = badges[0].hit
    raw = inv.pages[4][1].read_bytes().decode()
    assert raw[slice(*hit.span)] == 'RETURN FOR\r\n11 | A REVIEW'
    text, span = revalidate(inv, scan, PHRASE, hit, Event())[hit.page]
    assert text[slice(*span)] == 'RETURN FOR\n11 | A REVIEW'
    assert raw[slice(*scan.results['traffic rules'].badges[0].hit.span)] == 'Traﬃc|rules'
    assert not scan.results['do go'].badges
    for key in ['every week', 'words', 'every weeks']:
        assert scan.results[key].badges[0].hit.page == 9
    assert len(scan.results['week'].badges) == 1


def test_cross_page_evidence(tmp_path):
    inv = record(tmp_path)
    left, right, other = [p for _, p in inv.pages[:3]]
    left.write_bytes('Earlier traffic.\r\nOnly Traﬃc |\r\n'.encode())
    right.write_bytes(b'\r\nrules apply. Not here')
    other.write_text('either.')
    phrase = 'traffic rules apply'
    scan = resolve(inv, [phrase, 'not here either', 'only rules', 'traffic rule'], Event())
    badge, = scan.results[phrase].badges
    assert badge.count == 1 and badge.hit.page == 1 and badge.hit.continuation.page == 2
    assert not any(scan.results[q].badges for q in ('not here either', 'only rules'))
    assert {b.hit.page for b in scan.results['traffic rule'].badges} == {1, 5}
    verified = revalidate(inv, scan, phrase, badge.hit, Event())
    assert [text[slice(*span)] for text, span in verified.values()] == ['Traﬃc', 'rules apply']
    right.write_text('different')
    with pytest.raises(ValueError):
        revalidate(inv, scan, phrase, badge.hit, Event())


def test_split_transcript_uses_each_pages_own_gutters(tmp_path):
    inv = record(tmp_path)
    data = json.loads(inv.layout.source_map_path.read_text())
    data['documents'][0]['type'] = 'hearing'
    for row in data['pages'][:2]:
        row['page_type'] = 'RT_body'
    inv.layout.source_map_path.write_text(json.dumps(data))
    left, right = (path for _, path in inv.pages[:2])
    left.write_bytes(b'25 | THE COURT:\r\n26 | Earlier.\r\n27 | A new\r\n28 | hearing will\r\n')
    right.write_bytes(b' 1 | begin\r\n 2 | tomorrow.\r\n 3 | Next matter.\r\n 4 | Thank you.')
    phrase = 'new hearing will begin tomorrow'
    scan = resolve(inv, [phrase, 'new hearing begin tomorrow'], Event())
    hit = scan.results[phrase].badges[0].hit
    verified = revalidate(inv, scan, phrase, hit, Event())
    assert [t[slice(*s)] for t, s in verified.values()] == ['new\n28 | hearing will', 'begin\n 2 | tomorrow']
    assert not scan.results['new hearing begin tomorrow'].badges
    right.write_text('42\nbegin tomorrow.')
    assert not resolve(inv, [phrase], Event()).results[phrase].badges


def test_hearing_find_and_badge_with_mixed_citation_series(tmp_path, monkeypatch):
    import re
    from focus import app

    inv = record(tmp_path)
    path = inv.layout.source_map_path
    data = json.loads(path.read_text())
    data['citation_series'] = [{'citation_series_id': side, 'record_type': side} for side in ('RT', 'CT')]
    data['citation_series'].append({'record_type': 'CT'})  # Never match unkeyed document evidence.
    data['documents'][0]['type'] = 'hearing'
    for row in data['pages'][:2]:
        row.update(page_type='RT_body', citation_series_id='RT')
    path.write_text(json.dumps(data))
    left, right = (p for _, p in inv.pages[:2])
    left.write_bytes(b'We will return for\r\n')
    right.write_bytes(b'\r\na review tomorrow.')
    phrase = 'will return for a review'
    scan = resolve(inv, [phrase], Event())
    hit = scan.results[phrase].badges[0].hit
    verified = revalidate(inv, scan, phrase, hit, Event())
    assert [t[slice(*s)] for t, s in verified.values()] == ['will return for', 'a review']

    class Find:
        _read_text_file = app.Focus._read_text_file
        _map_normalized_span_to_original = app.Focus._map_normalized_span_to_original

        def _on_grep_search_finished(self, generation, hits, pages, *, tails, digests):
            self.hits, self.tails = hits, tails

    find = Find()
    monkeypatch.setattr(app.GLib, 'idle_add', lambda fn, *args: fn(*args))
    regex = re.compile(app.build_pattern(phrase), re.I | re.S)
    app.Focus._grep_search_worker(find, regex, 1, Event(), [1, 2], dict(inv.pages),
                                  frozenset({1, 2}), inv.layout)
    assert left.read_text()[slice(*find.hits[1][0])] == 'will return for'
    assert right.read_text()[slice(*find.tails[2][0])] == 'a review'
    original = data['pages'][1]
    for changes in ({'citation_series_id': 'CT'}, {'page_type': 'RT_body_first_page'}):
        data['pages'][1] = original | changes
        path.write_text(json.dumps(data))
        assert not resolve(inv, [phrase], Event()).results[phrase].badges


def test_boundary_count_and_conflicts(tmp_path):
    inv = record(tmp_path)
    path = inv.layout.source_map_path
    data = json.loads(path.read_text())
    for row in data['pages'][:3]:
        del row['document_ids']
    data['pages'][3]['document_ids'] = ['d0']
    data['pages'][4]['page_type'] = 'CT_form'
    path.write_text(json.dumps(data))
    inv.layout.report_boundaries_path.write_text(json.dumps([
        dict(start_page=1, end_page=2, report_date='Dec 2, 2025'),
        dict(start_page=3, end_page=3, report_date='2024-06-05')]))
    result = resolve(inv, [PHRASE], Event()).results[PHRASE]
    assert result.unclassified and result.badges[0].hit.page == 3
    assert {b.hit.source.category for b in result.badges} == {'report', 'motion', 'form'}
    for n in (4, 5):
        inv.pages[n-1][1].write_text('unrelated')
    assert resolve(inv, [PHRASE], Event()).results[PHRASE].badges[0].count == 2
    inv.layout.report_boundaries_path.unlink()
    reports = [b for b in resolve(inv, [PHRASE], Event()).results[PHRASE].badges
               if b.hit.source.category == 'report']
    assert reports[0].count is None and reports[0].hit.page == 1


@pytest.mark.parametrize('change', ['page', 'map', 'added', 'symlink', 'hardlink', 'utf8'])
def test_stale_or_partial(tmp_path, change):
    inv = record(tmp_path)
    scan = resolve(inv, [PHRASE], Event())
    page = inv.pages[4][1]
    if change == 'page':
        page.write_text('different')
    elif change == 'map':
        inv.layout.source_map_path.write_text('{"schema_version":999,"pages":[]}')
    elif change == 'added':
        (page.parent / '0020.txt').write_text(PHRASE)
    elif change == 'symlink':
        page.unlink()
        page.symlink_to(inv.pages[0][1])
    elif change == 'hardlink':
        (tmp_path / 'alias').hardlink_to(page)
    else:
        page.write_bytes(b'\xff')
    with pytest.raises(ValueError):
        revalidate(inv, scan, PHRASE, scan.results[PHRASE].badges[0].hit, Event())
    result = resolve(inv, [PHRASE], Event()).results[PHRASE]
    if change == 'map':
        assert result.unclassified and not result.badges
    elif change != 'page':
        assert result.partial and result.badges and all(b.count is None for b in result.badges)


def test_motion_packet_counts_components_not_lead(tmp_path):
    from test_motion_packets import packet

    grouping = packet()
    group = grouping['groups'][0]
    documents, rows, pages = [], [], []
    (tmp_path / 'text_pages').mkdir()
    (tmp_path / 'artifacts').mkdir()
    layout = _resolve_record_layout(tmp_path)
    for item in grouping['inventory']:
        key = item['paper_id']
        documents.append(dict(id=key, type='motion', start_page=item['start_page'],
                              end_page=item['end_page'], motion_group_id=group['group_id'],
                              motion_entry_title=group['display_title'], motion_name=item['source_title'],
                              motion_date=item['date'], motion_date_basis=item['date_basis'],
                              aliases=[key, group['group_id'], group['display_title']]))
        for number in range(item['start_page'], item['end_page'] + 1):
            rows.append(dict(file_page=number, document_ids=[key], motion_entries=[
                {k: group[k] for k in ('group_id', 'display_title', 'anchor_page', 'member_paper_ids')}]))
            path = layout.text_dir / f'{number:04d}.txt'
            path.write_text(PHRASE if 100 <= number <= 103 else 'other')
            pages.append((number, path))
    layout.source_map_path.write_text(json.dumps(dict(schema_version=2, documents=documents,
        pages=rows, motion_groups=grouping, counts={'motions': 4, 'motion_entries': 1})))
    result = resolve(Inventory(layout, tuple(pages)), [PHRASE], Event()).results[PHRASE]
    badge, = result.badges
    assert badge.count == 2 and badge.hit.page == 100 and not badge.hit.source.title


def test_partial_chronology_and_no_guessing(tmp_path):
    inv = record(tmp_path)
    path = inv.layout.source_map_path
    data = json.loads(path.read_text())
    data['documents'][0]['date'] = 'not known'
    data['documents'][1]['report_date'] = data['documents'][1].pop('date')
    data['documents'][3]['hearing_date'] = data['documents'][3].pop('date')
    data['documents'][4]['motion_date'] = '2025-01-01'
    path.write_text(json.dumps(data))
    badges = resolve(inv, [PHRASE], Event()).results[PHRASE].badges
    assert [(b.hit.page, b.undated) for b in badges] == [(6, True), (5, False), (4, False), (8, False), (3, True)]
    path.unlink()
    inv.layout.toc_path.write_text('Reports\nReport 0001')
    inv.layout.transcript_page_numbers_path.write_text(json.dumps({'entries': [{'file_page': 1, 'record_type': 'CT'}]}))
    result = resolve(inv, [PHRASE], Event()).results[PHRASE]
    assert result.unclassified and not result.badges


@pytest.mark.parametrize('target', ['page', 'metadata'])
def test_changed_during_scan_is_not_published(tmp_path, monkeypatch, target):
    from focus import answer_sources

    inv = record(tmp_path)
    read = answer_sources._read_page

    def changing(inventory, number, path):
        result = read(inventory, number, path)
        if number == 2:
            changed = inv.layout.source_map_path if target == 'metadata' else inv.pages[0][1]
            changed.write_text('changed')
        return result

    monkeypatch.setattr(answer_sources, '_read_page', changing)
    with pytest.raises(ValueError, match='Record changed'):
        resolve(inv, [PHRASE], Event())


def test_cancel(tmp_path):
    cancel = Event()
    cancel.set()
    with pytest.raises(InterruptedError):
        resolve(record(tmp_path), [PHRASE], cancel)
