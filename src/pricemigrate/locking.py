"""Process locks released automatically on close or process exit."""
import errno
import os
import time
from pathlib import Path


def acquire(path: Path, timeout: float = 0) -> int:
    """Return an open, locked descriptor. Only launchers wait for a competing lock."""
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    # Windows permits locking a byte beyond EOF. Never seek this descriptor.
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if time.monotonic() >= deadline:
                    raise BlockingIOError("Lock already held") from exc
                time.sleep(0.1)
    except BaseException:
        os.close(fd)
        raise
