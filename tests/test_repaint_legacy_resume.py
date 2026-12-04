import os
import unittest
from unittest.mock import patch

import requests

from scripts import repaint_claim, repaint_queue
from scripts.repaint_delivery import read_record, write_record
import test_repaint_artwork as fixture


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
