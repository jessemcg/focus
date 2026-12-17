"""Fictional raw CRLF pages; shared by producer and consumer tests."""
import json


def check_patterns(engine):
    import hashlib
    queries = ['one two', 'a b c', 'yes | no', 'the “report”', 'court-ordered visits', 'A ﬃle']
    patterns = '\n'.join(engine.build_pattern(engine.preprocess_phrase(q)) for q in queries)
    assert hashlib.sha256(patterns.encode()).hexdigest() == 'b2ca53241213b0ab520d11894758861250f94d3c14d08d560fb145756e079f5b'


def bundle(root, kind='report', count=3):
    for name in ('artifacts', 'text_pages', 'classification'):
        (root / name).mkdir()
    side = 'RT' if kind == 'hearing' else 'CT'
    token = 'RT_body' if kind == 'hearing' else 'CT_' + kind
    rows, finals = [], []
    for n in range(1, count + 1):
        name = f'{n:04}.txt'
        body = 'Some testimony. We will return for' if n == 1 else 'a 3 review of the entire record.'
        (root / 'text_pages' / name).write_bytes(f'COURT\r\n{body}\r\n{80+n}\r\n'.encode())
        rows.append(dict(file_page=n, page_type=side.lower() + '_page', transcript_page_number=n+80))
        finals.append(json.dumps(dict(file_name=name, page_type=token)))
    (root / 'classification' / f'{side}_basic_advanced_corrected_dates_names.jsonl').write_text('\n'.join(finals))
    (root / 'artifacts/transcript_page_numbers.json').write_text(json.dumps(dict(entries=rows)))
    (root / 'artifacts' / f'{kind}_boundaries.json').write_text(json.dumps([dict(start_page='0001', end_page=f'{count:04}')]))


def agent(task, batch, config):
    breaks = dict.fromkeys(task['breaks'], 'ordinary')
    if task['phase'] == 'analysis':
        return dict(breaks=breaks, keep=[], groups={key: 'pagination' if group['basis'] == 'official'
                    else 'running_header' if group['position'] == 0 else 'keep'
                    for key, group in task['groups'].items()})
    return dict(breaks=breaks, lines=dict.fromkeys(task['lines'], 'administrative'))
