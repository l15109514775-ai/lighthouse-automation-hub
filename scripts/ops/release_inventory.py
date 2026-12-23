"""Read-only, role-specific Lighthouse release evidence. No provider access."""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import sys

VERSION = 'lighthouse-release-inventory-v1'
APP = '/opt/lighthouse-hub'
CORE = ('api', 'scheduler', 'system-worker', 'tweet-worker', 'replay-acquisition-worker')
ROLES = {role: 'lighthouse-hub-' + role + '-1' for role in CORE}
ROLES.update({
    'publication-worker': 'lighthouse-publication-replay-publication-worker-1',
    'oa-private-draft': 'lighthouse-oa-private-draft',
    'subtitle-ingest': 'subtitle-ingest',
    'ops-gateway': 'lighthouse-ops-gateway-v1',
    'observer-mcp': 'lighthouse-observer-mcp-v1',
    'observer-tunnel': 'lighthouse-observer-tunnel-v1',
})
PERIODIC = ('autocare', 'hub-monitor', 'preupload-readonly', 'acceptance',
            'tweet-publish-health', 'worker-config-freshness', 'cloudbase-backup', 'local-archive')
UNITS = tuple('lighthouse-' + name + suffix for name in PERIODIC for suffix in ('.service', '.timer')) + (
    'lighthouse-observer-daemon-v1.service', 'lighthouse-subtitle-ingress.service',
    'lighthouse-backup-headroom.service',
)
HOST_SCRIPTS = (
    '/usr/local/lib/lighthouse-worker-config/worker_config_freshness_v1.py',
    '/usr/local/lib/lighthouse-backup-headroom/backup_headroom.py',
    '/usr/local/lib/lighthouse-x-calibration/calibrate_x_utc_cost_v2.py',
    '/usr/local/lib/lighthouse-maintenance/autocare.py',
    '/usr/local/lib/lighthouse-maintenance/maintenance_supervisor.py',
    '/usr/local/lib/lighthouse-maintenance/ops_events.py',
    '/usr/local/lib/lighthouse-maintenance/ops_gateway.py',
    '/usr/local/lib/lighthouse-host-monitor-v1/host-monitor.py',
    '/usr/local/lib/lighthouse-publication/preupload-readonly/preupload_reconcile.py',
    '/usr/local/lib/lighthouse-acceptance/acceptance_watch.py',
    '/usr/local/lib/lighthouse-backup-ops/incremental-tweets-v1/chain.py',
    '/usr/local/lib/lighthouse-backup-ops/incremental-tweets-v1/runner.py',
    '/usr/local/lib/lighthouse-backup-ops/incremental-tweets-v1/runtime.py',
    '/usr/local/lib/lighthouse-local-archive/rotate.py',
    '/opt/lighthouse-observer-v1/observer_collector_daemon_v1.py',
    '/opt/lighthouse-observer-v1/observer_snapshot_v1.py',
    '/opt/lighthouse-observer-v1/observer_mcp_v1.py',
)
CODE_ROOTS = ('services/hub', 'adapters', 'scheduler', 'scripts', 'compositor/src')
EXTENSIONS = ('.py', '.mjs', '.js', '.sh', '.sql')
SKIP = ('__pycache__', 'node_modules', '.git')
MAX_BYTES = 4 * 1024 * 1024
HEX = re.compile('[a-f0-9]{64}')
# No inspect of environment, container command or arbitrary labels. Project
# paths only, never the file contents of Compose, secret or config mounts.
INSPECT = ('[{{json .Name}},{{json .Id}},{{json .State.Pid}},{{json .Image}},'
           '{{with .Config.Labels}}{{json (index . "com.docker.compose.config-hash")}}{{else}}""{{end}},'
           '[{{range .Mounts}}{{if eq .Type "bind"}}[{{json .Source}},{{json .Destination}},'
           '{{json .RW}}],{{end}}{{end}}null]]')


class Incomplete(Exception):
    """An incomplete inventory cannot be accepted as a known-good baseline."""


def require(ok, code='INVALID_METADATA'):
    if not ok:
        raise Incomplete(code)


def command(*args):
    return subprocess.run(args, capture_output=True, text=True, check=True, timeout=20,
                          cwd='/', env={'PATH':'/usr/bin:/bin', 'HOME':'/nonexistent',
                                        'LC_ALL':'C'}).stdout


def docker():
    names = set(command('/usr/bin/docker','ps','--format','{{.Names}}').splitlines())
    targets = [name for name in ROLES.values() if name in names]
    rows = {}
    if targets:
        raw = command('/usr/bin/docker','inspect','--type=container','--format',INSPECT,*targets)
        for line in raw.splitlines():
            name, ident, pid, image, compose, mounts = json.loads(line)
            name = name.removeprefix('/')
            require(name in targets and name not in rows and mounts[-1] is None)
            selected = sorted(entry for entry in mounts[:-1] if entry[1].endswith(EXTENSIONS))
            rows[name] = (ident, pid, image, compose or None, selected)
    return rows


def systemd():
    # No ExecStart, Environment, unit contents or command-line arguments in output.
    rows = {}
    for name in UNITS:
        text = command('/usr/bin/systemctl','show','--no-pager',
                       '--property=FragmentPath,DropInPaths,NeedDaemonReload,LoadState',name)
        values = dict(line.split('=',1) for line in text.splitlines() if '=' in line)
        if values.get('LoadState') != 'loaded':
            continue
        files = [values['FragmentPath'], *values.get('DropInPaths','').split()]
        require(all(p.startswith(('/etc/systemd/system/','/usr/lib/systemd/system/',
                                  '/lib/systemd/system/','/run/systemd/system/'))
                    and p.endswith(('.service','.timer','.conf')) for p in files))
        rows[name] = (files, values['NeedDaemonReload'] == 'yes')
    return rows


def parts(raw):
    require(isinstance(raw,str) and re.fullmatch(r'/[a-zA-Z0-9_@+.:/-]{1,512}',raw))
    path = PurePosixPath(raw)
    require(path.as_posix() == raw and '..' not in path.parts and not raw.startswith('//'))
    return path.parts[1:]


def open_entry(base, path, directory=False):
    # The trusted base may be /proc/<pid>/root. Never resolve links inside it.
    bits = os.O_RDONLY | getattr(os,'O_BINARY',0)
    if os.name != 'posix':
        node = base
        for part in parts(path):
            node = node / part
            require(not node.is_symlink() and not getattr(node,'is_junction',lambda:False)(),
                    'SYMLINK_REFUSED')
        if directory:
            require(stat.S_ISDIR(node.lstat().st_mode),'INVALID_CODE_TREE')
            return node
        return os.open(node,bits)
    flags = bits | os.O_NOFOLLOW | os.O_NONBLOCK
    path_parts = parts(path)
    fd = os.open(base,bits|os.O_DIRECTORY)
    try:
        for part in path_parts[:-1]:
            child = os.open(part,flags|os.O_DIRECTORY,dir_fd=fd)
            os.close(fd)
            fd = child
        return os.open(path_parts[-1], flags | (os.O_DIRECTORY if directory else 0), dir_fd=fd)
    finally:
        os.close(fd)


def signature(base, path):
    fd = open_entry(base,path)
    with os.fdopen(fd,'rb') as stream:
        before = os.fstat(fd)
        require(stat.S_ISREG(before.st_mode) and before.st_size <= MAX_BYTES, 'INVALID_CODE_FILE')
        data = stream.read(MAX_BYTES+1)
        after = os.fstat(fd)
        require(len(data) == before.st_size == after.st_size and
                before.st_mtime_ns == after.st_mtime_ns and before.st_ctime_ns == after.st_ctime_ns,
                'FILE_CHANGED')
    return hashlib.sha256(data).hexdigest(), (before.st_dev,before.st_ino)


def scan(base, directory, files, depth=0):
    require(depth < 12 and len(files) < 5000,'SCAN_LIMIT')
    try:
        folder = open_entry(base,directory,True)
    except FileNotFoundError:
        if depth:
            raise
        return
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.name in SKIP:
                    continue
                full = directory + '/' + entry.name
                if entry.is_dir(follow_symlinks=False):
                    scan(base,full,files,depth+1)
                elif entry.name.endswith(EXTENSIONS):
                    require(len(files)<5000,'SCAN_LIMIT')
                    files[full] = signature(base,full)[0]
    finally:
        if isinstance(folder,int):
            os.close(folder)


def inspect_role(role, row, base, host, problems):
    ident,pid,image,compose,mounts = row
    require(HEX.fullmatch(ident) and type(pid) is int and pid>0)
    require(image.startswith('sha256:') and HEX.fullmatch(image[7:]))
    require(compose is None or HEX.fullmatch(compose))
    files, overlays = {}, {}
    if role in CORE or role in ('publication-worker','oa-private-draft'):
        for rel in CODE_ROOTS:
            scan(base, APP+'/'+rel, files)
        if not files:
            problems.append((role,'NO_CODE_TREE'))
    elif role == 'subtitle-ingest':
        files['/app/ingest.py'] = signature(base,'/app/ingest.py')[0]
    for source,target,rw in mounts:
        if not target.endswith(EXTENSIONS):
            continue
        require(type(rw) is bool and target not in overlays)
        require(target.startswith((APP+'/', '/app/', '/observer/', '/usr/local/', '/opt/lighthouse-'))
                or (role == 'subtitle-ingest' and target == '/run/ingest_tls.py'))
        require(source.startswith(('/var/lib/lighthouse-','/usr/local/lib/lighthouse-',
                                   '/opt/lighthouse-')) and source.endswith(EXTENSIONS),
                'UNEXPECTED_CODE_MOUNT')
        parts(source)
        parts(target)
        try:
            running,active_id = signature(base,target)
            files[target] = running
            disk,disk_id = signature(host,source)
            if running != disk or active_id != disk_id:
                problems.append((role,'STALE_BIND',target))
        except FileNotFoundError:
            problems.append((role,'MISSING_BIND_PATH',target))
            disk = None
        if rw:
            problems.append((role,'WRITABLE_CODE_BIND',target))
        overlays[target] = {'source':source,'host_sha256':disk,'read_only':not rw}
    return {'image':image,'compose':compose,'overlays':overlays,'files':files,
            'migrations':{name.rsplit('/',1)[1]:v for name,v in files.items()
                          if name.startswith(APP+'/scheduler/migrations/') and name.endswith('.sql')}}


def collect(inspect=docker, units=systemd, host=Path('/'), proc=Path('/proc')):
    problems, roles, services, scripts = [], {}, {}, {}
    live = inspect()
    for role,name in ROLES.items():
        if name not in live:
            problems.append((role,'CONTAINER_MISSING'))
            continue
        row = live[name]
        require(type(row[1]) is int and row[1]>0)
        roles[role]=inspect_role(role,row,proc/str(row[1])/'root',host,problems)
    configs = units()
    for name in UNITS:
        if name not in configs:
            problems.append((name,'UNIT_NOT_LOADED'))
            continue
        paths, reload_required = configs[name]
        if reload_required:
            problems.append((name,'UNIT_NEEDS_RELOAD'))
        services[name] = {path:signature(host,path)[0] for path in paths}
    for path in HOST_SCRIPTS:
        try:
            scripts[path]=signature(host,path)[0]
        except FileNotFoundError:
            problems.append((path,'HOST_SCRIPT_MISSING'))
    require(live==inspect() and configs==units(), 'RUNTIME_CHANGED_RESCAN')
    return {'version':VERSION,'roles':roles,'units':services,'host_scripts':scripts,
            'problems':[list(x) for x in sorted(problems)]}


def compare(expected, actual):
    """Compare a role with its own accepted release, never against its peers."""
    require(expected['version']==actual['version']==VERSION and not expected['problems'],
            'INVALID_BASELINE')
    require(set(expected['roles'])==set(ROLES) and set(expected['units'])==set(UNITS)
            and set(expected['host_scripts'])==set(HOST_SCRIPTS),'INCOMPLETE_BASELINE')
    changes = []
    def delta(label, old, now):
        for key in sorted(set(old)|set(now)):
            if key not in now:
                changes.append([*label, 'missing', key])
            elif key not in old:
                changes.append([*label, 'added', key])
            elif old[key] != now[key]:
                changes.append([*label, 'changed', key])
    for role,old in expected['roles'].items():
        if role not in actual['roles']:
            changes.append([role,'missing'])
            continue
        now = actual['roles'][role]
        for key in ('image','compose'):
            if old[key]!=now[key]:
                changes.append([role,key,'changed'])
        for key in ('overlays','files','migrations'):
            delta([role,key],old[key],now[key])
    delta(['systemd'], expected['units'], actual['units'])
    delta(['host_scripts'], expected['host_scripts'], actual['host_scripts'])
    return changes


def summary(data):
    return {'roles':{k:{'image':v['image'][7:19],'compose':v['compose'],
                        'files':len(v['files']),'overlays':len(v['overlays']),
                        'migrations':sorted(v['migrations'])} for k,v in data['roles'].items()},
            'units':len(data['units']),'host_scripts':len(data['host_scripts']),
            'problems':data['problems']}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', type=Path)
    parser.add_argument('--summary', action='store_true')
    args=parser.parse_args()
    data=collect()
    out=summary(data) if args.summary else data
    changes=[]
    if args.baseline:
        path=args.baseline
        require(path.is_absolute() and path.resolve()==path and path.is_file()
                and path.stat().st_size<=MAX_BYTES,'INVALID_BASELINE')
        changes=compare(json.loads(path.read_bytes()),data)
        out={'current':out,'changes':changes}
    print(json.dumps(out,sort_keys=True,separators=(',',':')))
    return 1 if changes or data['problems'] else 0


if __name__=='__main__':
    try:
        sys.exit(main())
    except Incomplete as exc:
        print(str(exc),file=sys.stderr)
        sys.exit(2)
    except (OSError,KeyError,ValueError,IndexError,TypeError,AttributeError,RecursionError,subprocess.SubprocessError):
        print('INVENTORY_UNAVAILABLE',file=sys.stderr)
        sys.exit(2)
