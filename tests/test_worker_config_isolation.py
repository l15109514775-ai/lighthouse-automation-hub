"""Synthetic operator fixtures. No Docker connection or live configuration."""
import os
import stat
from pathlib import Path
from types import SimpleNamespace
import subprocess

import pytest
from scripts.ops import worker_config_freshness_v1 as policy


def test_fixed_runtime_binding_and_filtered_metadata(tmp_path, monkeypatch):
    args = {}
    def fake(cmd, **kw):
        args.update(kw)
        assert cmd[0] == '/usr/bin/docker' and 'HUB_CONFIG' in cmd[-2]
        assert 'json .Config.Env' not in cmd[-2]
        return SimpleNamespace(stdout='metadata\n')
    monkeypatch.setattr(policy.subprocess, 'run', fake)
    assert policy.inspect_worker('test') == ['metadata']
    assert args['timeout'] <= 10 and args['cwd'] == '/'
    file = tmp_path / 'real.toml'
    file.touch()
    mounts = ['/app|/outer', f'/app/config|{tmp_path}', f'/app/config/alias.toml|{file}']
    assert policy.config_source('/app/config/alias.toml', mounts, tmp_path) == file
    assert policy.config_source('/app/config/alias.toml', mounts[::-1], tmp_path) == file
    for bad in ('/app/config/../bad.toml','/app/config/not-there.toml','/other/test.toml','relative.toml'):
        with pytest.raises(ValueError):
            policy.config_source(bad, mounts, tmp_path)


def test_errors_cannot_report_healthy(monkeypatch):
    def fail(name):
        raise subprocess.TimeoutExpired('do-not-log', 2)
    monkeypatch.setattr(policy,'inspect_worker',fail)
    report=policy.snapshot()
    assert len(report['stale'])==len(policy.TARGETS)==4
    assert 'do-not-log' not in str(report)


def test_writable_or_linked_directory_is_refused(monkeypatch):
    folder=Path.cwd().absolute()
    for uid,bits in [(10001,0o755),(0,0o775),(0,0o757),(0,stat.S_IFLNK|0o700)]:
        with monkeypatch.context() as mp:
            mp.setattr(Path,'lstat',lambda self:SimpleNamespace(st_uid=uid,st_mode=stat.S_IFDIR|bits))
            with pytest.raises(ValueError):
                policy.trusted_directory(folder)
    with monkeypatch.context() as mp:
        mp.setattr(Path,'lstat',lambda self:SimpleNamespace(st_uid=0,st_mode=stat.S_IFDIR|0o755))
        policy.trusted_directory(folder)


def test_report_survives_interrupted_replace(tmp_path, monkeypatch):
    monkeypatch.setattr(policy,'trusted_directory',lambda path:None)
    report=tmp_path/'last'
    report.write_text('prior')
    def fail(*_):
        raise OSError()
    monkeypatch.setattr(os,'replace',fail)
    with pytest.raises(OSError):
        policy.replace_report(report,'future')
    assert report.read_text()=='prior' and list(tmp_path.iterdir())==[report]


def test_unit_does_not_execute_from_data():
    folder=Path(policy.__file__).parent
    unit=(folder/'lighthouse-worker-config-freshness.service').read_text()
    assert ' -I -B /usr/local/lib/lighthouse-worker-config/' in unit
    assert 'StateDirectory=lighthouse-worker-config' in unit
    assert '/data/' not in unit and 'ProtectSystem=strict' in unit