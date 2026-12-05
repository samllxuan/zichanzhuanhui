import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import UUID

import requests

from scripts import repaint_approval as approval, repaint_artwork as artwork, repaint_claim as claim, repaint_pending as pending
from scripts.repaint_cleanup import read_record
from scripts.repaint_delivery import PlatformError
from scripts.repaint_queue import Queue
from scripts.repaint_settings import settings
from test_repaint_artwork import Studio
from test_repaint_delivery import PNG
from test_upload_decisions import denial


class ClaimProtocolTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.api = Studio(self.root / "server")
        self.api.dispatch("A", "B", "C")
        self.api.task.update(status=1, total=3, done=0)
        self.request_id = None
        self.lose_claim = self.lose_start = self.change_manifest = False
        self.reject_preview = False
        self.attempts = []
        self.queue = self.machine("first")
        self.enterContext(patch("scripts.repaint_queue.requests.request", side_effect=self.respond))
        self.enterContext(patch("scripts.repaint_queue.project_slot", return_value=nullcontext(True)))

    def machine(self, directory):
        q = Queue({"REPAINT_ENVIRONMENT": "test", "REPAINT_API_BASE_URL": settings["test"]["assigned_api_base"],
                   "REPAINT_API_KEY": "test-fixture"})
        q.runs_dir = self.root / directory
        return q

    def respond(self, method, url, *, headers, **options):
        path = url.removeprefix(self.queue.base)
        current = self.api.task
        run, status = current["runId"], current["status"]
        token_valid = headers.get("X-Repaint-Claim-Token") == "test-proof"
        if "json" in options:
            self.assertEqual(headers["Content-Type"], "application/json")
        if path.endswith("/claim") and method == "POST":
            key = headers["Idempotency-Key"]
            self.assertEqual(UUID(key).version, 4)
            self.attempts.append(key)
            if status == 1:
                self.request_id = key
                current["status"] = 4
            if self.request_id != key:
                raise PlatformError("REPAINT_CLAIM_CONFLICT", 409)
            if self.lose_claim:
                self.lose_claim = False
                raise requests.Timeout()
            result = {"runId": run, "status": current["status"], "claimToken": "test-proof"}
        elif path == claim.route("p", run):
            result = {"runId": run, "status": status, "claimId": "claim" if status != 1 else None,
                      "owned": token_valid and status != 1, "manifestToken": "test-manifest" if token_valid else None}
        elif path == "/projects/p" and method == "PATCH":
            self.assertTrue(token_valid)
            self.assertEqual(options["json"], {"runId": run, "repaintStatus": 3, "manifestToken": "test-manifest"})
            if self.change_manifest:
                self.change_manifest = False
                raise PlatformError("REPAINT_MANIFEST_CHANGED", 409)
            current["status"] = 3
            if self.lose_start:
                raise requests.Timeout()
            result = {"runId": run, "status": 3}
        elif path == "/projects/p/asset-links" and method == "POST":
            body = options["json"]
            self.assertTrue(token_valid)
            self.assertEqual((body["runId"], status), (run, 4))
            self.assertEqual(body["groups"], [{"assetIds": ["A", "B"]}])
            if self.reject_preview:
                raise PlatformError("REPAINT_CONFLICT", 409)
            result = {"previousRunId": run, "runId": run, "status": 4, "total": 2, "done": 0,
                      "dryRun": body["dryRun"], "skipped": [],
                      "linked": [{"assetIds": ["A", "B"], "assetId": "B",
                                  "linkGroupId": "group", "propagatedAssetIds": []}]}
            if not body["dryRun"]:
                for asset in "AB":
                    self.api.items[asset].update(linkGroupId="group", linkGroupMembers=["A", "B"])
                self.api.dispatch("BA", "C")
                self.api.task.update(runId="next", status=4, total=2, done=0)
                result["runId"] = "next"
        elif method == "DELETE" and path.startswith("/projects/p/asset-links/"):
            self.assertTrue(token_valid)
            self.assertEqual(headers["X-Repaint-Run-Id"], run)
            self.assertEqual(status, 4)
            for asset in ("A", "B"):
                self.api.items[asset].update(linkGroupId=None, linkGroupMembers=[])
            self.api.dispatch("A", "B", "C")
            self.api.task.update(runId="next", status=4, total=3, done=0)
            result = {"previousRunId": run, "runId": "next", "assetId": path.split("/")[-1]}
        else:
            if method == "POST" and path.endswith("/candidates"):
                self.assertTrue(token_valid)
            result = self.api.request(path, method, **options)
        return Mock(status_code=200, **{"json.return_value": result})

    def plan(self, run, groups):
        return {"environment": "test", "projectId": "p", "runId": run,
                "groups": [{"assetIds": list(g)} for g in groups]}

    def test_claimed_manifest_delivers_independent_batch_with_original_proof(self):
        claim.claim(self.queue, "p", "r")
        pending.regroup(self.queue, "p", self.plan("r", ("A", "B", "C")), False)
        decision = dict(denial("p", "r", members=("A",)), environment="test", destination=self.queue.base)
        approval.record_denial(self.queue.workdir("p", "r"), "test", "p", "r", decision)
        ready = self.queue.pending()["resume"][0]
        self.assertTrue(ready["readyToStart"])
        self.assertEqual(ready["approvalWork"]["eligibleRepresentatives"], ["B", "C"])
        with self.queue.start("p", "r", deliver_ready=False) as lease:
            self.assertTrue(lease["working"])
            params = {"setAsPrimary": "true"}
            route = "/repaint/projects/p/runs/r/assets/{}/candidates"
            with self.assertRaises(approval.LocalHold):
                self.queue.request(route.format("A"), "POST", params=params, data=PNG)
            with self.assertRaises(approval.LocalHold) as denied:
                self.machine("other").request(route.format("B"), "POST", params=params, data=PNG)
            self.assertEqual(denied.exception.hold["reason"], "missing-claim-token")
            receipt = self.queue.request(route.format("B"), "POST", params=params, data=PNG)
            self.assertTrue(receipt["done"])
        self.assertEqual(self.api.uploads, ["B"])

    def test_lost_claim_and_other_machine_with_same_operator(self):
        self.lose_claim = True
        with self.assertRaises(requests.Timeout):
            claim.claim(self.queue, "p", "r")
        q2 = self.machine("second")
        with patch.object(q2, "detail", return_value={"runId": "r", "status": 1}):
            with self.assertRaises(PlatformError):
                claim.claim(q2, "p", "r")
        result = claim.claim(self.queue, "p", "r")
        self.assertTrue(result["owned"])
        self.assertEqual(artwork.costume.project_palette(self.queue, "p"), "redesign")
        self.assertEqual(result["status"], 4)
        self.assertFalse({"claimToken", "requestId", "manifestToken"} & result.keys())
        self.assertEqual(self.attempts[0], self.attempts[2])
        self.assertNotEqual(self.attempts[0], self.attempts[1])
        self.assertFalse(q2.pending().get("prepareLinks"))
        self.assertTrue(self.queue.pending()["prepareLinks"][0]["claimed"])

    def test_start_validates_manifest_and_recovers_lost_response(self):
        claim.claim(self.queue, "p", "r")
        with self.queue.start("p", "r", deliver_ready=False) as lease:
            self.assertEqual(lease["reason"], "awaiting-verified-links")
        pending.regroup(self.queue, "p", self.plan("r", ("A", "B", "C")), False)
        self.assertTrue(self.queue.pending()["resume"][0]["readyToStart"])
        self.change_manifest = True
        with self.queue.start("p", "r", deliver_ready=False) as lease:
            self.assertEqual(lease["reason"], "recheck-claim-and-manifest")
        self.assertEqual(self.api.task["status"], 4)
        self.lose_start = True
        with self.assertRaises(requests.Timeout), self.queue.start("p", "r", deliver_ready=False):
            pass
        with self.queue.start("p", "r", deliver_ready=False) as lease:
            self.assertTrue(lease["working"])
        receipt = read_record(self.queue.workdir("p", "r") / "start-receipt.json")
        self.assertTrue(receipt["ownershipConfirmed"])
        self.assertEqual(receipt["source"], "claim-readback")
        self.assertEqual(self.api.uploads, [])

    def test_split_binds_new_run_with_old_proof(self):
        self.api.dispatch("AB", "C")
        self.api.task.update(status=1, total=2, done=0)
        for asset in "AB":
            self.api.items[asset].update(linkGroupId="group", linkGroupMembers=["A", "B"])
        result = pending.regroup(self.queue, "p", self.plan("r", ("A", "B", "C")), False)
        self.assertEqual(result["dispatch"], {"runId": "next", "total": 3, "done": 0, "status": 4})
        self.assertTrue(claim.owned(self.queue, "p", "next")["owned"])
        self.assertEqual(claim.saved(self.queue, "p", "next")[1]["lookReviewVersion"], 2)
        self.assertEqual(read_record(artwork.artwork_folder(self.queue, "p").parent / "latest.json")["lookReviewVersion"], 2)
        with self.queue.start("p", "next", deliver_ready=False) as lease:
            self.assertTrue(lease["working"])

    def test_released_run_uses_new_request_id(self):
        claim.claim(self.queue, "p", "r")
        self.api.task.update(status=1)
        claim.claim(self.queue, "p", "r")
        self.assertEqual(len(set(self.attempts)), 2)

    def test_preview_conflict_keeps_claim_then_verified_replacement_can_start(self):
        plan = self.plan("r", ("AB", "C"))
        self.reject_preview = True
        with self.assertRaisesRegex(PlatformError, "REPAINT_CONFLICT"):
            pending.regroup(self.queue, "p", plan, True)
        self.assertEqual((self.api.task["status"], self.api.task["total"]), (4, 3))
        self.assertFalse((self.queue.workdir("p", "r") / "start-intent.json").exists())
        self.assertTrue(self.queue.pending()["prepareLinks"][0]["repaint"])
        self.reject_preview = False
        result = pending.regroup(self.queue, "p", plan, True)
        self.assertEqual(result["dispatch"], {"runId": "next", "status": 4, "done": 0, "total": 2})
        self.api.task["items"][0]["assetId"] = "A"  # Same members, changed representative.
        with self.queue.start("p", "next", deliver_ready=False) as lease:
            self.assertFalse(lease["working"])
        self.api.task["items"][0]["assetId"] = "B"
        with self.queue.start("p", "next", deliver_ready=False) as lease:
            self.assertTrue(lease["working"])
