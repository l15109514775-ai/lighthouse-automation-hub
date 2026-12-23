#!/usr/bin/env python3
"""Check config freshness without loading business code or reading config content."""
import json
import os
from pathlib import Path, PurePosixPath
import stat
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

VERSION = 'worker-config-freshness-v1'
STATE = Path('/var/lib/lighthouse-worker-config')
CONFIG = Path('/opt/lighthouse-hub/config')
TARGETS = (
    ('lighthouse-hub-tweet-worker-1', 'tweet-worker'),
    ('lighthouse-hub-scheduler-1', 'scheduler'),
    ('lighthouse-hub-replay-acquisition-worker-1', 'replay-acquisition-worker'),
    ('lighthouse-publication-replay-publication-worker-1', 'replay-publication-worker'),
)
STALE_GRACE_SECONDS = 60
# Emit only HUB_CONFIG, status, start time and mount paths. Never read the
# complete container environment into this process or a report.
FORMAT = ('{{.State.Status}}|{{.State.StartedAt}}|'
          '{{range .Config.Env}}{{if eq (index (split . "=") 0) "HUB_CONFIG"}}{{.}}{{end}}{{end}}\n'
          '{{range .Mounts}}{{if eq .Type "bind"}}{{.Destination}}|{{.Source}}{{println}}{{end}}{{end}}')


def inspect_worker(container):
    result = subprocess.run(['/usr/bin/docker', 'inspect', '--type=container',
                             '--format', FORMAT, container], capture_output=True,
                            text=True, check=True, timeout=8, cwd='/',
                            env={'PATH': '/usr/bin:/bin', 'HOME': '/nonexistent'})
    return result.stdout.splitlines()


def config_source(config, mounts, base=CONFIG):
    path = PurePosixPath(config)
    if not path.is_absolute() or '..' in path.parts or path.suffix != '.toml':
        raise ValueError('invalid config')
    candidates = []
    for line in mounts:
        if not line:
            continue
        dest, source = line.split('|', 1)
        dest, source = PurePosixPath(dest), Path(source)
        if path.is_relative_to(dest):
            candidates.append((len(dest.parts), source / path.relative_to(dest)))
    if not candidates:
        raise ValueError('no matching bind')
    file = max(candidates, key=lambda item: item[0])[1]
    if not file.is_relative_to(base) or '..' in file.parts or file.suffix != '.toml':
        raise ValueError('unexpected mount')
    if any(p.is_symlink() for p in (file, *file.parents)) or not file.is_file():
        raise ValueError('not a regular file')
    return file


def check(container, label):
    entry = {'container': container, 'label': label}
    try:
        head, *mounts = inspect_worker(container)
        status, started_raw, setting = head.split('|')
        entry.update(status=status, started_at=started_raw)
        if status != 'running':
            return dict(entry, error='NOT_RUNNING')
        if not setting.startswith('HUB_CONFIG=/'):
            return dict(entry, error='HUB_CONFIG_MISSING')
        config = setting.split('=', 1)[1]
        source = config_source(config, mounts)
        started = datetime.fromisoformat(started_raw.replace('Z', '+00:00')).timestamp()
        mtime = source.stat().st_mtime
        delta = mtime - started
        entry.update(config=config, config_source=str(source),
                     config_mtime=datetime.fromtimestamp(mtime, timezone.utc).isoformat(),
                     delta_seconds=round(delta, 3), stale=delta > STALE_GRACE_SECONDS)
    except (OSError, ValueError, OverflowError, subprocess.SubprocessError) as exc:
        entry['error'] = type(exc).__name__
    return entry


def snapshot():
    now = time.time()
    workers = [check(container, label) for container, label in TARGETS]
    return {'version': VERSION, 'checked_at': datetime.fromtimestamp(now, timezone.utc).isoformat(),
            'checked_at_beijing': datetime.fromtimestamp(now, timezone(timedelta(hours=8))).isoformat(),
            'stale_grace_seconds': STALE_GRACE_SECONDS, 'workers': workers,
            'stale': [{'container': w['container'], 'delta_seconds': w.get('delta_seconds')}
                      for w in workers if w.get('stale') or w.get('error')]}


def trusted_directory(folder):
    if not folder.is_absolute() or '..' in folder.parts:
        raise ValueError('unsafe path')
    for parent in (folder, *folder.parents):
        meta = parent.lstat()
        if not stat.S_ISDIR(meta.st_mode) or meta.st_uid != 0 or meta.st_mode & 0o022:
            raise ValueError('unsafe directory')


def replace_report(path, text):
    trusted_directory(path.parent)
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError('unsafe report path')
    writer = tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode='w', encoding='utf-8')
    try:
        with writer:
            writer.write(text + '\n')
            writer.flush()
            os.fsync(writer.fileno())
        os.replace(writer.name, path)
    finally:
        Path(writer.name).unlink(missing_ok=True)


def main():
    trusted_directory(Path(__file__).parent)
    report = snapshot()
    if sys.argv[1:] == ['--probe']:
        print(json.dumps({'targets': len(report['workers']), 'stale': report['stale']}))
    elif not sys.argv[1:]:
        replace_report(STATE / 'worker-config-freshness.json', json.dumps(report, indent=1))
        alert = STATE / 'worker-config-freshness.alert'
        if report['stale']:
            replace_report(alert, report['checked_at'])
            print('STALE_WORKER_CONFIG', ','.join(row['container'] for row in report['stale']), file=sys.stderr)
        else:
            alert.unlink(missing_ok=True)
    else:
        raise ValueError('unsupported option')
    return int(bool(report['stale']))


if __name__ == '__main__':
    raise SystemExit(main())