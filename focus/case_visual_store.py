"""Single atomic visual per record layout. No saved-answer or preparation writes."""
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
from hashlib import sha256
import json
import os
import re
from uuid import uuid4

from .case_visual_inputs import FAMILIES, Unsafe, directory, read_file, snapshot, stamp, unique_object

NAME = 'case-overview.visual.json'
LIMIT = 1024 * 1024
HEADER = dict(artifact='focus-case-visual', schema=1, status='nonauthoritative',
              language='pi-openui', lang=1, renderer='0.5.0', policy=1)


@dataclass(frozen=True)
class Saved:
    revision: tuple | None = None
    artifact: dict | None = None
    damaged: bool = False


def make_artifact(inputs, source, model):
    return dict(HEADER, generated=datetime.now(timezone.utc).isoformat(), model=model,
                fingerprint=inputs.fingerprint, coverage=inputs.coverage, source=source,
                checksum=sha256(source.encode()).hexdigest())


def _validate(obj):
    if set(obj) != set(HEADER) | {'generated', 'model', 'fingerprint', 'coverage', 'source', 'checksum'}:
        raise Unsafe('Invalid fields.')
    model, coverage, source = obj['model'], obj['coverage'], obj['source']
    if (not isinstance(model, dict) or set(model) != {'provider', 'model', 'effort'}
            or not all(re.fullmatch(r'[\w.+=:@/-]{1,256}', v) and not v.startswith('/') for v in model.values())
            or not isinstance(coverage, dict) or coverage.keys() != FAMILIES.keys()
            or not set(coverage.values()) <= {'available', 'missing', 'empty'}
            or 'available' not in coverage.values() or not re.fullmatch('[a-f0-9]{64}', obj['fingerprint'])
            or not datetime.fromisoformat(obj['generated']).tzinfo
            or not isinstance(source, str) or not 0 < len(source) <= 100000
            or sha256(source.encode()).hexdigest() != obj['checksum']):
        raise Unsafe('Invalid visual metadata or checksum.')


def _inspect(fd):
    for name in os.listdir(fd):
        if name != NAME and (name.casefold().startswith('case-overview.visual') or
                             (name.casefold().startswith('case-overview') and 'conflicted copy' in name.casefold())):
            raise Unsafe('Resolve competing visual files first.')
    raw = read_file(fd, NAME, LIMIT, optional=True)
    if raw is None:
        return Saved()
    rev = (*stamp(os.stat(NAME, dir_fd=fd, follow_symlinks=False)), sha256(raw).digest())
    obj = json.loads(raw.decode(), object_pairs_hook=unique_object)
    if not isinstance(obj, dict) or any(type(obj.get(k)) is not type(v) or obj[k] != v for k, v in HEADER.items()):
        raise Unsafe('Unrecognized visual version. Preserve this file.')
    try:
        _validate(obj)
    except (TypeError, ValueError, OverflowError):
        return Saved(rev, damaged=True)
    return Saved(rev, obj)


def load(root):
    if root.resolve(strict=True) != root:
        raise Unsafe('Use a real case directory.')
    with directory(root) as base:
        try:
            os.stat('.focus', dir_fd=base, follow_symlinks=False)
        except FileNotFoundError:
            return Saved()
        with directory('.focus', base) as fd:
            return _inspect(fd)


def publish(root, inputs, expected, artifact, allowed):
    """Caller has independently compiled and decoded the candidate in isolation."""
    if any(artifact.get(k) != v for k, v in HEADER.items()):
        raise Unsafe('Wrong artifact.')
    _validate(artifact)
    raw = json.dumps(artifact, ensure_ascii=False).encode()
    if (len(raw) > LIMIT or not allowed() or not inputs.usable or inputs.coverage != artifact['coverage']
            or inputs.fingerprint != artifact['fingerprint'] or root != inputs.identity[0]):
        raise Unsafe('Stale candidate.')
    with directory(root) as base:
        if stamp(os.fstat(base))[:2] != inputs.identity[1:]:
            raise Unsafe('Case changed.')
        try:
            os.mkdir('.focus', 0o700, dir_fd=base)
        except FileExistsError:
            pass
        with directory('.focus', base) as fd:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

            def check():
                if (_inspect(fd).revision != expected or not os.path.samestat(os.fstat(base), root.lstat())
                        or not os.path.samestat(os.fstat(fd), (root / '.focus').lstat()) or not allowed()):
                    raise Unsafe('Case or saved visual changed.')

            check()
            tmp = '.visual-' + uuid4().hex
            out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
            try:
                with os.fdopen(out, 'wb') as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                current = snapshot(root)
                if current.identity != inputs.identity or current.fingerprint != inputs.fingerprint:
                    raise Unsafe('Summaries changed.')
                check()
                os.replace(tmp, NAME, src_dir_fd=fd, dst_dir_fd=fd)
                os.fsync(fd)
                return _inspect(fd)
            finally:
                try:
                    os.unlink(tmp, dir_fd=fd)
                except FileNotFoundError:
                    pass
