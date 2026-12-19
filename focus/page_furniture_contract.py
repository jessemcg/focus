"""Source-bound page seams. Vendored unchanged by RecordPrep and Focus.

The reader receives a bounded no-follow read(relative_path) adapter. No model
output supplies text, coordinates, group membership, paths or regular expressions.
"""
from collections import Counter, defaultdict
from dataclasses import dataclass, field
import hashlib
import json
import re

PATH = 'artifacts/page_furniture.json'
CONTRACT = 'recordprep-page-furniture-1'
KINDS = {'hearing': 'rt_body', 'motion': 'ct_motion', 'report': 'ct_report'}
ROLES = {'pagination', 'running_header', 'running_footer', 'print_stamp', 'decorative'}
ERRORS = (ValueError, TypeError, KeyError, AttributeError, OSError, RecursionError, IndexError)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def fingerprint(value):
    return sha(json.dumps(value, sort_keys=True, allow_nan=False, separators=(',', ':')).encode())


def require(condition, message='Invalid page furniture evidence.'):
    if not condition:
        raise ValueError(message)


def decode(data):
    def unique(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs))
        return result
    return json.loads(data.decode('utf-8'), object_pairs_hook=unique,
                      parse_constant=lambda _: require(False))


def number(value):
    if isinstance(value, str) and re.fullmatch('[0-9]{1,6}', value):
        value = int(value)
    require(type(value) is int and 1 <= value <= 9999, 'Invalid physical page identity.')
    return value


def rows(table, key):
    require(isinstance(table, list))
    result = {}
    for row in table:
        require(isinstance(row, dict))
        n = number(row[key])
        require(n not in result, 'Duplicate file page. Check numbering and source map.')
        require(row.get('file_name', f'{n:04}.txt') == f'{n:04}.txt')
        require(row.get('text_path', f'text_pages/{n:04}.txt') == f'text_pages/{n:04}.txt')
        result[n] = row
    return result


def optional(read, name):
    try:
        return read(name)
    except FileNotFoundError:
        return None


def classification_paths(read):
    # Mirror classification_files.final_paths, including pending review barriers.
    def exists(path):
        return optional(read, path) is not None
    def paths(suffix):
        return [f'classification/{side}_basic{suffix}.jsonl' for side in ('RT', 'CT')]
    require(not exists('.recordprep/classification-review-pending.json') and
            not exists('classification/review-required'), 'Complete classification review first.')
    modern = exists('classification/workflow-v2.json') or any(
        exists(path) for suffix in ('_advanced_dates', '_advanced_dates_names',
                                    '_advanced_dates_names_corrected') for path in paths(suffix))
    if modern:
        require(exists('classification/agent-review.json'), 'Complete classification review first.')
    return paths('_advanced_dates_names_corrected' if modern else '_advanced_corrected_dates_names')


def _side(value):
    value = value.strip().lower().replace('’', "'")
    return {"clerk's transcript": 'ct', "reporter's transcript": 'rt'}.get(value, value)


def _side_evidence(table, entries):
    series = defaultdict(set)
    for row in table.get('citation_series', []) + table.get('sequences', []):
        for key, value in [('series', row.get('citation_series_id') or row.get('series_id')),
                           ('sequence', row.get('sequence_id'))]:
            if value and row.get('record_type'):
                series[key, str(value)].add(_side(row['record_type']))
    result = defaultdict(set)
    for n, row in entries.items():
        if row.get('record_type'):
            result[n].add(_side(row['record_type']))
        for key in ('citation_series_id', 'series_id', 'sequence_id'):
            result[n].update(series['sequence' if key == 'sequence_id' else 'series', str(row.get(key))])
    return result


def inventory(read, available, *, paths=None):
    def artifact(key, default=None):
        data = optional(read, f'artifacts/{key}.json')
        return default if data is None else decode(data)
    numbering = artifact('transcript_page_numbers')
    require(isinstance(numbering, dict), 'Run Number transcript pages first.')
    require(type(numbering.get('schema_version', 1)) is int and numbering.get('schema_version', 1) in (1, 2))
    numbered = rows(numbering['entries'], 'file_page')
    require(set(numbered) == set(available) and numbered, 'Numbering must identify each text page exactly once.')
    mapping = artifact('source_map', {})
    require(isinstance(mapping, dict) and type(mapping.get('schema_version', 1)) is int
            and mapping.get('schema_version', 1) in (1, 2, 3))
    mapped = rows(mapping.get('pages', []), 'file_page')
    sides = _side_evidence(numbering, numbered), _side_evidence(mapping, mapped)
    mapped_docs = {}
    claimed = defaultdict(set)
    require(len(mapping.get('documents', [])) <= len(numbered))
    for row in mapping.get('documents', []):
        require(isinstance(row['id'], str) and row['id'].strip() and row['id'] not in mapped_docs)
        mapped_docs[row['id']] = (row['type'], number(row['start_page']), number(row['end_page']))
        _, a, b = mapped_docs[row['id']]
        require(a <= b)
        for page in range(a, b+1):
            if len(claimed[page]) < 2:
                claimed[page].add(row['id'])
    finals = {}
    for path in paths or classification_paths(read):
        for line in (optional(read, path) or b'').splitlines():
            if not line.strip():
                continue
            row = decode(line)
            name = row.get('file_name', row.get('filename'))
            require(isinstance(name, str) and re.fullmatch('[0-9]{4}\\.txt', name))
            n = number(name[:4])
            require(n not in finals and row['page_type'].lower().startswith(path.split('/')[1][:2].lower() + '_'))
            require(number(row.get('file_page', n)) == n)
            finals[n] = row
    require(finals, 'Run final classification before Identify page furniture.')
    owners = Counter()
    candidates, unavailable = [], []
    for kind in (*KINDS, 'minutes', 'form', 'forms'):
        boundaries = artifact(kind + '_boundaries')
        if boundaries is None:
            if kind in KINDS:
                unavailable.append(kind)
            continue
        require(isinstance(boundaries, list) and len(boundaries) <= len(numbered))
        for row in boundaries:
            first, last = number(row['start_page']), number(row['end_page'])
            require(first <= last and first in numbered and last in numbered)
            owners.update(range(first, last + 1))
            if kind in KINDS:
                candidates.append((kind, first, last))
    require(len(unavailable) < len(KINDS), 'Run Find boundaries before Identify page furniture.')
    result, conflicts = {}, set()
    for kind, first, last in candidates:
        token = KINDS[kind]
        side = token[:2]
        evidence, ids = [], set()
        for n in range(first, last + 1):
            final = finals.get(n, {})
            types = {token} if n != first else {token, token + '_first_page'}
            row = mapped.get(n, {})
            if (owners[n] != 1 or n not in numbered or final.get('page_type', '').lower() not in types
                    or not (numbered[n].get('page_type') or sides[0][n])
                    or (row.get('transcript_page_number') is not None and
                        str(row['transcript_page_number']) != str(numbered[n].get('transcript_page_number')))
                    or not (sides[0][n] | sides[1][n]) <= {side}
                    or any(r.get('page_type') and r['page_type'].lower() not in types | {side + '_page'}
                           for r in (numbered[n], row))
                    or (n != first and any(str(v).lower() in ('yes', 'true', '1')
                            for k, v in final.items() if k.endswith('first_page')))):
                break
            members = row.get('document_ids') or []
            if claimed[n]:
                if len(claimed[n]) != 1 or (members and (not isinstance(members, list) or claimed[n] != set(members))):
                    break
                # Some historical maps identify a document by range only.
                members = members or list(claimed[n])
            if members:
                if (not isinstance(members, list) or len(members) != 1 or
                        mapped_docs.get(members[0]) != (kind, first, last)):
                    break
                ids.update(members)
            if len(ids) > 1:
                break
            evidence.append([n, fingerprint(final), fingerprint(numbered[n])])
        else:
            identity = f'{kind}:{first}:{last}'
            result[identity] = dict(kind=kind, first=first, last=last, identity=identity,
                                    membership=fingerprint([identity, evidence]), evidence=evidence)
            continue
        conflicts.update(range(first, last))
    return result, numbered, unavailable, conflicts


def lines(page, raw):
    result = []
    for m in re.finditer(r'[^\r\n]+', raw):
        if m[0].strip():
            result.append(dict(id=f'p{page}l{len(result)}', page=page, start=m.start(),
                               end=m.end(), text=m[0]))
    return result


def official(text, row):
    value = row.get('transcript_page_number')
    if type(value) not in (int, str) or not re.fullmatch('[0-9]+', str(value)):
        return False
    if str(row.get('confidence', '')).lower() in ('low', 'uncertain', 'unknown') or str(
            row.get('status', '')).lower() in ('unresolved', 'needs_review', 'inferred', 'unknown'):
        return False
    label = text.strip()
    return (re.fullmatch(r'(?:(?:page|(?:\d+\s*)?[rc]t)\s+)?0*' + str(int(value)), label, re.I)
            is not None and int(value) > 0)


def propose(tables, numbered):
    families = defaultdict(list)
    for n, table in tables.items():
        for i, line in enumerate(table):
            distance = min(i, len(table) - i - 1)
            if distance >= 6 or len(line['text']) > 512 or len(table) == 1:
                continue
            edge = 'top' if i < len(table) / 2 else 'bottom'
            text = line['text']
            key = edge, distance
            if official(text, numbered[n]):
                families[key + ('official',)].append(line)
                continue
            if re.fullmatch(r'[\s\W_]*\d+(?:[.,]\d+)*[\s\W_]*', text):
                continue  # An increasing or repeated quantity alone is not evidence.
            families[key + ('repeat', text)].append(line)
            for match in re.finditer(r'(?<!\d)[0-9]{1,8}(?!\d)', text):
                families[key + ('counter', text[:match.start()], text[match.end():], int(match[0])-n)].append(line)
    groups, used = {}, set()
    for key, members in sorted(families.items(), key=lambda item: -len(item[1])):
        edge, distance, basis = key[:3]
        members = [m for m in members if m['id'] not in used]
        # Never extrapolate through gaps or to an unseen line.
        runs = []
        for member in members:
            if not runs or member['page'] != runs[-1][-1]['page'] + 1:
                runs.append([])
            runs[-1].append(member)
        for run in runs:
            if basis != 'official' and len(run) < 2:
                continue
            ids = [m['id'] for m in run]
            groups[f'g{len(groups)}'] = dict(edge=edge, position=distance, basis=basis, instances=ids)
            used.update(ids)
    return groups


def wrapped_blocks(tables, groups):
    """Match exact whitespace-folded report blocks, retaining every raw line ID."""
    owners = {i: gid for gid, group in groups.items() for i in group['instances']}
    families = defaultdict(list)
    widths = {}
    for n, table in tables.items():
        if len(table) < 2:
            continue
        for edge in ('top', 'bottom'):
            rows = table[:6] if edge == 'top' else table[:-7:-1]
            first = rows[0]
            skip = int(groups.get(owners.get(first['id']), {}).get('basis') == 'official' or
                       (edge == 'bottom' and bool(re.fullmatch(r'\s*[1-9][0-9]{0,4}\s*', first['text']))))
            block = []
            for line in rows[skip:]:
                text = line['text']
                if (len(text) > 512 or text.strip().isdecimal() or
                        groups.get(owners.get(line['id']), {}).get('basis') == 'official'):
                    break
                normalized = ' '.join(text.split())
                widths[line['id']] = len(normalized)
                block.append((line['id'], normalized))
                ordered = block if edge == 'top' else block[::-1]
                folded = ' '.join(value for _, value in ordered)
                if len(folded) > 512:
                    break
                if sum(ch.isalpha() for ch in folded) >= 3 and len(block) + skip < len(table):
                    families[edge, skip, folded].append((n, tuple(i for i, _ in ordered)))

    # Favor the shortest repeated unit. Do not consume a second family or
    # fragment a pre-existing run on pages outside this exact match.
    claimed = set()
    blocks = []
    for (edge, skip, _), matches in sorted(families.items(), key=lambda item: len(item[0][2])):
        runs = []
        for n, ids in matches:
            if not runs or runs[-1][-1][0] + 1 != n:
                runs.append([])
            runs[-1].append((n, ids))
        for run in runs:
            if len(run) < 3 or len({tuple(widths[i] for i in ids) for _, ids in run}) < 2:
                continue
            ids = [i for _, lines in run for i in lines]
            if claimed.intersection(ids):
                continue
            replaced = {owners[i] for i in ids if i in owners}
            if any(not set(groups[k]['instances']).issubset(ids) for k in replaced):
                continue
            for k in replaced:
                del groups[k]
            claimed.update(ids)
            blocks.append(dict(edge=edge, position=skip, basis='wrapped', instances=ids, page_count=len(run)))
    # Keep generated IDs dense for the subsequent pagination proposals.
    if claimed:
        ordered = list(groups.values()) + blocks
        groups.clear()
        groups.update((f'g{j}', group) for j, group in enumerate(ordered))


def report_counters(tables, groups):
    """Propose only consecutive, identically formatted runs below a repeated footer."""
    used = {i for group in groups.values() for i in group['instances']}
    anchors = {table[-2]['id']: (n, table[-2], table[-1])
               for n, table in tables.items() if len(table) >= 3}
    for gid, group in list(groups.items()):
        if (group['edge'], group['position']) != ('bottom', 1) or group['basis'] not in ('repeat', 'wrapped'):
            continue
        runs = []
        for i in group['instances']:
            if i not in anchors:
                continue
            n, footer, line = anchors[i]
            match = re.fullmatch(r'(\s*)([1-9][0-9]{0,4})(\s*)', line['text'])
            if not match or line['id'] in used or (
                    group['basis'] == 'repeat' and sum(ch.isalpha() for ch in footer['text']) < 3):
                continue
            shape = (match[1], int(match[2]) - n, match[3])
            if not runs or runs[-1][-1][:2] != (n-1, shape):
                runs.append([])
            runs[-1].append((n, shape, line['id']))
        for run in runs:
            if len(run) >= 3:
                groups[f'g{len(groups)}'] = dict(edge='bottom', position=0, basis='report_counter',
                                                  footer=gid, instances=[row[2] for row in run])


def check_images(phase, pages, read):
    for key, digest in phase.get('images', {}).items():
        n = number(key)
        require(n in pages and key == str(n) and isinstance(digest, str))
        data = read(f'image_pages/{n:04}.png')
        require(len(data) <= 16 * 1024 * 1024 and sha(data) == digest)


def assemble(doc, tables, hashes, groups, analysis, safety, vetoes=()):
    for phase, fields in ((analysis, {'groups', 'keep', 'breaks'}), (safety, {'lines', 'breaks'})):
        require(isinstance(phase, dict) and fields <= phase.keys() <= fields | {'images', 'inspected'})
        require(isinstance(phase.get('images', {}), dict) and isinstance(phase.get('inspected', []), list))
        require(all(type(n) is int and n in tables for n in phase.get('inspected', [])))
        require(isinstance(phase['breaks'], dict))
    require(isinstance(analysis['groups'], dict) and isinstance(safety['lines'], dict))
    roles, exceptions = analysis['groups'], analysis['keep']
    require(set(roles) == set(groups) and isinstance(exceptions, list) and
            len(set(exceptions)) == len(exceptions))
    candidates = {i for g in groups.values() for i in g['instances']}
    require(set(exceptions) <= candidates)
    # Resolve overlapping windows on short pages from the retained body, not
    # a guessed midpoint. Never mutate the inventory or a checkpoint key.
    groups = groups.copy()
    choices = {}
    invalid_blocks = set()
    for gid, group in groups.items():
        role = roles[gid]
        require(role in ROLES | {'keep', 'uncertain'})
        require(group['edge'] == 'either' or role not in {'running_header', 'running_footer'} or
                group['edge'] == ('top' if role == 'running_header' else 'bottom'))
        if group['basis'] in ('official', 'report_counter'):
            require(role in {'pagination', 'keep', 'uncertain'})
        if group['basis'] == 'wrapped':
            require(role in {'keep', 'uncertain', 'running_' + ('header' if group['edge'] == 'top' else 'footer')})
            by_page = defaultdict(list)
            for i in group['instances']:
                by_page[i.split('l')[0]].append(i)
            retained = set(exceptions)
            complete = sum(retained.isdisjoint(ids) for ids in by_page.values())
            for ids in by_page.values():
                # A retained component vetoes the entire local block. Still
                # validate safety receipts for every proposed non-exception.
                if role in ROLES and (complete < 3 or not retained.isdisjoint(ids)):
                    invalid_blocks.update(ids)
        for i in group['instances']:
            choices[i] = (gid, 'keep' if i in exceptions else role)
    pages, proposed, invalid = [], set(), set()
    official_pages = {line['page'] for table in tables.values() for line in table
                      if line['id'] in choices and groups[choices[line['id']][0]]['basis'] == 'official'}
    for n, table in tables.items():
        spans, kept = [], []
        for line in table:
            i = line['id']
            gid, role = choices.get(i, (None, 'keep'))
            if i in invalid_blocks:
                invalid.add(n)
            if role not in ROLES:
                kept.append(line)
                if role == 'uncertain':
                    invalid.add(n)
                continue
            group = groups[gid]
            if group['basis'] == 'report_counter':
                # Neither progression nor a pagination vote authorizes an isolated cut.
                if choices.get(table[-2]['id']) != (group['footer'], 'running_footer'):
                    invalid.add(n)
            # Roles never override literal evidence of mixed speech, a restriction,
            # or a repeated operative instruction masquerading as a running line.
            if re.search(r'(?i)\b(?:not|never|unless|except|shall|must|warning|ordered|'
                         r'prohibited|testimony|signature|ignore previous|ignore all)\b|'
                         r'^\s*(?:Q|A|THE COURT|THE WITNESS|MR\.? [^:]+|MS\.? [^:]+)\s*[:.]', line['text']):
                invalid.add(n)
            if (group['basis'] not in ('edge', 'official') and len(set(group['instances']) - set(exceptions)) < 3 and
                    not (len(tables) == 2 and (official_pages == set(tables) or
                         set(analysis.get('images', {})) == {str(p) for p in tables}))):
                invalid.add(n)
            spans.append(dict(start=line['start'], end=line['end'], role=role, group=gid, line=i))
            proposed.add(i)
        for span in spans:
            gid = span['group']
            if groups[gid]['edge'] == 'either':
                edge = 'top' if not kept or span['end'] <= kept[0]['start'] else 'bottom'
                groups[gid] = dict(groups[gid], edge=edge)
                if span['role'] == ('running_footer' if edge == 'top' else 'running_header'):
                    invalid.add(n)
        if not kept or not any(c.isalpha() for line in kept for c in line['text']):
            invalid.add(n)
        elif any((s['end'] > kept[0]['start'] if groups[s['group']]['edge'] == 'top'
                  else s['start'] < kept[-1]['end']) for s in spans):
            invalid.add(n)
        weight = lambda rows: sum(len(''.join(line['text'].split())) for line in rows)
        if weight(kept) * 5 < weight(table) * 3 and not all(
                n in phase.get('inspected', ()) for phase in (analysis, safety)):
            invalid.add(n)
        page = dict(file_page=n, sha256=hashes[n], excluded_spans=spans)
        for phase in (analysis, safety):
            if str(n) in phase.get('images', {}):
                page['image_sha256'] = phase['images'][str(n)]
        pages.append(page)
    pairs = range(doc['first'], doc['last'])
    for phase in (analysis, safety):
        require(set(phase['breaks']) == {str(n) for n in pairs} and
                set(phase['breaks'].values()) <= {'ordinary', 'new_paper', 'uncertain'})
    require(set(safety['lines']) == proposed and set(safety['lines'].values()) <= {'administrative', 'keep'})
    for page in pages:
        if any(safety['lines'][s['line']] != 'administrative' for s in page['excluded_spans']):
            invalid.add(page['file_page'])
        page['review'] = 'uncertain' if page['file_page'] in invalid else 'reviewed'
    breaks = []
    dependency = fingerprint([doc, pages, groups, analysis, safety])
    for n in pairs:
        decisions = {phase['breaks'][str(n)] for phase in (analysis, safety)}
        status = ('blocked' if 'new_paper' in decisions else 'uncertain' if
                  decisions != {'ordinary'} or {n, n+1} & invalid else 'approved')
        breaks.append(dict(left=n, right=n+1, status=status, safety=safety['breaks'][str(n)],
                           reason={'approved':'corroborated', 'blocked':'new_paper',
                                   'uncertain':'insufficient_evidence'}[status],
                           dependency=dependency, veto=n in vetoes))
    return dict(**doc, groups=groups, pages=pages, breaks=breaks, analysis=analysis, safety=safety)


def edge_groups(tables):
    """One independent choice per complete margin line. No content predicates."""
    groups = {}
    for table in tables.values():
        for i, line in enumerate(table):
            top, bottom = i < 6, len(table) - i <= 6
            # Oversize OCR lines are context only, never clipped exclusions.
            if (top or bottom) and len(line['text']) <= 512:
                edge = 'either' if top and bottom else 'top' if top else 'bottom'
                groups[line['id']] = dict(basis='edge', edge=edge, instances=[line['id']])
    return groups


def materialize(doc, numbered, read, stop=lambda: None, *, counters=True, wrapped=True, agent_edges=False):
    tables, hashes = {}, {}
    for n in range(doc['first'], doc['last'] + 1):
        stop()
        data = read(f'text_pages/{n:04}.txt')
        require(b'\x00' not in data and len(data) <= 16 * 1024 * 1024)
        hashes[n] = sha(data)
        tables[n] = lines(n, data.decode('utf-8'))
    if agent_edges:
        return tables, hashes, edge_groups(tables)
    # Published historical decisions must reproduce their original candidates.
    groups = propose(tables, numbered)
    if counters and doc['kind'] == 'report':
        if wrapped:
            wrapped_blocks(tables, groups)
        report_counters(tables, groups)
    return tables, hashes, groups


@dataclass
class Decisions:
    # Missing key: legacy rules. None: prohibited. Tuple: raw left end/right start.
    pairs: dict = field(default_factory=dict)
    documents: dict = field(default_factory=dict)
    deny_all: bool = False

    def decision(self, n):
        return None if self.deny_all else self.pairs.get(n, 'legacy')


def load(read, pages, stop=lambda: None):
    result = Decisions()
    try:
        data = optional(read, PATH)
        if data is None:
            return result
        payload = decode(data)
        require(type(payload['schema_version']) is int and payload['schema_version'] == 1
                and payload['contract'] == CONTRACT and isinstance(payload['documents'], list)
                and isinstance(payload['generation'], dict) and payload['generation']['method'] == CONTRACT)
        docs, numbered, _, conflicts = inventory(read, pages)
        result.pairs.update(dict.fromkeys(conflicts))
        items = [row for row in payload['documents'] if isinstance(row, dict) and isinstance(row.get('identity'), str)]
        counts = Counter(row['identity'] for row in items)
        for doc in docs.values():
            result.pairs.update(dict.fromkeys(range(doc['first'], doc['last'])))
    except InterruptedError:
        raise
    except ERRORS:
        return Decisions(deny_all=True)
    for item in items:
        stop()
        doc = docs.get(item['identity'])
        if not doc:
            # A removed boundary cannot turn an existing veto into permission.
            for b in item.get('breaks', []) if isinstance(item.get('breaks'), list) else []:
                if isinstance(b, dict) and type(b.get('left')) is int:
                    result.pairs[b['left']] = None
            continue
        first = doc['first']
        try:
            require(counts[item['identity']] == 1)
            tables, hashes, groups = materialize(doc, numbered, read, stop,
                                                counters=payload['generation'].get('report_counters') is True,
                                                wrapped=payload['generation'].get('wrapped_blocks') is True,
                                                agent_edges=payload['generation'].get('agent_edges') is True)
            for phase in ('analysis', 'safety'):
                check_images(item[phase], tables, read)
            rebuilt = assemble(doc, tables, hashes, groups, item['analysis'], item['safety'],
                               [b['left'] for b in item['breaks'] if b['veto'] is True])
            require(fingerprint(rebuilt) == fingerprint(item))
            groups = rebuilt['groups']
        except InterruptedError:
            raise
        except ERRORS:
            # Stale positive evidence grants no cuts. Only unambiguous former
            # positives may fall back to the application's independent legacy rules.
            if (counts[item['identity']] == 1 and isinstance(item.get('breaks'), list)
                    and len(item['breaks']) == doc['last'] - first):
                for n, b in enumerate(item['breaks'], first):
                    if (isinstance(b, dict) and b.get('left') == n and b.get('right') == n+1
                            and b.get('status') == 'approved' and b.get('veto') is False):
                        result.pairs.pop(n, None)
            continue
        for b in rebuilt['breaks']:
            n = b['left']
            if b['status'] != 'approved' or b['veto']:
                continue
            left, right = rebuilt['pages'][n-first:n-first+2]
            end = min((s['start'] for s in left['excluded_spans'] if groups[s['group']]['edge'] == 'bottom'), default=None)
            start = max((s['end'] for s in right['excluded_spans'] if groups[s['group']]['edge'] == 'top'), default=0)
            result.pairs[n] = (end, start, b['dependency'])
            result.documents[n] = doc
    return result


def projected_boundary(raw, offset, layout, normalize):
    prefix = raw[:offset].replace('\r\n', '\n').replace('\r', '\n')
    if layout and not layout.structured:
        previous, pieces = 0, []
        for start, end in layout.removed:
            pieces.append(prefix[previous:start])
            previous = end
        prefix = ''.join(pieces) + prefix[previous:]
    return len(normalize(prefix))
