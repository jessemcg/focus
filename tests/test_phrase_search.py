from threading import Event

import pytest

from focus import app
from focus.answer_sources import resolve, revalidate
from focus.phrase_search import Page, View, compile_query
from test_answer_sources import record


@pytest.mark.parametrize('phrase,source,expected', [
    ('new information', 'new 3 | information', True),
    ('the order', 'the or der', True), ('the report', 'the “report”', True),
    ('court order', 'court ordered', True), ('every week', 'every 2 weeks', True),
    ('clinic visits', 'cli nic~vis its', True),
    ('court-ordered visits', 'court-~ordered visits', True),
    ('the order', 'the\n\n\norder', False), ('did enter', 'did~not enter', False),
    ('the order', 'the~12345678 order', True), ('the order', 'the~123456789 order', False),
    ('the order', 'the 3 4 order', False), ('the order', 'the\n\norder', True),
    ('café file', 'Cafe\u0301\r\nﬁle', True), ('kids', 'Kİdſ', True),
    ('café', 'cafe\u0301', True), ('files', 'ﬁles', True),
    ('the order', 'THE|ORDER', True), ('the order', 'THE||2 order', True),
    ('two words', 'two~2 3 words', False), ('new information', 'new~3 | information', True),
    ('the order', 'THE order, the order', True), ('|', 'text', False),
])
def test_differential(tmp_path, monkeypatch, phrase, source, expected):
    inv = record(tmp_path)
    for n, path in inv.pages:
        path.write_bytes((source.split('~') + [''] * 9)[n-1].encode())
    query = compile_query(phrase)
    assert query or not expected
    result = {}

    class Worker:
        def _on_grep_search_finished(self, generation, hits, pages, *, tails, digests):
            result.update(hits=hits, tails=tails)

    monkeypatch.setattr(app.GLib, 'idle_add', lambda fn, *args: fn(*args))
    if query:
        app.Focus._grep_search_worker(Worker(), query.regex, 1, Event(), [1, 2],
                                       dict(inv.pages), frozenset(), inv.layout, query)
        assert bool(result['hits']) == expected
        page = Page(1, source.split('~')[0], False)
        view = View(page)
        assert list(view.occurrences(query)) == list(view.occurrences(query, filtered=False))
        if '~' not in source:
            assert result['hits'].get(1, []) == [page.display(s) for s, _ in view.occurrences(query)]
    link = '“' + phrase + '.”'
    scan = resolve(inv, [link], Event())
    badges = scan.results[link].badges
    assert bool(badges) == expected
    for badge in badges:
        display = revalidate(inv, scan, link, badge.hit, Event())
        for page, (_, span) in display.items():
            assert span == result['hits' if page == 1 else 'tails'][page][0]


@pytest.mark.parametrize('page', [4, 8])
def test_minutes_and_filings_remain_searchable(tmp_path, page):
    inv = record(tmp_path)
    inv.pages[page - 1][1].write_text('Every 2 weeks, every 3 weeks')
    scan = resolve(inv, ['every week'], Event())
    hit, = [b.hit for b in scan.results['every week'].badges if b.hit.page == page]
    text, span = revalidate(inv, scan, 'every week', hit, Event())[page]
    assert text[slice(*span)] == 'Every 2 week'


def test_mirror_rules():
    from focus import phrase_search
    from furniture_fixture import check_patterns
    check_patterns(phrase_search)
