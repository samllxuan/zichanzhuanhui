"""Read run-specific approval holds and end the owning local lease on a hold."""
import os
import threading

if __package__:
    from .repaint_cleanup import read_record
    from .repaint_lock import acquire
else:
    from repaint_cleanup import read_record
    from repaint_lock import acquire


def admin_hold(folder, environment, project, run):
    for name in ("approval-block.json", "dispatch.json"):
        path = folder / name
        if not path.is_file():
            continue
        record = read_record(path)
        if (record.get("environment"), record.get("projectId"), record.get("runId")) != (environment, project, run):
            continue
        if record.get("status") == "blocked" and record.get("adminReviewRequired") is True:
            return {"reason": "awaiting-admin-review", "record": str(path)}
    return None


def lock_held(path):
    try:
        with path.open("r+b") as stream:
            acquire(stream, wait=False)
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    return False


def wait_for_release(folder, environment, project, run, stdin_fd, *, interval=2):
    """Wait for normal Enter/EOF, or an approval hold for this exact lease."""
    finished = threading.Event()
    fd = os.dup(stdin_fd)

    def read_terminal():
        # Use raw descriptor reads. A daemon blocked on Python's buffered stdin
        # could deadlock interpreter shutdown when the owner exits on a hold.
        try:
            while True:
                data = os.read(fd, 256)
                if not data or b"\n" in data or b"\r" in data:
                    break
        except OSError:
            pass  # Terminal was closed.
        finally:
            os.close(fd)
            finished.set()

    threading.Thread(target=read_terminal, daemon=True).start()
    while not finished.wait(interval):
        try:
            if (admin_hold(folder, environment, project, run)
                    and not any(lock_held(path) for path in (folder / "upload-locks").glob("*.lock"))):
                return "awaiting-admin-review"
        except (OSError, ValueError):
            # Older dispatch writers may briefly expose an incomplete record.
            continue
    return "terminal-closed"
