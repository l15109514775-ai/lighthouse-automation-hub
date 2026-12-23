"""Read-only release checks. Only test-owned files and injected metadata."""
from copy import deepcopy
import hashlib
import json
import os
from types import SimpleNamespace

import pytest

from scripts.ops import release_inventory as inv

SOURCE='/opt/lighthouse-hub/backups/owned/example.py'
DEST=inv.APP+'/services/hub/example.py'
UNIT='lighthouse-example.service'
FRAGMENT='/etc/systemd/system/'+UNIT
SCRIPT='/usr/local/lib/lighthouse-example/check.py'


def put(root, name, value):
    path=root/name[1:]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(value)
    return path


@pytest.fixture
def site(tmp_path,monkeypatch):
    host=tmp_path/'host'
    proc=tmp_path/'proc'
    a=proc/'101'/'root'
    b=proc/'102'/'root'
    monkeypatch.setattr(inv,'ROLES',{'api':'a','scheduler':'b'})
    monkeypatch.setattr(inv,'HOST_SCRIPTS',(SCRIPT,))
    monkeypatch.setattr(inv,'UNITS',(UNIT,))
    active=put(host,SOURCE,b'first')
    (a/DEST[1:]).parent.mkdir(parents=True)
    os.link(active,a/DEST[1:])
    put(b,DEST,b'second')
    put(b,inv.APP+'/scheduler/migrations/001_first.sql',b'SELECT 1')
    put(b,inv.APP+'/services/hub/__pycache__/ignored.py',b'ignored')
    put(b,inv.APP+'/data/never_walk.py',b'should not be included')
    put(b,inv.APP+'/config/private.toml',b'confidential')
    put(host,FRAGMENT,b'[Service]\nEnvironment=DO_NOT_PRINT\n')
    put(host,SCRIPT,b'# root-only marker')
    meta={'a':('a'*64,101,'sha256:'+'1'*64,'e'*64,[[SOURCE,DEST,False]]),
          'b':('b'*64,102,'sha256:'+'2'*64,None,[])}
    units={UNIT:([FRAGMENT],False)}
    def snapshot():
        return inv.collect(lambda:deepcopy(meta),lambda:deepcopy(units),host,proc)
    return SimpleNamespace(snap=snapshot,meta=meta,units=units,host=host,proc=proc,a=a,b=b)


def test_different_roles_are_not_drift(site):
    first=site.snap()
    assert first['problems']==[]
    assert inv.compare(first,site.snap())==[]
    assert first['roles']['api']['files'][DEST]==hashlib.sha256(b'first').hexdigest()
    assert first['roles']['scheduler']['files'][DEST]!=first['roles']['api']['files'][DEST]
    assert set(first['roles']['scheduler']['migrations'])=={'001_first.sql'}
    summary=inv.summary(first)
    assert summary['roles']['api']['overlays']==1
    assert summary['roles']['scheduler']['files']==2
    for term in ['DO_NOT_PRINT','root-only marker','never_walk','__pycache__','confidential','private.toml']:
        assert term not in json.dumps(first)


def test_lost_bind_detected_even_if_effective_bytes_identical(site):
    baseline=site.snap()
    site.meta['a'][-1].clear()
    diff=inv.compare(baseline,site.snap())
    assert diff==[['api','overlays','missing',DEST]]


@pytest.mark.parametrize('replacement',[b'first',b'changed'])
def test_inode_replacement_is_not_a_live_update(site,replacement):
    original=site.snap()
    move=put(site.host,SOURCE+'.new',replacement)
    os.replace(move,site.host/SOURCE[1:])
    current=site.snap()
    assert ['api','STALE_BIND',DEST] in current['problems']
    assert current['roles']['api']['files'][DEST]==original['roles']['api']['files'][DEST]
    with pytest.raises(inv.Incomplete,match='INVALID_BASELINE'):
        inv.compare(current,current)


def test_changed_unit_script_image_compose_overlay_and_migration(site):
    baseline=site.snap()
    site.meta['a']=('d'*64,101,'sha256:'+'3'*64,'f'*64,[[SOURCE,DEST,True]])
    site.units[UNIT]=([FRAGMENT],True)
    put(site.host,FRAGMENT,b'unit changed')
    put(site.host,SCRIPT,b'check changed')
    put(site.b,inv.APP+'/scheduler/migrations/001_first.sql',b'SELECT 2')
    current=site.snap()
    changes=inv.compare(baseline,current)
    assert ['systemd','changed',UNIT] in changes
    assert ['host_scripts','changed',SCRIPT] in changes
    assert ['api','image','changed'] in changes
    assert ['api','compose','changed'] in changes
    assert ['scheduler','migrations','changed','001_first.sql'] in changes
    assert ['api','WRITABLE_CODE_BIND',DEST] in current['problems']
    assert [UNIT,'UNIT_NEEDS_RELOAD'] in current['problems']


def test_missing_sources_units_and_roles_are_not_a_new_baseline(site):
    old=site.snap()
    site.meta.pop('b')
    site.units.clear()
    (site.host/SOURCE[1:]).unlink()
    (site.host/SCRIPT[1:]).unlink()
    broken=site.snap()
    assert ['api','MISSING_BIND_PATH',DEST] in broken['problems']
    assert ['scheduler','CONTAINER_MISSING'] in broken['problems']
    assert [UNIT,'UNIT_NOT_LOADED'] in broken['problems']
    assert [SCRIPT,'HOST_SCRIPT_MISSING'] in broken['problems']
    assert ['scheduler','missing'] in inv.compare(old,broken)


@pytest.mark.parametrize('source',['/etc/passwd','/opt/lighthouse-example/../oops.py',
                                   '/very-private/file.py','/var/lib/lighthouse-ops/x.env'])
def test_untrusted_mounts_fail_without_echoing_paths(site,source):
    site.meta['a'][-1][0][0]=source
    with pytest.raises(inv.Incomplete) as e:
        site.snap()
    assert source not in str(e.value)


def test_observation_change_requires_rescan(site):
    meta=iter((site.meta,{}))
    with pytest.raises(inv.Incomplete,match='RUNTIME_CHANGED_RESCAN'):
        inv.collect(lambda:next(meta),lambda:site.units,site.host,site.proc)


def test_ingest_tls_is_specific_to_ingest_role(site):
    put(site.b,'/app/ingest.py',b'limited')
    source='/var/lib/lighthouse-migration/synthetic/tls-v1/ingest_tls.py'
    tls=put(site.host,source,b'owned')
    dest='/run/ingest_tls.py'
    (site.b/'run').mkdir()
    os.link(tls,site.b/dest[1:])
    row=('a'*64,102,'sha256:'+'2'*64,None,[[source,dest,False]])
    issues=[]
    report=inv.inspect_role('subtitle-ingest',row,site.b,site.host,issues)
    assert dest in report['overlays'] and not issues
    with pytest.raises(inv.Incomplete):
        inv.inspect_role('scheduler',row,site.b,site.host,[])
    row[-1][0][1]='/run/other_ingest.py'
    with pytest.raises(inv.Incomplete):
        inv.inspect_role('subtitle-ingest',row,site.b,site.host,[])


def test_noncode_mounts_are_not_retained(monkeypatch):
    calls=[]
    def fake(*args):
        calls.append(args)
        if args[1]=='ps':
            return inv.ROLES['api']+'\n'
        return json.dumps(['/'+inv.ROLES['api'],'a'*64,77,'sha256:'+'3'*64,'f'*64,
            [['/must-not-be-logged','/run/secrets/auth',False],[SOURCE,DEST,False],None]])
    monkeypatch.setattr(inv,'command',fake)
    assert inv.docker()[inv.ROLES['api']][-1]==[[SOURCE,DEST,False]]
    assert [cmd[1] for cmd in calls]==['ps','inspect']
    assert all(marker not in inv.INSPECT for marker in ['.Config.Env','.Config.Cmd','.Args','.Entrypoint'])


def test_systemd_projects_unit_paths_only(site,monkeypatch):
    def fake(*args):
        assert 'ExecStart' not in ' '.join(args)
        assert 'Environment' not in ' '.join(args)
        return ('LoadState=loaded\nNeedDaemonReload=no\nFragmentPath='+FRAGMENT+
                '\nDropInPaths='+FRAGMENT+'.d/example.conf\n')
    monkeypatch.setattr(inv,'command',fake)
    assert inv.systemd()=={UNIT:([FRAGMENT,FRAGMENT+'.d/example.conf'],False)}


@pytest.mark.skipif(os.name!='posix',reason='POSIX no-follow opens')
def test_code_symlink_is_never_followed(site):
    target=site.b/DEST[1:]
    target.unlink()
    target.symlink_to(site.host/SOURCE[1:])
    with pytest.raises((inv.Incomplete,OSError)):
        site.snap()
