import json
from threading import Event
from types import SimpleNamespace

import pytest

from focus.record_margins import load_reviewed, simple_margins
from test_page_furniture import prepared


def test_only_identified_edge_lines(tmp_path):
    def styled(text, label=None, rt=False):
        return [text[a:b] for a, b in simple_margins(text, tmp_path, 2, label, rt)]

    assert styled('  2RT 123  \nSUBSTANTIVE\nPage 8\n\nPage 2 of 4\n') == ['2RT 123', 'Page 2 of 4']
    assert not styled('2024\nSee Page 3\n10:34 AM\n11/03/2024 10:34 AM')
    assert not styled('Page 3 was missing.\nFiled 11/03/2024 10:34 AM')
    assert not styled('12\nREPORT\n12')
    label = SimpleNamespace(transcript_page_number=12, status='confirmed')
    assert styled('0012\nReport\n42', label) == ['0012']
    label.status = 'unresolved'
    assert not styled('0012\nReport\n42', label)
    footer = '11/03/2024 10:34 AM'
    text = f'CT 42\nDocument\n{footer}'
    assert styled(text) == ['CT 42']
    (tmp_path / 'text_pages').mkdir()
    (tmp_path / 'text_pages/0003.txt').write_text('Other text\n' + footer)
    assert styled(text) == ['CT 42', footer]
    assert styled('RT 42\nStatement\n11/03/2024 11:20AM', rt=True) == ['RT 42', '11/03/2024 11:20AM']


@pytest.mark.parametrize('mode', ['edges', 'wrapped'])
def test_reviewed_margins_preserve_crlf_positions_and_respect_veto(tmp_path, mode):
    inv, data = prepared(tmp_path, 'report', mode)
    path = inv.layout.page_furniture_path
    reserved = {}

    def load():
        path.write_text(json.dumps(data))
        reserved.clear()
        return load_reviewed(tmp_path, (1, 2, 3), Event(), reserved=reserved)

    text = (tmp_path / 'text_pages/0002.txt').read_text()
    reviewed = load()
    spans = reviewed[2].spans(2, text)
    assert spans[0][0] == 0
    assert spans[-1][1] == len(text.rstrip())
    assert not any('review of' in text[a:b] for a, b in spans)
    assert not reviewed[2].spans(2, text + 'changed')
    data['documents'][0]['breaks'][0]['veto'] = True
    assert all(a > 0 for a, b in load()[2].spans(2, text))
    assert 0 in reserved[2]  # Never promote this vetoed header via recurrence.
    (tmp_path / 'text_pages/0001.txt').write_text('changed')
    assert not load()
