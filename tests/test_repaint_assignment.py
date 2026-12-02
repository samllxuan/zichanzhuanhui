import copy
import io
import json
import os
import tempfile
import unittest
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import requests

from scripts import repaint_queue
from scripts.repaint_cleanup import read_record
from scripts.repaint_assignment import Assignment
from scripts.repaint_delivery import PlatformError, write_record
from test_repaint_artwork import Studio


class AssignedWorkerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project, self.seed, self.next_run = [str(uuid4()) for _ in range(3)]
        self.api = Studio(self.root / "runs")
        self.api.dispatch("A", "B")
        self.api.task.update(runId=self.seed, total=2, done=0, status=1)
        for row in self.api.task["items"]:
            row["type"] = "scene"
        for row in self.api.items.values():
            row.update(type="scene", scene={"timeOfDay": "白天"})
        self.assignment = Assignment(self.root / "runs", self.project, self.seed)
        self.owner = {"environment": "prod", "projectId": self.project, "runId": self.seed, "threadId": "worker"}
        write_record(self.assignment.folder / "dispatch.json", self.owner)
        self.writes = []
        self.enterContext(patch.dict(os.environ, CODEX_THREAD_ID="worker"))
        self.enterContext(patch.object(repaint_queue, "ROOT", self.root))
        self.credentials = self.enterContext(patch.object(repaint_queue, "configuration", return_value={
            "REPAINT_API_BASE_URL": repaint_queue.settings["prod"]["assigned_api_base"], "REPAINT_API_KEY": "dummy"}))
        self.enterContext(patch.object(repaint_queue.Queue, "request", side_effect=self.transport))
        self.enterContext(patch.object(repaint_queue, "project_slot", return_value=nullcontext(True)))

    def transport(self, path, method="GET", **options):
        path = path.replace("/projects/" + self.project, "/projects/p")
        if method != "GET":
            self.writes.append((method, path))
        if path == "/projects/p/asset-links":
            body = options["json"]
            self.assertEqual(body["runId"], self.seed)
            self.assertEqual(body["groups"], [{"assetIds": ["A", "B"]}])
            preview = body["dryRun"]
            if not preview:
                for a in "AB":
                    self.api.items[a].update(linkGroupId="g", linkGroupMembers=list("AB"))
                self.api.task["items"] = [dict(self.api.task["items"][0], memberIds=list("AB"))]
                self.api.task.update(total=1, runId=self.next_run)
            return {"dryRun": preview, "previousRunId": self.seed, "runId": self.seed if preview else self.next_run,
                    "status": 1, "done": 0, "total": 1, "skipped": [], "linked": [
                        {"assetId": "A", "assetIds": list("AB"), "linkGroupId": "g", "propagatedAssetIds": []}]}
        reply = self.api.request(path.replace("/runs/" + self.next_run + "/", "/runs/r/"), method, **options)
        if path.endswith("/candidates"):
            self.api.task["done"] = 1
            reply["runId"] = self.next_run
        if reply.get("projectId") == "p":
            reply["projectId"] = self.project
        return reply

    def run_command(self, *args, scoped=True):
        scope = ["--assigned-run", self.seed] if scoped else []
        output = io.StringIO()
        with patch("sys.argv", ["queue", "--env", "prod", *scope, *map(str, args)]), redirect_stdout(output):
            repaint_queue.main()
        return json.loads(output.getvalue())

    def capture(self):
        self.run_command("capture-dispatch", self.project, self.seed, scoped=False)

    def test_dispatch_presents_only_traceable_user_message_references(self):
        self.capture()
        owner = dict(self.owner, authorizationThreadId=str(uuid4()), authorizationTurnId=str(uuid4()),
                     authorizationMessageId="legacy-display-id")
        for canonical in (None, "legacy-display-id", str(uuid4())):
            with self.subTest(canonical=canonical):
                write_record(self.assignment.folder / "dispatch.json", dict(owner, authorizationUserItemId=canonical))
                task = self.run_command("assigned-task", self.project, self.seed, scoped=False)
                if canonical and canonical != "legacy-display-id":
                    self.assertEqual(task["authorizationSource"], {"threadId": owner["authorizationThreadId"],
                                     "turnId": owner["authorizationTurnId"], "userMessageId": canonical})
                else:
                    self.assertIsNone(task["authorizationSource"])

    def test_scoped_commands_from_dispatch_to_verified_main_image(self):
        self.capture()
        with patch.object(repaint_queue, "configuration", side_effect=AssertionError("read credentials")):
            task = self.run_command("assigned-task", self.project, self.seed, scoped=False)
        self.assertEqual(task["total"], 2)
        plan = self.assignment.folder / "plan.json"
        write_record(plan, {"environment": "prod", "projectId": self.project, "runId": self.seed,
                            "groups": [{"assetIds": list("AB")}]})
        result = self.run_command("prepare-links", self.project, plan, "--repaint")
        self.assertEqual(result["dispatch"]["runId"], self.next_run)
        with patch("sys.stdin") as stdin, patch("scripts.repaint_approval.wait_for_release",
                                                return_value="terminal-closed"):
            stdin.isatty.return_value = True
            self.assertTrue(self.run_command("start", self.project, self.next_run, "--no-deliver")["working"])
        work = self.assignment.folder.parent / self.next_run
        self.assertEqual(read_record(work / "start-receipt.json")["runId"], self.next_run)
        group, = self.run_command("group-inputs", self.project)["items"]
        image = self.assignment.folder / "image.png"
        image.write_bytes(b"\x89PNG\r\n\x1a\nfixture")
        accepted = self.run_command("accept-group", self.project, group["inputId"], image)
        self.assertNotIn("delivery", accepted)
        # A legacy worker without the assigned prefix or optional flags must
        # reach the same local-only boundary, including when resuming a lease.
        self.run_command("accept-group", self.project, group["inputId"], image, scoped=False)
        with patch("sys.stdin") as stdin, patch("scripts.repaint_approval.wait_for_release",
                                                return_value="terminal-closed") as wait:
            stdin.isatty.return_value = True
            self.assertTrue(self.run_command("start", self.project, self.next_run, scoped=False)["working"])
            wait.assert_called_once()
        self.run_command("resume-uploads", self.project, self.next_run, scoped=False)
        item, = self.run_command("task-inputs", self.project, self.next_run)["items"]
        self.assertEqual(item["preparedSha256"], accepted["sha256"])
        self.assertEqual(item["memberIds"], ["A", "B"])
        self.assertFalse(self.api.uploads)
        batch = ["deliver-groups", self.project, self.next_run, "--image"]
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            self.run_command(*batch[:-1])
        with self.assertRaisesRegex(ValueError, "代表项"):
            self.run_command(*batch, "B=" + accepted["sha256"])
        self.assertTrue(self.run_command(*batch, "A=" + "0" * 64)["skipped"])
        self.assertEqual(self.api.uploads, [])
        self.assertTrue(self.run_command(*batch, "A=" + accepted["sha256"])["delivered"][0]["done"])
        self.run_command(*batch, "A=" + accepted["sha256"])
        self.assertTrue(self.run_command("verify-uploads", self.project, self.next_run)["complete"])
        self.assertEqual(self.api.uploads, ["A"])
        queue = repaint_queue.AssignedQueue(self.credentials.return_value, self.assignment, "deliver-groups",
                                            self.assignment.snapshot())
        queue.delivery_images = {"A": accepted["sha256"]}
        target = f"/repaint/projects/{self.project}/runs/{self.next_run}/assets/A/candidates"
        with self.assertRaisesRegex(ValueError, "摘要"):
            queue.request(target, "POST", params={"setAsPrimary": "true"}, data=b"\x89PNG\r\n\x1a\nother")
        write_record(work / "scope.json", {"excludedAssetIds": ["B"]})
        with self.assertRaises(ValueError):
            queue.request(target, "POST", params={"setAsPrimary": "true"}, data=image.read_bytes())
        self.assertEqual(self.api.uploads, ["A"])

    def test_other_thread_and_hold_stop_before_credentials(self):
        self.capture()
        self.credentials.reset_mock()
        with patch.dict(os.environ, CODEX_THREAD_ID="other"), self.assertRaisesRegex(ValueError, "窗口"):
            self.run_command("group-inputs", self.project)
        write_record(self.assignment.folder / "scope.json", {"hold": True})
        with self.assertRaisesRegex(ValueError, "暂停"):
            self.run_command("group-inputs", self.project)
        self.credentials.assert_not_called()
        self.assertFalse(self.writes)

    def test_replacement_and_changed_members_do_not_start(self):
        self.capture()
        before = copy.deepcopy(self.api.task)
        self.api.task["runId"] = self.next_run
        with self.assertRaisesRegex(ValueError, "轮次"):
            self.run_command("group-inputs", self.project)
        self.api.task = before
        self.api.task["items"][1].update(assetId="C", memberIds=["C"])
        with self.assertRaisesRegex(ValueError, "成员"):
            self.run_command("group-inputs", self.project)
        with self.assertRaisesRegex(ValueError, "成员"):
            self.capture()
        self.assertFalse(self.writes)

    def test_wrong_host_and_input_outside_assignment_are_rejected(self):
        self.capture()
        self.credentials.return_value["REPAINT_API_BASE_URL"] = "https://example.invalid/api/open/v1"
        with self.assertRaisesRegex(ValueError, "地址"):
            self.run_command("group-inputs", self.project)
        self.credentials.return_value["REPAINT_API_BASE_URL"] = repaint_queue.settings["prod"]["assigned_api_base"]
        with self.assertRaisesRegex(ValueError, "目录"):
            self.run_command("accept-group", self.project, "a" * 64, self.root / "foreign.png")
        self.assertFalse(self.writes)

    def test_failed_detail_skips_one_project_but_global_rate_limit_stops_scan(self):
        rows = [{"projectId": "old", "name": "old", "repaintStatus": 3},
                {"projectId": "new", "name": "new", "repaintStatus": 1}]
        marker = self.api.workdir("old", "old-run") / "started"
        marker.parent.mkdir(parents=True)
        marker.touch()
        with patch.object(self.api, "pages", return_value=rows):
            with patch.object(self.api, "detail", side_effect=requests.ConnectionError("timeout")):
                result = self.api.pending()
            self.assertEqual(result["pending"], [{"projectId": "new", "name": "new"}])
            self.assertEqual(result["unavailableProjects"][0]["projectId"], "old")
            self.assertFalse(result["resume"])
            with patch.object(self.api, "detail", side_effect=PlatformError("rate limit", 429)):
                with self.assertRaises(PlatformError):
                    self.api.pending()
