import contextlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from scripts import repaint_approval, repaint_queue
from scripts.repaint_delivery import write_record, upload_lock


class ApprovalHoldTests(unittest.TestCase):
    def test_window_review_follows_applied_settings_and_ignores_quoted_content(self):
        thread = str(uuid4())
        folder = self.root / "2026" / "12" / "03"
        folder.mkdir(parents=True)
        path = folder / ("rollout-example-" + thread + ".jsonl")
        def record(kind, payload):
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"timestamp": "now", "type": kind, "payload": payload}) + "\n")
        record("turn_context", {"approval_policy": "on-request", "approvals_reviewer": "user"})
        self.assertEqual(repaint_approval.window_review(thread, self.root)["reviewer"], "user")
        record("event_msg", {"type": "thread_settings_applied", "thread_id": thread,
                             "thread_settings": {"approval_policy": "on-request", "approvals_reviewer": "auto_review"}})
        record("response_item", {"text": "turn_context", "approvals_reviewer": "user"})
        self.assertEqual(repaint_approval.window_review(thread, self.root)["reviewer"], "auto_review")
        self.assertEqual(repaint_approval.window_review(str(uuid4()), self.root)["reviewer"], "unknown")
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.object(repaint_queue, "ROOT", self.root))
        self.enterContext(patch.dict(repaint_queue.settings["prod"], assigned_api_base="https://example.invalid"))
        self.queue = repaint_queue.Queue({"REPAINT_API_BASE_URL": "https://example.invalid",
                                        "REPAINT_API_KEY": "dummy", "REPAINT_ENVIRONMENT": "prod"})
        self.folder = self.queue.workdir("p", "r")
        self.folder.mkdir(parents=True)
        self.block = {"environment": "prod", "projectId": "p", "runId": "r",
                      "status": "blocked", "adminReviewRequired": True}

    def test_owner_releases_both_locks_after_last_active_upload_without_input(self):
        child = """
import pathlib, sys
from scripts import repaint_approval, repaint_queue
from scripts.repaint_lock import acquire
root, run = map(pathlib.Path, sys.argv[1:])
repaint_queue.ROOT = root
repaint_queue.MAX_ACTIVE_PROJECTS = 1
with (run / 'worker.lock').open('a+b') as worker, repaint_queue.project_slot() as available:
    assert available
    acquire(worker, wait=False)
    (run / 'ready').touch()
    reason = repaint_approval.wait_for_release(run, 'prod', 'p', 'r', sys.stdin.fileno(), interval=.05)
print(reason, flush=True)
"""
        self.enterContext(patch.object(repaint_queue, "MAX_ACTIVE_PROJECTS", 1))
        with subprocess.Popen([sys.executable, "-X", "utf8", "-B", "-c", child, str(self.root), str(self.folder)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
            try:
                for _ in range(100):
                    if (self.folder / "ready").exists() or process.poll() is not None:
                        break
                    time.sleep(.05)
                self.assertTrue(repaint_approval.lock_held(self.folder / "worker.lock"))
                with repaint_queue.project_slot() as free:
                    self.assertFalse(free)
                write_record(self.folder / "approval-block.json", dict(self.block, runId="previous"))
                time.sleep(.15)
                self.assertIsNone(process.poll())
                with upload_lock(self.folder, "asset"):
                    write_record(self.folder / "approval-block.json", self.block)
                    time.sleep(.15)
                    self.assertIsNone(process.poll())
                self.assertEqual(process.wait(timeout=8), 0)
                self.assertEqual(process.stdout.read().strip(), b"awaiting-admin-review")
                self.assertFalse(repaint_approval.lock_held(self.folder / "worker.lock"))
                with repaint_queue.project_slot() as free:
                    self.assertTrue(free)
            finally:
                if process.poll() is None:
                    process.kill()

    def test_terminal_eof_releases_without_a_block(self):
        read, write = os.pipe()
        os.close(write)
        with contextlib.ExitStack() as cleanup:
            cleanup.callback(os.close, read)
            result = repaint_approval.wait_for_release(self.folder, "prod", "p", "r", read, interval=.05)
        self.assertEqual(result, "terminal-closed")

    def test_matching_hold_blocks_dispatch_and_transport_but_not_other_runs(self):
        write_record(self.folder / "approval-block.json", self.block)
        (self.folder / "started").touch()
        projects = [{"projectId": "p", "repaintStatus": 3}, {"projectId": "other", "repaintStatus": 1}]
        with patch.object(self.queue, "pages", return_value=projects), patch.object(
                self.queue, "detail", return_value={"status": 3, "runId": "r"}):
            report = self.queue.pending()
        self.assertEqual([r["projectId"] for r in report["pending"]], ["other"])
        self.assertEqual(report["resume"], [])
        self.assertIs(report["waitingForAdmin"][0]["workerLockHeld"], False)
        with self.queue.start("p", "r") as result:
            self.assertEqual(result["reason"], "awaiting-admin-review")
        with patch("requests.request") as transport:
            with self.assertRaisesRegex(ValueError, "管理员"):
                self.queue.request("/repaint/projects/p/runs/r/assets/a/candidates", "POST", data=b"x")
            transport.assert_not_called()
        with patch.object(self.queue, "pages", return_value=[{"projectId": "p", "repaintStatus": 1}]), patch.object(
                self.queue, "detail", return_value={"status": 1, "runId": "new"}):
            self.assertEqual(self.queue.pending()["pending"][0]["projectId"], "p")
        self.queue.check_write_hold("p", "new")

    def test_scheduler_resumes_same_started_run_only_after_both_hold_records_are_resolved(self):
        (self.folder / "started").touch()
        write_record(self.folder / "start-receipt.json", {"environment": "prod", "projectId": "p", "runId": "r",
                     "status": 3, "source": "patch-response", "ownershipConfirmed": True})
        paths = [self.folder / "approval-block.json", self.folder / "dispatch.json"]
        for path in paths:
            write_record(path, self.block)
        resolved = dict(self.block, status="resolved", adminReviewRequired=False)
        projects = [{"projectId": "p", "repaintStatus": 3}]
        with patch.object(self.queue, "pages", return_value=projects), patch.object(
                self.queue, "detail", return_value={"status": 3, "runId": "r"}):
            write_record(paths[0], resolved)
            self.assertEqual(self.queue.pending()["resume"], [])
            write_record(paths[1], resolved)
            report = self.queue.pending()
        self.assertNotIn("waitingForAdmin", report)
        self.assertEqual([row["runId"] for row in report["resume"]], ["r"])
