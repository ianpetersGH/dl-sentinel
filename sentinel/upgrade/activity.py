"""Cross-process exclusion for the updater and journal clearing.

The lock file is permanent install state. Never unlink it: another process
could then lock a different inode. The OS releases the lock on process exit.
"""

import errno
import os
from contextlib import contextmanager
from pathlib import Path


class UpdaterBusy(RuntimeError):
    pass


@contextmanager
def updater_lock(install):
    path = Path(install) / "updater" / "activity.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        if path.stat().st_size == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise UpdaterBusy("An updater is running; journal not cleared.") from exc
            raise
        try:
            yield
        finally:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
