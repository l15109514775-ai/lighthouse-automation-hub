"""Read immutable Git objects and gate low-risk Lighthouse diagnostics patches.

Run this file with python -IB from an independently trusted copy. The worktree,
candidate instructions, hooks, dependency installers and test scripts are never
executed on the reviewing host. Only an explicit "test" invokes a pinned image.
A successful review means REVIEW_REQUIRED; this file cannot deploy or publish.
"""
from __future__ import annotations

import argparse
import ast
from collections import Counter
from difflib import unified_diff
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
import tokenize
import uuid

VERSION = 'lighthouse-cloud-review-v1'
SCOPE = {
    'services/hub/observer_mcp_v1.py': 'category_for',
    'services/hub/observer_snapshot_v1.py': 'progress',
}
TESTS = (
    'tests/test_observer_snapshot_v1.py',
    'tests/test_observer_snapshot_waiting.py',
    'tests/test_observer_incidents.py',
    'tests/test_observer_mcp_v1.py',
    'tests/test_observer_publication_checks.py',
)
MAX_BYTES = 192 * 1024
MAX_EVIDENCE_AGE = 24 * 3600
SHA = re.compile('[0-9a-f]{40}')
IMAGE = re.compile('sha256:[0-9a-f]{64}')
UNSAFE_TEXT = re.compile(
    r'(?i)-----BEGIN|[a-z]+://|(?:\d{1,3}\.){3}\d{1,3}|[a-z]:[\\/]|'
    r'[\x00-\x08\x0b-\x1f\x7f\u202a-\u202e\u2066-\u2069]|'
    r'(?<![a-z0-9])(?:sk-|gh[pousr]_|github_pat_|AKIA|ASIA|eyJ)[a-z0-9._/-]{8,}|'
    r'(?i:bearer\s+|(?:api[_-]?key|access[_-]?key|password|secret|auth(?:orization)?|cookie|token)'
    r'\s*["\x27]?\s*[:=])|[a-zA-Z0-9/+_=.-]{48,}'
)


class Refusal(Exception):
    """Static failure code only; no attacker-controlled filenames or values."""


def require(ok, code):
    if not ok:
        raise Refusal(code)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def wire(data):
    return (json.dumps(data, sort_keys=True, ensure_ascii=True, separators=(',', ':'))+'\n').encode()


def run(args, *, env=None, body=None, timeout=30):
    try:
        result = subprocess.run(args, capture_output=True, input=body, env=env, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        raise Refusal('COMMAND_UNAVAILABLE_OR_TIMEOUT') from None
    require(result.returncode == 0, 'COMMAND_FAILED')
    return result.stdout


def checked_path(path):
    require(path and path.is_absolute() and path.resolve() == path, 'UNSAFE_PATH')
    return path


def secure_read(path):
    checked_path(path)
    before = path.lstat()
    require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1 and
            0 < before.st_size <= MAX_BYTES, 'UNSAFE_ARTIFACT')
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0))
    with os.fdopen(fd, 'rb') as f:
        require(os.path.samestat(before, os.fstat(fd)), 'ARTIFACT_CHANGED')
        data = f.read(MAX_BYTES + 1)
    require(len(data) == before.st_size, 'ARTIFACT_CHANGED')
    return data


def save(path, data):
    checked_path(path)
    require(path.parent.is_dir() and not os.path.lexists(path), 'OUTPUT_EXISTS_OR_MISSING_PARENT')
    with path.open('xb') as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


class Source:
    """The reviewer controls the Git clone and allowed base. No candidate .git directory."""
    def __init__(self, root, base):
        self.root = checked_path(root)
        require(checked_path(root / '.git').is_dir(), 'TRUSTED_CLONE_REQUIRED')
        require(SHA.fullmatch(base or ''), 'FULL_BASE_SHA_REQUIRED')
        self.base = base
        self.commit(base)

    def git(self, *args):
        env = {k: os.environ[k] for k in ('PATH', 'SystemRoot', 'WINDIR') if k in os.environ}
        env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_NO_LAZY_FETCH='1',
                   GIT_TERMINAL_PROMPT='0', GIT_OPTIONAL_LOCKS='0', GIT_NO_REPLACE_OBJECTS='1')
        return run(['git', '--no-pager', '-C', str(self.root), '-c', 'protocol.allow=never',
                    '-c', 'core.fsmonitor=false', '-c', 'core.hooksPath='+os.devnull,
                    '-c', 'core.attributesFile='+os.devnull, *args], env=env)

    def commit(self, ref):
        require(SHA.fullmatch(ref or ''), 'FULL_HEAD_SHA_REQUIRED')
        require(self.git('cat-file', '-t', ref).strip() == b'commit', 'COMMIT_REQUIRED')
        require(int(self.git('cat-file', '-s', ref)) <= MAX_BYTES, 'COMMIT_LIMIT')
        return self.git('cat-file', 'commit', ref).split(b'\n\n', 1)[0]

    def read(self, ref, path):
        require(path in SCOPE or path in TESTS, 'PATH_NOT_ALLOWED')
        entry = self.git('ls-tree', '-z', ref, '--', path)
        match = re.fullmatch(rb'100644 blob ([a-f0-9]{40})\t' + re.escape(path.encode()) + b'\0', entry)
        require(match, 'APPROVED_REGULAR_BLOB_REQUIRED')
        key = match[1].decode()
        size = int(self.git('cat-file', '-s', key))
        require(0 < size <= MAX_BYTES, 'BLOB_LIMIT')
        body = self.git('cat-file', 'blob', key)
        require(len(body) == size and b'\0' not in body and b'\r' not in body and
                body.endswith(b'\n'), 'UNSUPPORTED_TEXT')
        body.decode('utf-8')
        return body

    def tree(self, ref):
        # Only pre-approved diagnostics and the fixed test modules enter the sandbox.
        return {p: self.read(ref, p) for p in (*SCOPE, *TESTS)}

    def changes(self, head):
        parents = [s[7:] for s in self.commit(head).splitlines() if s.startswith(b'parent ')]
        require(parents == [self.base.encode()], 'DIRECT_CHILD_REQUIRED')
        names = self.git('diff-tree', '--no-renames', '--no-ext-diff', '--no-textconv',
                         '--no-commit-id', '-r', '-z', '--name-only', self.base, head)
        require(names.endswith(b'\0') and len(names) < 1024, 'EMPTY_OR_OVERSIZE_CHANGE')
        paths = names[:-1].decode('utf-8').split('\0')
        require(len(paths) <= len(SCOPE) and set(paths) <= SCOPE.keys(), 'PATH_NOT_ALLOWED')
        return sorted(paths)


def parse(body, fn):
    tree = ast.parse(body.decode('utf-8'))
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == fn]
    require(len(nodes) == 1 and not nodes[0].decorator_list, 'INVALID_TARGET')
    node = nodes[0]
    lines = body.splitlines(keepends=True)
    outside = lines[:node.lineno] + lines[node.end_lineno:]
    return node, outside


def sensitive_nodes(fn):
    # Fail closed for added capabilities, even inside an approved function.
    kinds = (ast.Call, ast.Attribute, ast.Subscript, ast.Import, ast.ImportFrom, ast.Name,
             ast.With, ast.ClassDef, ast.AsyncFunctionDef, ast.Lambda, ast.Global,
             ast.Nonlocal, ast.NamedExpr, ast.JoinedStr, ast.arguments, ast.While,
             ast.For, ast.Delete, ast.Try, ast.Assert, ast.Await, ast.Yield,
             ast.YieldFrom, ast.Return, ast.Raise)
    return Counter(ast.dump(n) for n in ast.walk(fn) if isinstance(n, kinds))


def check_code(path, old, new):
    fn = SCOPE[path]
    before, outer = parse(old, fn)
    after, rest = parse(new, fn)
    require(outer == rest and ast.dump(before) != ast.dump(after), 'OUT_OF_SCOPE_OR_NO_CHANGE')
    # Comments are not part of the AST. Keep novel instructions and data out
    # of the review diff, including when placed beside a legitimate change.
    def comments(body):
        return [t.string for t in tokenize.tokenize(io.BytesIO(body).readline)
                if t.type == tokenize.COMMENT]
    require(comments(new) == comments(old), 'COMMENT_CHANGE')
    require(sensitive_nodes(after) == sensitive_nodes(before), 'CAPABILITY_CHANGE')
    # Prevent substituting new file names, URLs, identifiers or arbitrary string data.
    prior = {n.value for n in ast.walk(before) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    for node in ast.walk(after):
        if isinstance(node, ast.Constant) and node.value not in prior:
            value = node.value
            require(value is None or type(value) in (bool, int, float) or
                    isinstance(value, str) and re.fullmatch('[A-Z][A-Z0-9_]{1,46}', value), 'NEW_LITERAL')
    lines = list(unified_diff(old.decode().splitlines(True), new.decode().splitlines(True),
                              fromfile='a/'+path, tofile='b/'+path))
    require(2 < len(lines) and len([s for s in lines[2:] if s.startswith(('+', '-'))]) <= 32,
            'PATCH_LIMIT')
    require(not any(UNSAFE_TEXT.search(line) for line in lines), 'SENSITIVE_PATCH')
    return ''.join(lines)


def proposal(src, head, incident):
    require(incident and str(uuid.UUID(incident)) == incident, 'INCIDENT_UUID_REQUIRED')
    changes = src.changes(head)
    base_files = src.tree(src.base)
    files = base_files.copy()
    patch = ''
    for path in changes:
        files[path] = src.read(head, path)
        patch += check_code(path, base_files[path], files[path])
    body = patch.encode('utf-8')
    require(len(body) < 16384, 'PATCH_LIMIT')
    record = dict(version=VERSION, incident=incident, base=src.base, head=head, changed=changes,
                  patch_sha256=sha(body), files={k:sha(v) for k,v in files.items()})
    return {'change.patch': body, 'manifest.json': wire(record)}, files


def compare(bundle, wanted):
    require(bundle.is_dir() and {f.name for f in bundle.iterdir()} == set(wanted), 'UNEXPECTED_FILES')
    for name, data in wanted.items():
        require(secure_read(bundle/name) == data, 'ARTIFACT_MISMATCH')


# No mounts, network, repository checkout, inherited API keys, plugins or shell.
# The runner launches a disposable test image pinned by the independent operator.
HARNESS = """
import json, os, sys, pathlib
from xml.etree import ElementTree
os.environ.clear()
os.environ.update(PATH=os.defpath,HOME='/tmp',TMPDIR='/tmp',PYTEST_DISABLE_PLUGIN_AUTOLOAD='1',
                  PYTHONDONTWRITEBYTECODE='1',PYTHONUTF8='1')
root=pathlib.Path('/tmp/work')
root.mkdir(mode=0o700)
os.chdir(root)
files=json.load(sys.stdin)
for name,body in files.items():
    p=root/name
    p.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    p.write_bytes(body.encode())
for path in ['services/__init__.py','services/hub/__init__.py']:
    (root/path).touch()
sys.path.insert(0,str(root))
import pytest
report='/tmp/report.xml'
targets=[i for i in files if i.startswith('tests/')]
with open(os.devnull,'w') as f:
    dst=os.dup(1)
    os.dup2(f.fileno(),1)
    os.dup2(f.fileno(),2)
    status=pytest.main(['-q','-p','no:cacheprovider','--noconftest','--junitxml='+report,*targets])
    sys.stdout.flush()
    os.dup2(dst,1)
    os.close(dst)
cases=ElementTree.parse(report).findall('.//testcase')
counts={name:0 for name in targets}
if status or not cases:sys.exit(1)
for case in cases:
    if any(case.find(tag) is not None for tag in ('skipped','failure','error')):sys.exit(1)
    name='tests/'+case.get('classname','').split('.')[-1]+'.py'
    counts[name]+=1
print(json.dumps(counts))
"""


def check_image(image):
    require(IMAGE.fullmatch(image or ''), 'PINNED_IMAGE_REQUIRED')
    raw = run(['docker','image','inspect','--format',
               '{{json .Id}} {{json .Config.Volumes}}',image])
    require(raw.strip() in (b'"'+image.encode()+b'" null', b'"'+image.encode()+b'" {}'),
            'IMAGE_ID_OR_VOLUMES_CHANGED')


def check_counts(counts):
    require(type(counts) is dict and set(counts) == set(TESTS) and
            all(type(v) is int and 1 <= v <= 10000 for v in counts.values()), 'INCOMPLETE_TESTS')


def sandbox(files, image):
    check_image(image)
    require(files.keys() == set(SCOPE) | set(TESTS), 'INVALID_TEST_LAYOUT')
    # Run only on the independent disposable CI builder, not on the production host.
    name = 'lighthouse-cloud-check-'+uuid.uuid4().hex
    with tempfile.TemporaryDirectory() as scratch:
        cid = Path(scratch) / 'container.id'
        args = ['docker','run','--pull=never','--rm','--init','--name',name,'--cidfile',str(cid),
                '--network=none','--read-only','--user=10001:10001','--cap-drop=ALL',
                '--security-opt=no-new-privileges','--cpus=1','--memory=640m','--pids-limit=64',
                '--tmpfs','/tmp:mode=1777,size=128m,nosuid,nodev','--workdir=/tmp',
                '--entrypoint=python','-i',image,'-IB','-c',HARNESS]
        try:
            output = run(args, body=wire({p:b.decode('utf-8') for p,b in files.items()}), timeout=300)
        except Refusal:
            if cid.is_file():
                ident = secure_read(cid).strip().decode('ascii')
                if re.fullmatch('[a-f0-9]{64}', ident):
                    subprocess.run(['docker','stop','--time','5',ident],timeout=20,
                                   stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            raise
    counts = json.loads(output)
    check_counts(counts)
    return counts


def proof_for(bundle, image, counts, when):
    require(IMAGE.fullmatch(image or ''), 'PINNED_IMAGE_REQUIRED')
    check_counts(counts)
    return wire(dict(version=VERSION, manifest_sha256=sha(bundle['manifest.json']),
                     harness_sha256=sha(HARNESS.encode()),image=image,at=when,
                     network='none',counts=counts,failed=0,skipped=0))


def verify_proof(bundle, image, proof, trusted_digest, now):
    require(sha(proof) == trusted_digest, 'UNTRUSTED_EVIDENCE')
    data = json.loads(proof)
    require(type(data) is dict and type(data.get('at')) is int and
            0 <= now - data['at'] <= MAX_EVIDENCE_AGE, 'STALE_EVIDENCE')
    require(proof == proof_for(bundle, image, data.get('counts'), data['at']), 'EVIDENCE_DRIFT')
    return sum(data['counts'].values())


def dispatch(args):
    src = Source(args.repo, args.base)
    if args.action == 'doctor':
        src.tree(src.base)
        if args.image:
            check_image(args.image)
        return dict(status='PACK_READY', image_checked=bool(args.image), base=src.base)
    wanted, files = proposal(src,args.head,args.incident)
    directory = checked_path(args.bundle)
    require(not directory.is_relative_to(src.root), 'SEPARATE_OUTPUT_REQUIRED')
    if args.action == 'pack':
        require(not os.path.lexists(directory), 'BUNDLE_EXISTS')
        directory.mkdir(mode=0o700)
        for path, data in wanted.items():
            save(directory / path,data)
        return dict(status='CANDIDATE_ONLY', manifest_sha256=sha(wanted['manifest.json']))
    compare(directory,wanted)
    proof = checked_path(args.proof)
    require(not proof.is_relative_to(src.root) and not proof.is_relative_to(directory),
            'SEPARATE_PROOF_REQUIRED')
    if args.action == 'test':
        require(not os.path.lexists(proof), 'PROOF_EXISTS')
        counts = sandbox(files,args.image)
        compare(directory,wanted)
        evidence = proof_for(wanted,args.image,counts,int(time.time()))
        save(proof,evidence)
        return dict(status='TESTED_ONLY', proof_sha256=sha(evidence), tests=sum(counts.values()))
    require(args.action == 'review','INVALID_ACTION')
    n = verify_proof(wanted,args.image,secure_read(proof),args.proof_sha256,int(time.time()))
    return dict(status='REVIEW_REQUIRED',tests=n,incident=args.incident,base=args.base,head=args.head,
                patch_sha256=sha(wanted['change.patch']))


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__,allow_abbrev=False)
    parser.add_argument('action',choices=('doctor','pack','test','review'))
    parser.add_argument('--repo',type=Path,required=True)
    parser.add_argument('--base',required=True)
    parser.add_argument('--head')
    parser.add_argument('--incident')
    parser.add_argument('--bundle',type=Path)
    parser.add_argument('--image')
    parser.add_argument('--proof',type=Path)
    parser.add_argument('--proof-sha256')
    try:
        args = parser.parse_args()
        require(sys.version_info >= (3,12), 'PYTHON_312_REQUIRED')
        result = dispatch(args)
    except Refusal as error:
        result = dict(status='BLOCKED',code=str(error))
    except (OSError, ValueError, TypeError, SyntaxError, tokenize.TokenError,
            RecursionError, subprocess.SubprocessError):
        result = dict(status='BLOCKED',code='INVALID_INPUT_OR_RUNTIME')
    print(json.dumps({**result,'deployment_allowed':False},sort_keys=True))
    return 2 if result['status']=='BLOCKED' else 0


if __name__=='__main__':
    raise SystemExit(main())
