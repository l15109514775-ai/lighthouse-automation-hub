"""Exercise the file protocol from another interpreter, without business SDKs."""
from pathlib import Path
import os
import subprocess
import sys

import pytest

from services.hub.locks import exclusive

peer = """
import os, sys
from pathlib import Path
try:
    with Path(sys.argv[1], 'observer.lock').open('a+b') as stream:
        if os.name == 'nt':
            import msvcrt
            if stream.tell() == 0:
                stream.write(b'0')
                stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        print('held',flush=True)
        sys.stdin.readline()
except OSError:
    print('busy',flush=True)
"""


def test_peer_cannot_enter_and_exit_restores_lock(tmp_path):
    with pytest.raises(RuntimeError,match='owned interruption'):
        with exclusive(tmp_path):
            check=subprocess.run([sys.executable,'-I','-c',peer,str(tmp_path)],
                                 input='',text=True,capture_output=True,timeout=12,check=True)
            assert check.stdout.strip()=='busy'
            raise RuntimeError('owned interruption')
    with exclusive(tmp_path):
        assert (tmp_path/'observer.lock').is_file()


@pytest.mark.timeout(20)
def test_existing_peer_excludes_new_worker_until_killed(tmp_path):
    with subprocess.Popen([sys.executable,'-I','-c',peer,str(tmp_path)],
                          stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True) as proc:
        try:
            assert proc.stdout.readline().strip()=='held'
            old=(tmp_path/'observer.lock').stat()
            with pytest.raises(OSError):
                with exclusive(tmp_path):
                    pytest.fail('second worker entered')
        finally:
            proc.kill()
            proc.wait(timeout=10)
    with exclusive(tmp_path):
        assert (tmp_path/'observer.lock').stat().st_ino==old.st_ino


def test_reject_directory_as_lock(tmp_path):
    (tmp_path/'observer.lock').mkdir()
    with pytest.raises(OSError):
        with exclusive(tmp_path):
            pytest.fail('lock must be a regular file')


@pytest.mark.skipif(os.name != 'posix', reason='POSIX directory symlinks')
def test_reject_parent_link_before_creating_directories(tmp_path):
    target = tmp_path / 'elsewhere'
    target.mkdir()
    link = tmp_path / 'alias'
    link.symlink_to(target, target_is_directory=True)
    with pytest.raises(OSError, match='UNSAFE_QUEUE_LOCK'):
        with exclusive(link / 'queue'):
            pytest.fail('symlink ancestor accepted')
    assert not list(target.iterdir())


def test_reject_hardlink_before_writing_lock_byte(tmp_path):
    target = tmp_path / 'not_a_lock'
    target.touch()
    (tmp_path / 'observer.lock').hardlink_to(target)
    with pytest.raises(OSError, match='UNSAFE_QUEUE_LOCK'):
        with exclusive(tmp_path):
            pytest.fail('shared inode accepted')
    assert target.read_bytes() == b''
