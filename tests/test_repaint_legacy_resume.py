import copy
import hashlib
import json
import os
import unittest
from unittest.mock import patch

import requests

from scripts import repaint_approval, repaint_claim, repaint_queue
from scripts.repaint_delivery import read_record, write_record
import test_repaint_artwork as fixture
from test_upload_decisions import denial


class LegacyResumeTests(unittest.TestCase):
    def setUp(self):
        self.c = fixture.ArtworkTests()
        self.c.setUp()
        self.addCleanup(self.c.doCleanups)
        self.q = self.c.q
        self.q.environment = 'prod'
        self.q.dispatch('A', 'B')
        self.work = self.q.workdir('p', 'r')
        self.work.mkdir(parents=True)
        (self.work / 'started').touch()
        write_record(self.work / 'dispatch.json', dict(environment='prod', projectId='p', runId='r',
                                                     threadId='original', hostId='local'))
        self.enterContext(patch.dict(os.environ, CODEX_THREAD_ID='original'))
        self.claim = dict(runId='r', status=3, owned=False, claimId=None)
        self.writes = []
        transport = self.q.request
        def request(path, method="GET", **kwargs):
            if path == repaint_claim.route("p", "r"):
                self.assertEqual(method, "GET")
                if self.claim['owned']:
                    self.assertEqual(kwargs['protocol_headers'], {'X-Repaint-Claim-Token':'test-proof'})
                return self.claim.copy()
            if method != 'GET':
                self.writes.append((method, path))
            return transport(path, method, **kwargs)
        self.enterContext(patch.object(self.q, 'request', side_effect=request))
        pages = self.q.pages
        self.enterContext(patch.object(self.q, 'pages', side_effect=lambda path, **opts: [
            {'projectId':'p', 'repaintStatus':3}, {'projectId':'other', 'repaintStatus':1}] if path == '/projects' else pages(path, **opts)))

    def token(self):
        write_record(self.work / 'claim.json', dict(environment='prod',projectId='p',seed='r',runs=['r'],
                                                    claimToken='test-proof',claimId='owned'))

    def test_lost_start_reply_with_original_claim(self):
        # Replay the old client, whose marker was touched before the PATCH returned.
        self.q.task["status"] = 1
        send = self.q.request
        def drop_reply(*args, **kwargs):
            send(*args, **kwargs)
            raise requests.Timeout()
        with self.assertRaises(requests.Timeout):
            drop_reply("/projects/p", "PATCH", json={"runId": "r", "repaintStatus": 3})
        self.assertEqual(self.q.task["status"], 3)
        self.assertEqual(self.writes, [("PATCH", "/projects/p")])
        self.writes.clear()
        self.token()
        self.claim.update(owned=True,claimId='owned')
        self.assertEqual(self.q.pending()['resume'][0]['threadId'], 'original')
        with self.q.start('p','r',deliver_ready=False) as lease:
            self.assertTrue(lease['working'])
        self.assertEqual(read_record(self.work/'start-receipt.json')['source'], 'legacy-owner-readback')
        self.assertFalse(self.writes)
        self.claim.update(owned=False,claimId='new-owner')
        with self.assertRaises(ValueError):
            self.q.deliver('p','r','B',self.c.png)
        self.assertFalse(self.q.pending()['resume'])

    def test_unknown_or_transferred_claim_does_not_lock_or_send(self):
        for owned_by in (None, 'another-machine'):
            self.claim.update(claimId=owned_by)
            poll = self.q.pending()
            self.assertEqual(poll['waitingForStartOwner'][0]['runId'], 'r')
            self.assertEqual(poll['pending'][0]['projectId'], 'other')
            self.assertFalse(poll['resume'])
            with patch.object(repaint_queue,'acquire',side_effect=AssertionError("lock")), self.q.start('p','r') as lease:
                self.assertFalse(lease['working'])
            with self.assertRaises(ValueError):
                self.q.deliver('p','r','B',self.c.png)
        self.assertFalse(self.writes)
        self.assertFalse((self.work/'worker.lock').exists())

    def test_original_token_does_not_override_unmatched_local_upload_receipt(self):
        self.token()
        self.claim.update(owned=True, claimId='owned')
        write_record(self.work / "upload-acks" / repaint_queue.artwork.record_name("A"),
                     {"assetId":"A", "receipt":{"runId":"r", "assetId":"A", "done":True, "variantId":"v1"}})
        with self.q.start("p", "r", deliver_ready=False) as lease:
            self.assertEqual(lease["reason"], "reconcile-completed-uploads")
        self.assertFalse((self.work / "start-receipt.json").exists())
        self.assertFalse(self.writes)

    def test_partial_run_rechecks_receipts_and_delivers_only_remaining(self):
        # An actual local POST response and verified upload journal predate the disconnect.
        receipt = self.work / 'start-receipt.json'
        write_record(receipt,dict(environment='prod',projectId='p',runId='r',status=3,ownershipConfirmed=True))
        self.q.deliver('p','r','A',self.c.png)
        receipt.unlink()
        self.assertEqual(self.q.uploads,['A'])
        self.claim.update(claimId='another-machine')
        self.assertFalse(self.q.pending()['resume'])
        self.claim.update(claimId=None)
        self.assertEqual(self.q.pending()['resume'][0]['threadId'], 'original')
        self.q.items['A']['primaryImage']['variantId'] = 'wrong'
        with self.q.start('p','r',deliver_ready=False) as lease:
            self.assertEqual(lease['reason'],'reconcile-completed-uploads')
        self.assertFalse(receipt.exists())
        self.q.items['A']['primaryImage']['variantId'] = 'new'
        with self.q.start('p','r',deliver_ready=False) as lease:
            self.assertTrue(lease['working'])
            self.assertEqual(read_record(receipt)['ackAssetId'], 'A')
            for item in self.q.task_inputs('p','r')['items']:
                self.q.deliver('p','r',item['assetId'],self.c.png)
        self.assertEqual(self.q.uploads,['A','B'])
        self.assertFalse(any(method=='PATCH' for method,_ in self.writes))
        self.assertTrue(repaint_queue.verify_uploads(self.q,'p','r')['complete'])

    def test_recovered_transport_scans_only_at_recovery_and_close(self):
        # Keep the real Queue.request write guards. Only the HTTP transport is replaced.
        self.q.org, self.q.operator, self.q.base = "fixture", "test", "https://example.invalid"
        transport = self.q.request
        reads = []
        def request(method, url, headers, **kwargs):
            path = url.removeprefix(self.q.base)
            if method == "GET":
                reads.append(path)
            if path == repaint_claim.route("p", "r"):
                kwargs["protocol_headers"] = repaint_claim.proof({"claimToken": "test-proof"})
            reply = transport(path, method, **kwargs)
            response = requests.Response()
            response.status_code = 200
            response._content = json.dumps(reply).encode()
            return response
        self.enterContext(patch.object(self.q, "request", repaint_queue.Queue.request.__get__(self.q)))
        self.enterContext(patch.object(requests, "request", side_effect=request))
        for rep, member in (("A", "D"), ("B", "E")):
            self.q.items[member] = dict(copy.deepcopy(self.q.items[rep]), assetId=member)
            self.q.items[member].update(linkGroupId=rep, linkGroupMembers=[rep])
            self.q.items[rep].update(linkGroupId=rep, linkGroupMembers=[member])
        self.q.dispatch("AD", "BE", "C")
        receipt = self.work / "start-receipt.json"
        write_record(receipt, dict(environment="prod", projectId="p", runId="r", status=3))
        self.q.deliver("p", "r", "A", self.c.png)
        receipt.unlink()
        self.q.items["D"]["primaryImage"]["url"] = "https://media.invalid/old-member"
        digest = hashlib.sha256(self.c.png.read_bytes()).hexdigest()
        with patch("scripts.repaint_delivery.media_digest", return_value=digest) as media:
            with self.q.start("p", "r", deliver_ready=False) as lease:
                self.assertTrue(lease["working"])
                self.assertEqual(reads.count("/projects/p/assets"), 1)
                media.assert_called_once_with("https://media.invalid/old-member")
                reads.clear()
                media.reset_mock()
                for rep in ("B", "C"):
                    self.q.deliver("p", "r", rep, self.c.png)
                self.assertEqual(reads.count("/projects/p/assets"), 0)
                self.assertIn("/projects/p/assets/E", reads)
                self.assertNotIn("/projects/p/assets/D", reads)
                media.assert_not_called()
            reads.clear()
            self.q.items["D"]["primaryImage"].pop("url")
            batch = json.loads(self.c.command("verify-uploads", "p", "r", "--asset", "B", "--asset", "C"))
            self.assertEqual(batch["assetIds"], ["B", "C"])
            self.assertTrue(batch["batchVerified"])
            self.assertEqual(batch["verified"], 2)
            self.assertNotIn("/projects/p/assets/D", reads)
            self.assertFalse((self.work / "upload-verification.json").exists())
            full = repaint_queue.verify_uploads(self.q, "p", "r")
            self.assertFalse(full["complete"])
            self.assertEqual(full["issues"][0]["assetId"], "A")
            self.q.items["D"]["primaryImage"]["url"] = "https://media.invalid/old-member"
            self.assertTrue(repaint_queue.verify_uploads(self.q, "p", "r")["complete"])
            self.assertEqual(reads.count("/projects/p/assets"), 2)
            media.assert_called_once_with("https://media.invalid/old-member")
        self.assertEqual(self.q.uploads, ["A", "B", "C"])

    def test_member_readback_failure_stays_pending_and_retries_without_post(self):
        self.token()
        self.claim.update(owned=True, claimId="owned")
        self.q.dispatch("AB", "C")
        for rep, member in (("A", "B"), ("B", "A")):
            self.q.items[rep].update(linkGroupId="g", linkGroupMembers=[member])
        with self.q.start("p", "r", deliver_ready=False) as lease:
            self.assertTrue(lease["working"])
            request = self.q.request
            def missing_member_url(path, method="GET", **kwargs):
                result = request(path, method, **kwargs)
                if method == "GET" and path == "/projects/p/assets/B":
                    result["primaryImage"].pop("url", None)
                return result
            with patch.object(self.q, "request", side_effect=missing_member_url):
                with self.assertRaisesRegex(ValueError, "成员 B"):
                    self.q.deliver("p", "r", "A", self.c.png)
            self.assertTrue(list((self.work / "upload-pending").glob("*.json")))
            self.assertEqual(self.q.deliver("p", "r", "A", self.c.png)["alreadyDelivered"], True)
        self.assertEqual(self.q.uploads, ["A"])
        self.assertFalse(list((self.work / "upload-pending").glob("*.json")))
        batch = json.loads(self.c.command("verify-uploads", "p", "r", "--asset", "A"))
        self.assertTrue(batch["batchVerified"])
        self.assertEqual(batch["verified"], 1)
        self.assertFalse((self.work / "upload-verification.json").exists())
        with self.assertRaisesRegex(ValueError, "代表项"):
            repaint_queue.verify_uploads(self.q, "p", "r", asset_ids=["B"])

    def test_old_owner_recovers_two_lost_receipts_and_keeps_batch_refusal(self):
        self.q.base = "https://api.example.invalid/v1"
        self.q.dispatch("A", "B", "C")
        self.token()
        self.claim.update(owned=True, claimId="owned")
        start = self.work / "start-receipt.json"
        write_record(start, {"environment": "prod", "projectId": "p", "runId": "r", "status": 3})
        digest = hashlib.sha256(self.c.png.read_bytes()).hexdigest()
        send = self.q.request

        def interrupt(path, method="GET", **kwargs):
            reply = send(path, method, **kwargs)
            if method == "POST" and path.endswith("/candidates"):
                raise SystemExit("platform committed before the client received the receipt")
            return reply

        with patch.object(self.q, "request", side_effect=interrupt), self.assertRaises(SystemExit):
            self.q.deliver("p", "r", "A", self.c.png)
        start.unlink()
        repaint_approval.record_denial(self.work, "prod", "p", "r", denial("p", "r", ("C",), digest))
        self.assertEqual(self.q.pending()["resume"][0]["threadId"], "original")
        with patch("scripts.repaint_delivery.media_digest", return_value=digest):
            with self.q.start("p", "r", deliver_ready=False) as lease:
                self.assertTrue(lease["working"])
                self.assertTrue(read_record(start)["completedUploadsChecked"])
                self.assertEqual(self.q.uploads, ["A"])
                self.q.deliver("p", "r", "B", self.c.png)
                with self.assertRaises(repaint_approval.LocalHold):
                    self.q.deliver("p", "r", "C", self.c.png)
        self.assertEqual(self.q.uploads, ["A", "B"])

    def test_failed_second_recovery_invalidates_previous_write_check(self):
        self.token()
        self.claim.update(owned=True, claimId="owned")
        with self.q.start("p", "r", deliver_ready=False) as lease:
            self.assertTrue(lease["working"])
            self.q.deliver("p", "r", "A", self.c.png)
        receipt = self.work / "start-receipt.json"
        self.assertTrue(read_record(receipt)["completedUploadsChecked"])
        self.q.items["A"]["primaryImage"].pop("url")
        with self.q.start("p", "r", deliver_ready=False) as lease:
            self.assertEqual(lease["reason"], "reconcile-completed-uploads")
        self.assertFalse(read_record(receipt)["completedUploadsChecked"])
        self.q.org = "fixture"
        with patch.object(requests, "request") as http, self.assertRaisesRegex(ValueError, "核对已交项"):
            repaint_queue.Queue.request(self.q, "/repaint/projects/p/runs/r/assets/B/candidates", "POST")
        http.assert_not_called()
