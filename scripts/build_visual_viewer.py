"""Maintainer-only offline build from the reviewed pi-openui package (adapted from KidAgent)."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

RES = Path(__file__).resolve().parents[1] / 'focus/visual_resources'


def build(package, esbuild, check):
    if subprocess.check_output([esbuild, '--version'], text=True).strip() != '0.28.2':
        raise ValueError('Use esbuild 0.28.2.')
    if (package / 'LICENSE').read_bytes() != (RES / 'LICENSE.pi-openui').read_bytes():
        raise ValueError('License changed.')
    with TemporaryDirectory() as folder:
        root = Path(folder)
        for name, digest in json.loads((RES / 'openui-0.5.0.json').read_bytes())['files'].items():
            data = (package / name).read_bytes()
            if sha256(data).hexdigest() != digest:
                raise ValueError(f'Unrecognized pi-openui input: {name}')
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        for name in ('visual-viewer.ts', 'visual-policy.ts'):
            (root / name).write_bytes((RES / name).read_bytes())
        js = subprocess.check_output([esbuild, 'visual-viewer.ts', '--bundle', '--format=esm',
                                      '--platform=node', '--target=node22', '--charset=utf8'], cwd=root)
        (root / 'viewer.mjs').write_bytes(js)
        ref = subprocess.check_output(['node', 'viewer.mjs', '--reference'], cwd=root)
        for name, data in [('visual-viewer.mjs', js), ('reference.txt', ref)]:
            if check:
                if (RES / name).read_bytes() != data:
                    raise ValueError(f'Rebuild {name}')
            else:
                (RES / name).write_bytes(data)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('package', type=Path)
    parser.add_argument('esbuild', type=Path)
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    build(args.package, args.esbuild.resolve(), args.check)
