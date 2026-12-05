"""Approval boundaries exercised with synthetic runs and an in-memory platform."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import requests

from scripts import repaint_approval as approval, repaint_delivery as delivery, repaint_queue as platform
from test_repaint_artwork import Studio
from test_repaint_delivery import PNG, DIGEST


def denial(project, run, members=("A", "B"), digest=DIGEST, scope="batch"):
    record = {"environment": "prod", "projectId": project, "runId": run, "decisionScope": scope,
              "stage": "command-approval-denied", "processStarted": False,
              "decisionSource": {k: str(uuid4()) for k in ("threadId", "turnId", "itemId")},
              "denialReason": "模拟系统决定"}
    if scope == "batch":
        record.update(operation=approval.UPLOAD, destination="https://api.example.invalid/v1",
                      groups=[{"assetId": members[0], "memberIds": list(members), "sha256": digest}])
    return record


class DecisionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.q = Studio(Path(self.tmp.name))
        self.q.environment, self.q.base = "prod", "https://api.example.invalid/v1"
        self.q.org, self.q.operator = "fixture", "test"
        self.q.dispatch("AB", "C")
        self.work = self.q.workdir("p", "r")
        self.work.mkdir(parents=True)
        self.open_run("r")
        self.picture = self.work / "input.png"
        self.picture.write_bytes(PNG)
        for asset, other in (("A", "B"), ("B", "A")):
            self.q.items[asset].update(linkGroupId="group", linkGroupMembers=[other])

    def open_run(self, run):
        folder = self.q.workdir("p", run)
        delivery.write_record(folder / "start-receipt.json", {"environment": "prod", "projectId": "p",
                              "runId": run, "status": 3, "ownershipConfirmed": True})
        (folder / "started").touch()

    def deny(self, run="r", scope="batch", members=("A", "B"), digest=DIGEST):
        record = denial("p", run, members, digest, scope)
        approval.record_denial(self.q.workdir("p", run), "prod", "p", run, record)
        return record

    def poll(self):
        return self.q.pending()

    def test_independent_groups_and_rounds_remain_dispatchable(self):
        self.deny()
        for run in ("r", "successor"):
            self.q.task["runId"] = run
            self.open_run(run)
            for tick in range(2):
                report = self.poll()
                self.assertNotIn("waitingForAdmin", report)
                plan = report["resume"][0]["approvalWork"]
                self.assertEqual(plan["eligibleRepresentatives"], ["C"])
                self.assertEqual([i["assetId"] for i in plan["heldUploads"]], ["A"])
            with self.q.start("p", run, deliver_ready=False) as lease:
                self.assertTrue(lease["working"])
        self.q.task["items"] = self.q.task["items"][1:]
        self.assertTrue(self.poll()["resume"])
        self.assertFalse(self.q.uploads)

    def test_linked_legacy_copy_in_successor_and_separate_decision(self):
        original = self.deny(run="earlier")
        legacy = {"environment": "prod", "projectId": "p", "runId": "r", "status": "blocked",
                  "stage": "local-dispatch-hold", "decisionStage": original["stage"],
                  "decisionSource": original["decisionSource"], "denialReason": original["denialReason"]}
        delivery.write_record(self.work / "approval-block.json", legacy)
        plan = self.poll()["resume"][0]["approvalWork"]
        self.assertEqual(plan["eligibleRepresentatives"], ["C"])
        with self.q.start("p", "r", deliver_ready=False) as lease:
            self.assertTrue(lease["working"])
        with patch("requests.request") as http:
            http.return_value.status_code = 200
            http.return_value.json.return_value = {}
            for representative in ("A", "C"):
                route = f"/repaint/projects/p/runs/r/assets/{representative}/candidates"
                if representative == "A":
                    with self.assertRaises(approval.LocalHold):
                        platform.Queue.request(self.q, route, "POST", data=PNG)
                else:
                    platform.Queue.request(self.q, route, "POST", data=PNG)
            self.assertEqual(http.call_count, 1)
        self.deny(members=("C",))
        with self.assertRaises(approval.LocalHold):
            self.q.check_write_hold("p", "r", operation=approval.UPLOAD, members=["C"], digest=DIGEST)
        self.assertNotIn("C", self.poll()["resume"][0]["approvalWork"]["eligibleRepresentatives"])

    def test_conflicting_copy_even_with_same_source_stays_held(self):
        original = self.deny()
        for changed in ({"operation": "start"}, {"denialReason": "another decision"},
                        {"decisionScope": "project"}, {"processStarted": True}, {"decisionStage": "platform-error"}):
            with self.subTest(changed=changed):
                delivery.write_record(self.work / "approval-block.json", {
                    "environment": "prod", "projectId": "p", "runId": "r", "status": "blocked",
                    "decisionSource": original["decisionSource"], **changed})
                with self.assertRaises(approval.LocalHold):
                    self.q.check_write_hold("p", "r", operation=approval.UPLOAD, members=["C"], digest=DIGEST)

    def test_scope_in_a_mutable_summary_alone_cannot_release_other_items(self):
        delivery.write_record(self.work / "approval-block.json", dict(denial("p", "r"), status="blocked"))
        with self.assertRaises(approval.LocalHold) as hold:
            self.q.check_write_hold("p", "r", operation=approval.UPLOAD, members=["C"], digest=DIGEST)
        self.assertIn("linked original denial", hold.exception.hold["missingEvidence"])

    def test_same_effect_with_different_window_representative_and_batch_id(self):
        self.deny(run="older")
        self.q.dispatch("BC")
        self.enterContext(patch.object(platform.artwork, "ready_uploads", return_value=[
            {"assetId": "B", "sha256": DIGEST, "memberIds": ["B", "C"]}]))
        for owner in ("old-window", "replacement"):
            with patch.dict(os.environ, CODEX_THREAD_ID=owner):
                with self.assertRaises(approval.LocalHold):
                    self.q.check_write_hold("p", "r", operation=approval.UPLOAD, members=["B", "C"], digest=DIGEST)
                report = self.poll()
                self.assertFalse(report["resume"])
                self.assertEqual(report["waitingForAdmin"][0]["originRunId"], "older")
        # Independent scope and content are eligible for a fresh runtime request.
        self.q.check_write_hold("p", "r", operation=approval.UPLOAD, members=["C"], digest=DIGEST)
        self.q.check_write_hold("p", "r", operation=approval.UPLOAD, members=["B"], digest="2"*64)

    def test_final_transport_rechecks_actual_png_and_live_members(self):
        self.deny(run="older")
        self.q.org, self.q.operator = "fixture", "test"
        route = "/repaint/projects/p/runs/r/assets/A/candidates"
        with patch("requests.request") as http:
            http.return_value.status_code = 200
            http.return_value.json.return_value = {}
            with self.assertRaises(approval.LocalHold):
                platform.Queue.request(self.q, route, "POST", data=PNG, params={"setAsPrimary": "true"})
            http.assert_not_called()
            platform.Queue.request(self.q, route.replace("/A/", "/C/"), "POST", data=PNG, params={"setAsPrimary": "true"})
            self.assertEqual(http.call_count, 1)

    def test_denial_arriving_during_readback_stops_the_post(self):
        self.deny(members=("C",))
        original = self.q.request
        def read_then_deny(path, method="GET", **options):
            reply = original(path, method, **options)
            if path.endswith("/assets/A"):
                self.deny()
            return reply
        with patch.object(self.q, "request", side_effect=read_then_deny), patch("requests.request") as http:
            with self.assertRaises(approval.LocalHold):
                platform.Queue.request(self.q, "/repaint/projects/p/runs/r/assets/A/candidates", "POST", data=PNG)
            http.assert_not_called()

    def test_project_run_destination_and_environment(self):
        self.deny(scope="run")
        self.q.check_write_hold("p", "next", operation=approval.UPLOAD, members=["A"], digest=DIGEST)
        with self.assertRaises(approval.LocalHold):
            self.q.check_write_hold("p", "r")
        self.deny(scope="project")
        with self.assertRaises(approval.LocalHold):
            self.q.check_write_hold("p", "next")
        self.q.check_write_hold("different-project", "r")
        self.q.environment = "test"
        self.q.check_write_hold("p", "r")
        q = self.q
        q.environment = "prod"
        separate = denial("p", "earlier")
        folder = q.workdir("p", "earlier")
        approval.record_denial(folder, "prod", "p", "earlier", separate)
        records = [r for r in approval.decisions(folder.parent, "prod", "p") if r["runId"] == "earlier"]
        check = dict(operation=approval.UPLOAD, members=["A"], digest=DIGEST)
        self.assertTrue(approval.restriction(records, "next", "https://API.EXAMPLE.INVALID:443/v1/", **check))
        self.assertIsNone(approval.restriction(records, "next", "https://other.invalid/v1", **check))

    def test_unscoped_legacy_denial_reports_missing_evidence(self):
        delivery.write_record(self.work / "approval-block.json", {"environment": "prod", "projectId":"p",
            "runId":"r", "status":"blocked", "adminReviewRequired":True})
        hold = self.poll()["waitingForAdmin"][0]
        self.assertIn("decisionScope", hold["missingEvidence"])
        self.assertEqual(hold["stage"], "local-dispatch-hold")
        with self.assertRaises(approval.LocalHold):
            self.q.check_write_hold("p", "successor", operation=approval.UPLOAD, members=["C"], digest=DIGEST)

    def test_decision_is_idempotent_and_cannot_grant_approval(self):
        record = self.deny()
        folder = self.work
        approval.record_denial(folder, "prod", "p", "r", record)
        with self.assertRaises(ValueError):
            approval.record_denial(folder, "prod", "p", "r", dict(record, groups=[]))
        with self.assertRaises(ValueError):
            approval.record_denial(folder, "prod", "p", "r", dict(record, stage="approved"))
        with self.assertRaisesRegex(ValueError, "原始决定"):
            approval.record_denial(folder, "prod", "p", "r", dict(record, denialReason="different"))
        self.assertEqual(len(list((folder / "approval-denials").glob("*.json"))), 1)

    def test_registration_cli_requires_bound_owner_and_matching_environment(self):
        project, run, owner = (str(uuid4()) for _ in range(3))
        root = Path(self.tmp.name)
        for environment in ("test", "prod"):
            folder = root / platform.settings[environment]["runs_directory"] / project / "auto" / run
            record = dict(denial(project, run), environment=environment)
            record["decisionSource"]["threadId"] = owner
            delivery.write_record(folder / "dispatch.json", {"environment": environment, "projectId": project,
                                                            "runId": run, "threadId": owner})
            input_file = root / "decision.json"
            delivery.write_record(input_file, record)
            args = ["queue", "--env", environment, "--assigned-run", run, "record-denial", project, run, str(input_file)]
            with patch.object(platform, "ROOT", root), patch.object(sys, "argv", args), patch.dict(
                    os.environ, CODEX_THREAD_ID=owner), contextlib.redirect_stdout(io.StringIO()) as output:
                platform.main()
                receipt = json.loads(output.getvalue())
                self.assertEqual(receipt["stage"], "command-approval-denied")
                self.assertIs(receipt["processStarted"], False)
                with patch.dict(os.environ, CODEX_THREAD_ID=str(uuid4())), self.assertRaises(ValueError):
                    platform.main()

    def test_mixed_batch_rejected_before_first_post(self):
        self.deny()
        self.q.task["items"].reverse()  # The independent group appears first.
        with patch.object(platform.artwork, "check_access"), self.assertRaises(approval.LocalHold):
            platform.artwork.deliver_groups(self.q, "p", "r", images={"C": DIGEST, "A": DIGEST})
        self.assertEqual(self.q.uploads, [])

    def test_preflight_get_failure_is_not_an_upload_error(self):
        self.deny(members=("C",))
        with patch.object(self.q, "detail", side_effect=requests.Timeout()), patch("requests.request") as transport:
            with self.assertRaises(approval.LocalHold) as failure:
                platform.Queue.request(self.q, "/repaint/projects/p/runs/r/assets/A/candidates",
                                       "POST", params={"setAsPrimary": "true"}, data=PNG)
            self.assertEqual(failure.exception.hold["stage"], "local-dispatch-hold")
            self.assertIs(failure.exception.hold["uploadSent"], False)
            transport.assert_not_called()

    def test_platform_error_is_distinct_from_a_runtime_refusal(self):
        transport = self.q.request
        def reject(path, method="GET", **options):
            if method == "POST":
                raise delivery.PlatformError("platform rejected the upload", 403)
            return transport(path, method, **options)
        with patch.object(self.q, "request", side_effect=reject), self.assertRaises(ValueError):
            self.q.deliver("p", "r", "A", self.picture)
        stages = approval.upload_stages(self.work, "p", "r")
        self.assertEqual(stages, [{"assetId": "A", "stage": "platform-error", "platformStatus": 403}])
        self.assertEqual(approval.decisions(self.work.parent, "prod", "p"), [])

    def test_lost_response_checks_members_before_sending_remaining_group(self):
        # A commits. The process dies before receiving a receipt. C hasn't been sent.
        transport = self.q.request
        def interrupt(path, method="GET", **options):
            result = transport(path, method, **options)
            if method == "POST" and path.endswith("/candidates"):
                raise SystemExit("simulated interruption")
            return result
        with patch.object(self.q, "request", side_effect=interrupt), self.assertRaises(SystemExit):
            self.q.deliver("p", "r", "A", self.picture)
        self.assertEqual(self.q.uploads, ["A"])
        self.deny(members=("unrelated",))
        delivery.write_record(self.work / "upload-pending" / delivery.record_name("C"),
                              {"projectId":"p","runId":"r","assetId":"C","sha256":DIGEST,"file":self.picture.name,"attempts":0})
        self.q.items["B"]["primaryImage"]["url"] = "https://media.invalid/stale"
        with patch.object(delivery, "media_digest", side_effect=lambda url: "mismatch" if url.endswith("/stale") else DIGEST):
            self.assertTrue(delivery.resume_uploads(self.q, "p", "r")["issues"])
            self.assertEqual(self.q.uploads, ["A"])
            self.q.items["B"]["primaryImage"]["url"] = "https://media.invalid/new"
            self.assertFalse(delivery.resume_uploads(self.q, "p", "r")["issues"])
            self.assertTrue(delivery.verify_uploads(self.q, "p", "r")["complete"])
            self.poll()
            delivery.resume_uploads(self.q, "p", "r")
        self.assertEqual(self.q.uploads, ["A", "C"])
        self.q.items["B"]["primaryImage"]["url"] = ""
        self.assertFalse(delivery.verify_uploads(self.q, "p", "r")["complete"])
