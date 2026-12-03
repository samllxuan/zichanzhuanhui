"""Read run-specific approval holds and end the owning local lease on a hold."""
import json
import os
import threading
from pathlib import Path
from uuid import UUID

if __package__:
    from .repaint_cleanup import read_record
    from .repaint_lock import acquire
else:
    from repaint_cleanup import read_record
    from repaint_lock import acquire


def window_review(thread_id, sessions=None):
    """Read the last applied settings, independently of project defaults and dispatch text."""
    unknown = {"threadId": thread_id, "reviewer": "unknown"}
    if not thread_id:
        return unknown
    try:
        if str(UUID(thread_id)) != thread_id:
            return unknown
        if sessions is None:
            sessions = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
        files = sorted(sessions.glob(f"*/*/*/rollout-*-{thread_id}.jsonl"))
        if len(files) != 1:
            return unknown
        latest = unknown
        with files[0].open("rb") as stream:
            for line in stream:
                prefix = line[:200]
                if b'"turn_context"' not in prefix and b'"thread_settings_applied"' not in prefix:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue  # A running window can be appending the last line.
                payload = event.get("payload") or {}
                if event.get("type") == "turn_context":
                    settings = payload
                elif (payload.get("type") == "thread_settings_applied" and payload.get("thread_id") == thread_id):
                    settings = payload.get("thread_settings") or {}
                else:
                    continue
                reviewer = settings.get("approvals_reviewer")
                latest = {"threadId": thread_id, "reviewer": reviewer or "unknown",
                          "approvalPolicy": settings.get("approval_policy"), "observedAt": event.get("timestamp")}
        return latest
    except (ValueError, OSError):
        return unknown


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
