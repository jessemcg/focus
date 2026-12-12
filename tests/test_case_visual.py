"""No real records, models or profile files."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from focus.case_visual_inputs import Unsafe, snapshot
from focus import case_visual_store as store, case_visual_run as run
from focus.visual_viewer import Viewer, decode_frame, viewer_ready, RESOURCES
from focus.research_runtime import ResearchPin
from test_research_runtime import case

MODEL = dict(provider='fiction', model='fixture', effort='off')
FAQ = 'root = Faq([FaqItem("Issue?","Disputed.")],false)'


def bundle(root):
    folder = root / 'summaries'
    folder.mkdir()
    path = folder / 'reports_sum.md'
    path.write_text('The applicant requested relief.')
    return path


def test_coverage_and_precedence(tmp_path):
    folder = bundle(tmp_path).parent
    (folder / 'reports_sum_organized.txt').write_text('Organized')
    assert snapshot(tmp_path).items[1][-1] == b'Organized'
    (folder / 'motions_sum_old.txt').write_text('Stale')
    (folder / 'motions_sum_case.txt').write_text('# Motions Summary\nFictional Case')
    (tmp_path / 'case_name.txt').write_text('Fictional_Case')
    (folder / 'hearings_digests_case.md').write_text('Digest')
    (folder / 'hearings_sum_facts.txt').write_text('Facts')
    (folder / 'hearings_sum_fake.md').write_text('<!-- recordprep-topic-notes abc -->')
    (folder / 'reports_sum.md').with_suffix('.meta.json').write_text(json.dumps(dict(
        artifact='recordprep-summary-final-meta', schema_version=5, kind='reports', item_ids=[],
        final_text_sha256='0'*64)))
    manifest = tmp_path / 'manifest.json'
    files = dict(summarized_reports='summaries/reports_sum.md', summarized_motions='summaries/motions_sum_case.txt')
    manifest.write_text(json.dumps(dict(files=files)))
    first = snapshot(tmp_path)
    assert first.coverage == dict(hearing='missing', reports='available', motions='empty', minutes='missing')
    assert snapshot(tmp_path, first) is first
    assert json.loads(first.packet())[1]['text'].startswith('The applicant')
    assert b'Stale' not in first.packet() and b'Fictional' not in first.packet()
    manifest.write_text(json.dumps(dict(files=files, unrelated=True)))
    moved = tmp_path.with_name('relocated')
    shutil.copytree(tmp_path, moved)
    assert snapshot(moved).fingerprint == snapshot(tmp_path).fingerprint == first.fingerprint
    assert snapshot(moved).identity != first.identity
    (folder / 'minutes_sum.txt').write_text('Minutes Summary')
    assert snapshot(tmp_path).fingerprint != first.fingerprint
    (folder / 'minutes_sum.txt').unlink()
    assert snapshot(tmp_path).fingerprint == first.fingerprint
    (folder / 'reports_sum.md').write_text('A different request.')
    assert snapshot(tmp_path).fingerprint != first.fingerprint


@pytest.mark.parametrize('problem', ['manifest', 'symlink', 'directory', 'hardlink', 'sidecar', 'fifo',
                                     'duplicate', 'utf8', 'traversal', 'redirect', 'other', 'corrupt'])
def test_unsafe(tmp_path, problem):
    path = bundle(tmp_path)
    manifest = tmp_path / 'manifest.json'
    another = path.with_name('reports_sum_second.txt')
    if problem == 'manifest':
        manifest.symlink_to(path)
    elif problem == 'directory':
        path.parent.rename(tmp_path / 'different')
        path.parent.symlink_to(tmp_path / 'different')
    elif problem == 'sidecar':
        path.with_suffix('.meta.json').symlink_to(path)
    elif problem == 'hardlink':
        os.link(path, tmp_path / 'copy')
    elif problem == 'duplicate':
        another.write_text('Competing copy')
    elif problem == 'utf8':
        path.write_bytes(b'\xff')
    elif problem == 'fifo':
        os.mkfifo(another)
    elif problem == 'symlink':
        another.symlink_to(path)
    elif problem == 'corrupt':
        manifest.write_text('{')
    else:
        raw = {'traversal': 'summaries/../summaries/reports_sum.md', 'redirect': 'text_pages/0001.txt',
               'other': 'summaries/reports_private.txt'}[problem]
        manifest.write_text(json.dumps(dict(files=dict(summarized_reports=raw))))
    with pytest.raises((OSError, ValueError)):
        snapshot(tmp_path)


def test_atomic_save_and_research_independence(tmp_path, monkeypatch):
    root = case(tmp_path / 'case')
    path = bundle(root)
    overview = root / 'artifacts/case_overview.md'
    overview.write_bytes((Path(__file__).parent / 'fixtures/case_overview_v1.md').read_bytes())
    pin = ResearchPin.capture(root)
    inputs = snapshot(root)
    artifact = store.make_artifact(inputs, FAQ, MODEL)
    assert not store.load(root).revision and not (root / '.focus').exists()
    saved = store.publish(root, inputs, None, artifact, lambda: True)
    file = root / '.focus' / store.NAME
    assert file.stat().st_mode & 0o777 == 0o600 and file.parent.stat().st_mode & 0o777 == 0o700
    pin.assert_current(root)
    file.chmod(0o666)
    file.parent.chmod(0o777)
    assert store.load(root).artifact == artifact
    saved = store.publish(root, inputs, store.load(root).revision, artifact, lambda: True)
    pin.assert_current(root)
    before = file.read_bytes()
    for revision, allowed in [(None, True), (saved.revision, False)]:
        with pytest.raises(Unsafe):
            store.publish(root, inputs, revision, artifact, lambda: allowed)
    with monkeypatch.context() as patch:
        patch.setattr(os, 'replace', lambda *a, **kw: (_ for _ in ()).throw(InterruptedError()))
        with pytest.raises(InterruptedError):
            store.publish(root, inputs, saved.revision, artifact, lambda: True)
    path.write_text('Changed summary')
    with pytest.raises(Unsafe):
        store.publish(root, inputs, saved.revision, artifact, lambda: True)
    assert file.read_bytes() == before and list(file.parent.iterdir()) == [file]
    pin.assert_current(root)
    overview.write_bytes(overview.read_bytes() + b'\nNew finding.\n')
    from focus.research_runtime import ProfileError
    with pytest.raises(ProfileError):
        pin.assert_current(root)


def test_store_corruption_and_conflicts(tmp_path):
    bundle(tmp_path)
    inputs = snapshot(tmp_path)
    artifact = store.make_artifact(inputs, FAQ, MODEL)
    folder = tmp_path / '.focus'
    folder.mkdir()
    file = folder / store.NAME
    file.write_text(json.dumps(dict(artifact, checksum='damaged')))
    damaged = store.load(tmp_path)
    assert damaged.damaged and not damaged.artifact
    saved = store.publish(tmp_path, inputs, damaged.revision, artifact, lambda: True)
    conflict = file.with_name("case-overview.visual (conflicted copy).json")
    conflict.write_text('{}')
    with pytest.raises(Unsafe):
        store.publish(tmp_path, inputs, saved.revision, artifact, lambda: True)
    conflict.unlink()
    file.write_text(json.dumps(dict(artifact, schema=2)))
    with pytest.raises(Unsafe):
        store.publish(tmp_path, inputs, saved.revision, artifact, lambda: True)
    assert json.loads(file.read_bytes())['schema'] == 2
    file.unlink()
    file.symlink_to(tmp_path / 'summaries/reports_sum.md')
    with pytest.raises(Unsafe):
        store.load(tmp_path)


@pytest.fixture
def viewer(tmp_path):
    node = run.node_path()
    if not node:
        pytest.skip('No Node runtime')
    v = Viewer(tmp_path, node, lambda: True)
    try:
        yield v
    finally:
        v.close()


def test_complex_and_interactions(viewer):
    rows = [[f'Issue {i}', 'Requested', 'Contested', 'Hearing', 'Pending', 'Review'] for i in range(12)]
    source = ['root = Stack([tabs])', 'tabs = Tabs([a,b])', 'a = TabItem("Events",[m,t,q])',
              'b = TabItem("Issues",[c,d,e])', 'm = Metric("Sum","$20",null,null,[Tooltip("Sum","Why?","Disputed.")])',
              't = Table(["Item","Relief","Status","Source","Outcome","Next"],' + json.dumps(rows) + ')',
              'q = Faq([FaqItem("Result?","Unknown.")])']
    for i, group in enumerate('cde'):
        source.append(group + ' = Card([' + ','.join(f'x{n}' for n in range(i*20, i*20+20)) + '])')
    source += [f'x{i} = Text("Issue {i} remains in dispute.")' for i in range(60)]
    assert len(source) >= 65
    frame = viewer.request('load', width=30, lang=1, source='\n'.join(source))
    for kind in ['faq', 'tip', 'pan', 'tab']:
        target = next(t for t in frame.hits if t.kind == kind and t.label != 'Events')
        frame = viewer.request('activate', **{'from': frame.serial, 'target': target.id,
                                               'key': 'right' if kind == 'pan' else None})
        assert any(t.id == target.id and t.active for t in frame.hits) or kind == 'pan'
    assert len(viewer.request('resize', width=120).rows) > 60
    with pytest.raises(ValueError):
        viewer.request('activate', **{'from': 1, 'target': target.id, 'key': None})


@pytest.mark.parametrize('source', [FAQ + '\nx = Button("Send")', 'root = Stack([root])',
                                    FAQ.replace('Disputed.', '[visit](file:///tmp/)'),
                                    FAQ.replace('Disputed.', '\\u001b[7m'), 'root = Text("Static")',
                                    'root = Tabs([TabItem("A",[Text("Fine")]),TabItem("B",[Image("x")])])',
                                    FAQ + '\nroot = Text("Duplicate")'])
def test_reject(viewer, source):
    with pytest.raises(ValueError):
        viewer.request('load', width=42, lang=1, source=source)


def test_worker_network_and_frame(tmp_path):
    script = tmp_path / 'probe.mjs'
    script.write_text('import net from "node:net"; net.connect(1,"127.0.0.1").on("error",e=>console.log(e.code));')
    if not run.node_path():
        pytest.skip('No Node runtime')
    result = subprocess.check_output([sys.executable, '-ISB', RESOURCES.parent / 'visual_worker.py',
                                      run.node_path(), script], timeout=4, env={})
    assert result.strip() == b'EPERM'
    for change in [dict(rows=[[['B','\x1b']]]), dict(rows=[[['X','abc']]]), dict(id=True), dict(hits=[{}])]:
        with pytest.raises(ValueError):
            decode_frame(json.dumps(dict(v=1, id=1, width=20, rows=[[]], hits=[]) | change), 1)
    with pytest.raises(OSError):
        viewer_ready('/missing/node')
