"""Synthetic templates only: no record files or provider calls."""
from threading import Event
from types import SimpleNamespace

import pytest

from focus import margin_patterns as margins
from focus.record_margins import simple_margins


COURT = 'Superior Court of California, County of Sample'
ORDER = 'ALL PREVIOUS ORDERS REMAIN IN FULL FORCE AND EFFECT.'
NOTICE = ('Pursuant to the applicable code and rules of court, information in this '
          'case shall not be disclosed without authorization.')
CERTIFICATE = ('ATTEST: This is a correct copy of the original on file. CLERK OF THE SUPERIOR COURT\n'
               'By ___________________________\n1/02/2026 10:33:52 SAMPLE01\nCopies: ___A ___B___C ___Counsel')
BODY = f'Case No. 555    Date: 07/20/2026   Time: 09:30 AM   Page 2\n{ORDER}\nTHE COURT ORDERS:'


def style(tmp_path, text, peers=(), number=817):
    label = SimpleNamespace(transcript_page_number=number, status='selected') if number else None
    spans = simple_margins(text, tmp_path, 5, label, False)
    paths = []
    for i, other in enumerate(peers):
        path = tmp_path / f'peer{i}.txt'
        path.write_text(other)
        paths.append(path)
    candidates = margins.candidates(margins.rows(text))
    spans.extend(margins.repeated(candidates, tmp_path, paths, Event()))
    return [text[a:b] for a, b in sorted(spans)]


@pytest.mark.parametrize('marker', ['–817–', '—817—', '- 817 -', '−817−'])
def test_nested_footer_with_repeated_notice(tmp_path, marker):
    text = f'{ORDER}\n*{NOTICE}*\nMinute Order\nPage 1 of 2\n{marker}'
    wrapped = text.replace('of court, ', 'of court,\n').replace('1 of 2', '2 of 2')
    ocr = text.replace('applicable', 'appllcable').upper()
    assert style(tmp_path, text, [wrapped, ocr]) == [f'*{NOTICE}*', 'Minute Order', 'Page 1 of 2', marker]
    assert style(tmp_path, text, [wrapped]) == ['Minute Order', 'Page 1 of 2', marker]
    assert marker not in style(tmp_path, text, number=999)
    assert marker in style(tmp_path, text, number=None)


def test_embedded_clerk_block_not_standalone_certificate(tmp_path):
    text = f'817\n{BODY}\n{CERTIFICATE}'
    other = text.replace(' 10:33:52 SAMPLE01', '11:25:18 EXAMPLE').replace('correct copy', 'correct\ncopy')
    assert style(tmp_path, text, [other, text]) == ['817', 'Page 2', CERTIFICATE]
    for changed in [text.replace('By ___', 'By Signed ___'), CERTIFICATE,
                    text.replace('Copies: ___A', 'Copies: _X_A')]:
        assert CERTIFICATE.splitlines()[0] not in ' '.join(style(tmp_path, changed, [changed, changed]))


def test_statutory_use_and_disclosure_notice_not_other_directives(tmp_path):
    notice = ('Pursuant to Sample Code § 100 and Rule 12: Records shall be used only in this case '
              'and shall not be disseminated for any other purpose.')
    text = f'{ORDER}\n{notice}\nMinute Order\nPage 1 of 1'
    wrapped = text.replace('shall be', 'shall\nbe').replace('shall not', 'shall not\n')
    assert notice in style(tmp_path, text, [text, wrapped])
    changed = text.replace('be used only', 'be produced by Monday')
    assert not any('Monday' in line for line in style(tmp_path, changed, [changed, changed]))


def test_recurring_header_partial_fields_and_separated_footer(tmp_path):
    text = (f'{COURT}\nCase No. 222\nPage: 2\n{ORDER}\n*** END OF ORDER ***\n'
            'Signature: Sample\nDeputy Clerk\nFiled 2/3/2026\nPrinted: 02/03/2026 09:05:02 AM\nPage: 2\n–817–')
    peers = [text.replace('County', 'Court'), text.replace('County', 'COUNTY')]
    assert style(tmp_path, text, peers) == [COURT, 'Page: 2', '*** END OF ORDER ***',
                                            'Printed: 02/03/2026 09:05:02 AM', 'Page: 2', '–817–']


@pytest.mark.parametrize('value', ['Page 1', 'Page: 1', 'Page 1/2', 'Page 1 of 3', '1 of 3',
                                   'Generated: 2026-04-25 10:30', '******** CONTINUED ON NEXT PAGE ********'])
def test_explicit_edges_do_not_require_metadata(tmp_path, value):
    assert style(tmp_path, ORDER + '\n' + value, number=None) == [value]
    middle = '\n'.join([ORDER] * 8 + [value] + [ORDER] * 8)
    assert not style(tmp_path, middle, [middle, middle])


def test_repetition_is_not_sufficient(tmp_path):
    text = ('THE COURT ORDERS:\nNext hearing on 5/12/2026 at 12:00 PM.\n'
            'The evidence on page 3 is admitted.\n12/13/2026\n1/3\n'
            'Confidential report: the court orders disclosure under the code.\n'
            'Appearing on behalf of the county.\n' + ORDER)
    assert not style(tmp_path, text, [text] * 4)
    form = 'FORM AB-123 (Rev. 01/2026)'
    assert style(tmp_path, text + '\n' + form, [text + '\n' + form] * 2) == [form]


def test_peer_budget_and_cancellation(tmp_path):
    pages = list(range(1, 2001))
    paths = {p: tmp_path / f'{p:04}.txt' for p in pages}
    selected = margins.peer_paths(1000, pages[::10], pages, paths)
    assert len(set(selected)) == 16 and paths[1000] not in selected and paths[999] in selected
    cancel = Event()
    cancel.set()
    assert not margins.repeated(margins.candidates(margins.rows(COURT + '\n' + BODY)), tmp_path, selected, cancel)
