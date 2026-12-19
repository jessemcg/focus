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


def wrapped_report(root):
    bundle(root)
    for n in range(1, 4):
        header = 'Example   report' if n == 2 else 'Example\r\nreport'
        footer = 'Report copy 01/01/2020' if n != 2 else 'Report copy\r\n01/01/2020'
        body = 'Some testimony. We will return for' if n == 1 else 'a 3 review of the entire record.'
        extra = f'This is synthetic body text specific to file page {n} and not part of its margins.'
        body = extra + ' ' + body if n == 1 else body + ' ' + extra
        raw = f'{80+n}\r\n{header}\r\n{body}\r\n{footer}\r\n{n}\r\n'
        (root / 'text_pages' / f'{n:04}.txt').write_bytes(raw.encode())


def wrapped_agent(task, batch, config):
    result = agent(task, batch, config)
    if task['phase'] == 'analysis' and 'document_range' not in task:
        for gid, group in task['groups'].items():
            if group['basis'] == 'wrapped':
                result['groups'][gid] = 'running_header' if group['edge'] == 'top' else 'running_footer'
            elif group['basis'] == 'report_counter':
                result['groups'][gid] = 'pagination'
    return result


def agent(task, batch, config):
    breaks = dict.fromkeys(task['breaks'], 'ordinary')
    if task['phase'] == 'analysis' and 'document_range' in task:
        # Synthetic model for these fictional pages, not a production detector.
        roles = {}
        for page in task['pages'].values():
            for key, text in page['edges'].items():
                if key not in task['groups']:
                    continue
                if text in (str(page['counter']), f"Page {page['counter']}", '1', '2', '3'):
                    roles[key] = 'pagination'
                elif text in ('COURT', 'Example', 'report', 'Example   report') or text.startswith('WARNING'):
                    roles[key] = 'running_header'
                elif text in ('Footer', 'Report copy', '01/01/2020', 'Report copy 01/01/2020'):
                    roles[key] = 'running_footer'
        return dict(breaks=breaks, reviewed=list(map(str, task['pages'])), groups=roles)
    if task['phase'] == 'analysis':
        return dict(breaks=breaks, keep=[], groups={key: 'pagination' if group['basis'] == 'official'
                    else 'running_header' if group['position'] == 0 else 'keep'
                    for key, group in task['groups'].items()})
    return dict(breaks=breaks, lines=dict.fromkeys(task['lines'], 'administrative'))
