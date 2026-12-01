"""Hold an exclusive lock on a dedicated lock file until the caller closes it."""
import os

if os.name == "nt":
    import errno
    import msvcrt
    import time

    def acquire(stream, *, wait=True):
        # Windows locks a byte range, including on an empty file.
        stream.seek(0)
        while True:
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError as exc:
                if exc.errno != errno.EACCES:
                    raise
                if not wait:
                    raise BlockingIOError(errno.EAGAIN, "lock is held") from exc
                time.sleep(0.1)
else:
    import fcntl

    def acquire(stream, *, wait=True):
        flags = fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB
        fcntl.flock(stream, flags)
