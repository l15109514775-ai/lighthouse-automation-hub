"""Use the same observer.lock OS protocol as the worker, without a dynamic code import."""
from contextlib import ExitStack, contextmanager
import stat
from pathlib import Path
import os
import threading
from .errors import HubError

_owned = threading.local()


def _require_plain_path(path):
    for part in (path, *path.absolute().parents):
        if part.is_symlink() or (os.name == 'nt' and part.is_junction()):
            raise OSError('UNSAFE_QUEUE_LOCK')


@contextmanager
def _file_lock(directory):
    """The descriptor owns the lock until close, even when the job raises."""
    path = directory / 'observer.lock'
    _require_plain_path(path)
    directory.mkdir(parents=True, exist_ok=True)
    _require_plain_path(path)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    fd = os.open(path, flags, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not os.path.samestat(info, path.lstat()):
            raise OSError('UNSAFE_QUEUE_LOCK')
        if os.name == 'nt':
            import msvcrt
            if not info.st_size:
                os.write(fd, b'0')
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            try:
                yield
            finally:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextmanager
def exclusive(path):
    """Use the existing OS lock and record ownership for forced recovery.

    The proof is thread/process local; a sibling thread or fork cannot borrow it.
    The lockfile is never deleted (which would create two independent inodes).
    """
    key = (os.getpid(), str(Path(path).resolve()))
    with _file_lock(Path(path)):
        owned = getattr(_owned, 'paths', None)
        if owned is None:
            owned = _owned.paths = set()
        owned.add(key)
        try:
            yield
        finally:
            owned.discard(key)


def require_queue_lock(store, queue):
    if queue not in ('tweet', 'video', 'system', 'moderation'):
        raise RuntimeError('QUEUE_LOCK_SCOPE_INVALID')
    key = (os.getpid(), str((Path(store.path).parent / 'locks' / queue).resolve()))
    if key not in getattr(_owned, 'paths', set()):
        raise RuntimeError('QUEUE_LOCK_REQUIRED')


@contextmanager
def resource_guard(*paths):
    with ExitStack() as stack:
        try:
            for path in paths:
                stack.enter_context(exclusive(path))
        except OSError:
            raise HubError('HEAVY_RESOURCE_BUSY', retryable=True) from None
        yield
