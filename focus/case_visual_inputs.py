"""Read a complete, path-free visual packet. No GTK or research dependencies."""
from contextlib import contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat

from .summary_availability import FAMILIES, classify_summary, filename_source, precedence


class Unsafe(ValueError):
    pass


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise Unsafe('Ambiguous JSON keys.')
    return result


def stamp(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


@contextmanager
def directory(name, parent=None):
    fd = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY, dir_fd=parent)
    try:
        if os.fstat(fd).st_uid != os.getuid():
            raise Unsafe('Check directory ownership.')
        yield fd
    finally:
        os.close(fd)


def read_file(parent, name, limit, *, optional=False):
    if Path(name).name != name:
        raise Unsafe('Expected a direct child.')
    try:
        before = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        if optional:
            return None
        raise
    if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_uid != os.getuid()
            or before.st_size > limit):
        raise Unsafe('Check file ownership, links and size.')
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, 'rb') as stream:
        if stamp(before) != stamp(os.fstat(fd)):
            raise Unsafe('File changed.')
        data = stream.read(limit + 1)
        if len(data) != before.st_size or stamp(before) != stamp(os.fstat(fd)):
            raise Unsafe('File changed.')
        return data


@dataclass(frozen=True)
class Snapshot:
    identity: tuple
    items: tuple[tuple[str, str, bytes], ...]
    signature: tuple
    fingerprint: str = field(init=False)

    def __post_init__(self):
        rows = [(kind, status, sha256(data).hexdigest()) for kind, status, data in self.items]
        digest = sha256(json.dumps(['focus-summary-v1', rows]).encode()).hexdigest()
        object.__setattr__(self, 'fingerprint', digest)

    @property
    def coverage(self):
        return {kind: status for kind, status, _ in self.items}

    @property
    def usable(self):
        return 'available' in self.coverage.values()

    def packet(self):
        if not self.usable:
            raise Unsafe('No completed summaries.')
        return json.dumps([dict(kind=k, status=s, text=b.decode() if s == 'available' else '')
                           for k, s, b in self.items], ensure_ascii=False).encode()


# A family keyword somewhere in a filename is sufficient for the old local reader,
# but is NOT authorization to upload that file.
_FINAL = re.compile(r'(?:(?:summarized_|summary_)(?:hearings?|reports?|minutes?|motions?)(?:_.*)?|'
                    r'(?:hearings?|reports?|minutes?|motions?)(?:_(?:sum|summary|organized|consolidated)(?:_.*)?)?)'
                    r'\.(?:txt|md)', re.I)
_EXCLUDE = {'facts', 'fact', 'digest', 'digests', 'bookmarks', 'bookmark', 'edition', 'editions',
            'topics', 'topic', 'notes', 'meta', 'pages', 'sidecar'}


def family(name):
    if not _FINAL.fullmatch(name) or _EXCLUDE.intersection(re.split('[^a-z0-9]', name.casefold())):
        return None
    return filename_source(Path(name))


def _select(fd, root, names, files, case_name, kind):
    candidates = {}
    for name in names:
        if family(name) == kind:
            if 'conflicted copy' in name.casefold():
                raise Unsafe('Resolve competing summary copies.')
            candidates[name] = precedence(name.casefold())
    for key in FAMILIES[kind][0]:
        raw = files.get(key)
        if raw in (None, ''):
            continue
        if not isinstance(raw, str):
            raise Unsafe('Invalid summary path.')
        path = Path(raw)
        if not path.is_absolute():
            path = root / path
        if path.parent != root / 'summaries' or family(path.name) != kind:
            raise Unsafe('Check manifest summary paths and names.')
        if path.name not in names:
            if key.startswith('summarized_') and candidates:
                raise Unsafe('Manifest final missing; check legacy copies.')
            continue
        candidates[path.name] = 0 if key.startswith('summarized_') else precedence(key)
    for tier in sorted(set(candidates.values())):
        selected = None
        for name, rank in candidates.items():
            if tier != rank:
                continue
            data = read_file(fd, name, 8 << 20)
            meta = read_file(fd, Path(name).with_suffix('.meta.json').name, 16 << 20, optional=True)
            result = classify_summary(Path(name), kind, case_name, data, data.decode(),
                                      None if meta is None else lambda: meta)
            if result.status != 'intermediate':
                if selected is not None:
                    raise Unsafe('Multiple competing finals; check the manifest.')
                selected = (kind, result.status, data)
            elif tier == 0:
                raise Unsafe('Manifest points to an intermediate.')
        if selected:
            return selected
    return kind, 'missing', b''


def _signature(base, fd, names):
    def sig(parent, name):
        try:
            return stamp(os.stat(name, dir_fd=parent, follow_symlinks=False))
        except FileNotFoundError:
            return None
    return (sig(base, 'manifest.json'), sig(base, 'case_name.txt'), sig(base, 'summaries'),
            tuple((n, sig(fd, n)) for n in sorted(names) if family(n) or n.endswith('.meta.json')))


def snapshot(root: Path, cached=None) -> Snapshot:
    if root.resolve(strict=True) != root:
        raise Unsafe('Use the real bundle directory.')
    with directory(root) as base:
        identity = (root, *stamp(os.fstat(base))[:2])
        try:
            os.stat('summaries', dir_fd=base, follow_symlinks=False)
        except FileNotFoundError:
            return Snapshot(identity, tuple((k, 'missing', b'') for k in FAMILIES), ())
        with directory('summaries', base) as fd:
            names = set(os.listdir(fd))
            if len(names) > 4096 or sum(bool(family(n)) for n in names) > 64:
                raise Unsafe('Too many summary directory entries.')
            before = _signature(base, fd, names)
            if before[2] != stamp(os.fstat(fd)):
                raise Unsafe('Summary directory changed.')
            if cached and (identity, before) == (cached.identity, cached.signature):
                return cached
            raw = read_file(base, 'manifest.json', 8 << 20, optional=True)
            manifest = {} if raw is None else json.loads(raw.decode(), object_pairs_hook=unique_object)
            if not isinstance(manifest, dict) or not isinstance(manifest.get('files', {}), dict):
                raise Unsafe('Check manifest format.')
            case = (read_file(base, 'case_name.txt', 16384, optional=True) or b'').decode().replace('_', ' ').strip()
            items = tuple(_select(fd, root, names, manifest.get('files', {}), case, k) for k in FAMILIES)
            if (before != _signature(base, fd, os.listdir(fd)) or not os.path.samestat(root.lstat(), os.fstat(base))):
                raise Unsafe('Summaries changed; reopen the overview.')
            return Snapshot(identity, items, before)
