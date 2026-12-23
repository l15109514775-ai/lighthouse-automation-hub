"""Compare the workbench manifest to staged source. Never walk runtime folders."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / 'SOURCE_MANIFEST.json'


def indexed_files():
    raw = subprocess.check_output(['git', 'ls-files', '--stage', '-z', '--', '.'], cwd=ROOT)
    inputs = []
    for entry in raw.split(b'\0'):
        if not entry:
            continue
        info, rel = entry.split(b'\t', 1)
        mode, oid, stage = info.split()
        name = rel.decode('utf-8')
        if name == OUTPUT.name:
            continue
        if mode not in (b'100644', b'100755') or stage != b'0':
            raise ValueError('Only resolved, tracked regular source files are allowed')
        inputs.append((name, oid))
    if not inputs:
        raise RuntimeError('No staged workbench files')
    proc = subprocess.run(['git','cat-file','--batch'], cwd=ROOT, check=True,
                          input=b''.join(oid+b'\n' for _, oid in inputs), capture_output=True)
    data = proc.stdout
    off = 0
    for name, oid in inputs:
        header_end = data.index(b'\n', off)
        actual, kind, size = data[off:header_end].split()
        if kind != b'blob' or actual != oid:
            raise ValueError('Unexpected Git object')
        content = data[header_end+1:header_end+1+int(size)]
        off = header_end+2+int(size)
        yield dict(path=name, component=name.split('/')[0] if '/' in name else 'project',
                   bytes=len(content), sha256=hashlib.sha256(content).hexdigest(),
                   git_blob_sha=oid.decode('ascii'))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--write', action='store_true', help='update after reviewing and staging source')
    args = ap.parse_args()
    files = list(indexed_files())
    result = dict(schema=1, scope='Staged source files; excludes this manifest and all ignored/private files.',
                  hash_basis='Git blob content with repository line endings', files=files)
    if args.write:
        OUTPUT.write_bytes((json.dumps(result, indent=2, ensure_ascii=False)+'\n').encode())
    elif result != json.loads(OUTPUT.read_bytes()):
        raise SystemExit('Source manifest does not match Git. Review staged files, then use --write.')
    print('Verified workbench sources:', len(files))


if __name__ == '__main__':
    main()
