import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from PIL import Image

from scripts import repaint_handoff as handoff
from scripts import repaint_artwork as artwork
from scripts import repaint_worker as worker
from scripts.repaint_assignment import Assignment
from scripts.repaint_delivery import record_name, verify_uploads, write_record
from scripts.repaint_queue import Queue


class HandoffTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.q = Queue.__new__(Queue)
        self.q.runs_dir = Path(tmp.name) / "runs"
        (self.q.runs_dir / ".dispatch").mkdir(parents=True)
        self.project, self.run, self.past, self.old, self.new, self.scheduler = [str(uuid4()) for _ in range(6)]
        self.assignment = Assignment(self.q.runs_dir, self.project, self.run)
        self.folder = self.assignment.folder
        self.dispatch = self.folder / "dispatch.json"
        self.history = self.folder.parent / self.past / "dispatch.json"
        record = dict(environment="prod", projectId=self.project, runId=self.run, threadId=self.old,
                      hostId="local", schedulerThreadId=self.scheduler, status="blocked", adminReviewRequired=True)
        write_record(self.dispatch, record)
        write_record(self.history, dict(record, runId=self.past))
        write_record(self.folder / "approval-block.json", record)
        self.packet = self.folder / "list.json"
        image = self.folder / "new.png"
        Image.new("RGB", (16, 9), "navy").save(image)
        self.sha = hashlib.sha256(image.read_bytes()).hexdigest()
        self.groups = []
        items = []
        for i in range(15):
            ids = [f"a{i}-{n}" for n in range(5)]
            review = self.folder / f"review-{i}.json"
            write_record(review, dict(accepted=True, sha256=self.sha, memberIds=ids))
            self.groups.append(dict(assetId=ids[0], memberIds=ids, png=image.name, sha256=self.sha, review=review.name))
            items.append(dict(assetId=ids[0], memberIds=ids, done=False, type="character"))
        self.task = dict(runId=self.run, status=1, done=0, total=15, items=items)
        self.q.detail = lambda p: self.task
        self.packet.write_text(json.dumps(dict(environment="prod", projectId=self.project, runId=self.run,
            targetThreadId=self.new, groups=self.groups, memberCount=75)), encoding="utf-8")
        self.digest = hashlib.sha256(self.packet.read_bytes()).hexdigest()
        handle = patch.dict(os.environ, CODEX_THREAD_ID=self.scheduler)
        handle.start()
        self.addCleanup(handle.stop)

    def transfer(self):
        return handoff.transfer(self.q, self.assignment, self.old, self.new, self.packet, self.digest)

    def test_batch_review_refers_to_its_own_user_message_and_preserves_denial(self):
        original = json.loads(self.dispatch.read_bytes())
        self.assertIsNone(handoff.batch_review_source(self.folder, original))
        message = dict(threadId=str(uuid4()), turnId=str(uuid4()), itemId=str(uuid4()))
        packet = json.loads(self.packet.read_bytes())
        packet["userMessage"] = message
        self.packet.write_text(json.dumps(packet), encoding="utf-8")
        self.digest = hashlib.sha256(self.packet.read_bytes()).hexdigest()
        self.transfer()
        record = json.loads(self.dispatch.read_bytes())
        source = handoff.batch_review_source(self.folder, record)
        self.assertEqual((source["userMessageId"], source["threadId"], source["turnId"]),
                         (message["itemId"], message["threadId"], message["turnId"]))
        self.assertEqual((source["batchId"], source["groups"], source["members"]), (self.digest, 15, 75))
        with patch.object(worker, "original_message", return_value="本批授权"):
            self.assertEqual(worker.transferred_authorization(None, source)["sourceText"], "本批授权")
        with patch.object(worker, "original_message", side_effect=RuntimeError("thread/items/read is not supported yet")):
            fallback = worker.transferred_authorization(None, source)
            self.assertTrue(fallback["desktopReadRequired"])
            self.assertNotIn("sourceText", fallback)
            self.assertEqual(fallback["batchReviewSource"], source)
        with patch.object(worker, "original_message", side_effect=RuntimeError("permission denied")), self.assertRaises(RuntimeError):
            worker.transferred_authorization(None, source)
        with self.assertRaisesRegex(ValueError, "等待管理员"):
            self.q.check_write_hold(self.project, self.run)
        handoff.batch_file(self.folder, self.digest).write_text("{}")
        with self.assertRaisesRegex(ValueError, "清单内容已变化"):
            handoff.batch_review_source(self.folder, record)

    def test_handoff_preserves_hold_history_and_only_changes_current_owner(self):
        history = self.history.read_bytes()
        hold = (self.folder / "approval-block.json").read_bytes()
        changed = self.transfer()
        self.assertEqual(self.transfer(), changed)
        self.assertEqual(self.history.read_bytes(), history)
        self.assertEqual((self.folder / "approval-block.json").read_bytes(), hold)
        with patch.dict(os.environ, CODEX_THREAD_ID=self.new):
            self.assertIsNone(self.q.assignment_problem(self.project, self.run))
            self.assertEqual(self.assignment.check_owner()["threadId"], self.new)
            self.assertEqual(self.q.assignment_problem(self.project, self.past)["reason"], "wrong-thread")
            with self.assertRaisesRegex(ValueError, "等待管理员"):
                self.q.check_write_hold(self.project, self.run)
        with patch.dict(os.environ, CODEX_THREAD_ID=self.old):
            self.assertEqual(self.q.assignment_problem(self.project, self.run)["reason"], "wrong-thread")
            self.assertIsNone(self.q.assignment_problem(self.project, self.past))
        route = worker.run_worker(self.q, self.assignment, None, None)
        self.assertEqual((route["status"], route["threadId"]), ("awaiting-admin-review", self.new))

    def test_independent_review_does_not_inherit_or_override_a_production_decision(self):
        self.transfer()
        dispatch = json.loads(self.dispatch.read_bytes())
        block_path = self.folder / "approval-block.json"
        block = json.loads(block_path.read_bytes())
        member = "old-member"
        sha = "1" * 64
        write_record(self.history.parent / "approval-block.json",
                     dict(block, runId=self.past, rejectedGroups=[dict(representative=member, members=[member], finalSha256=sha)]))
        copied = dict(assetId=member, memberIds=[member], sha256=sha)
        write_record(block_path, dict(block, originalRunId=self.past, rejectedGroups=[copied]))
        review = handoff.held_batch_status(self.folder, dispatch)
        self.assertEqual(review["status"], "separate-batch-decision-required")
        self.assertEqual(review["priorDecisionScope"]["overlappingMembers"], 0)
        batch = handoff.load_batch(self.folder, dispatch)
        overlap = dict(batch["groups"][0], assetId=member, memberIds=[member], sha256=sha)
        self.assertEqual(handoff.inherited_targets(self.folder, dict(batch, groups=[overlap]))["overlappingImages"], 1)
        observed = handoff.batch_file(self.folder, self.digest).with_suffix(".command-review.json")
        decision = dict(projectId=self.project, runId=self.run, threadId=self.new, batchId=self.digest,
                        recordType="local-command-review-outcome", decision="rejected", reasonVerbatim="写入已拒绝")
        write_record(observed, decision)
        self.assertEqual(handoff.held_batch_status(self.folder, dispatch)["status"], "batch-command-denied")
        write_record(observed, dict(decision, decision="approved"))
        with self.assertRaises(ValueError):
            handoff.held_batch_status(self.folder, dispatch)
        with self.assertRaisesRegex(ValueError, "等待管理员"):
            self.q.check_write_hold(self.project, self.run)

    def test_transfer_post_validates_private_approval_and_exact_batch(self):
        self.transfer()
        data = (self.folder / "new.png").read_bytes()
        item = self.groups[0]
        rep, ids = item["assetId"], item["memberIds"]
        route = f"/repaint/projects/{self.project}/runs/{self.run}/assets/{rep}/candidates"
        write_record(self.folder / "pre-dispatch-links.json", dict(environment="prod", projectId=self.project,
                     boundRunId=self.run, verified=True, dispatchedItems={rep: ids}))
        approvals = handoff.batch_preparation_path(self.folder, self.digest) / "artwork" / "approvals"
        self.addCleanup(lambda: shutil.rmtree(approvals.parent.parent) if approvals.parent.parent.is_dir() else None)
        path = approvals / (artwork.digest_record(ids) + ".json")
        write_record(path, dict(memberIds=ids, sha256=self.sha))
        original = {i: {"type": "character"} for i in ids}
        with patch.dict(os.environ, CODEX_THREAD_ID=self.new):
            self.assignment.check_request("deliver-groups", original, route, "POST",
                {"data": data, "params": {"setAsPrimary": "true"}}, images={rep: self.sha})
            write_record(path, dict(memberIds=ids, sha256="2"*64))
            with self.assertRaises(ValueError):
                self.assignment.check_request("deliver-groups", original, route, "POST",
                    {"data": data, "params": {"setAsPrimary": "true"}}, images={rep: self.sha})

    def test_stale_scope_wrong_caller_and_replaced_images_fail_closed(self):
        initial = self.dispatch.read_bytes()
        with patch.dict(os.environ, CODEX_THREAD_ID=self.new), self.assertRaises(ValueError):
            self.transfer()
        with patch.dict(self.task, status=3), self.assertRaises(ValueError):
            self.transfer()
        with patch.dict(self.task["items"][0], memberIds=["other"]), self.assertRaises(ValueError):
            self.transfer()
        (self.folder / "new.png").write_bytes(b"changed")
        with self.assertRaises(ValueError):
            self.transfer()
        self.assertEqual(self.dispatch.read_bytes(), initial)

    def test_long_input_and_accepted_image_paths_survive_atomic_publication(self):
        folder = self.folder / "simulate-full-production-project-and-round-path"
        dest = handoff.batch_preparation_path(folder, self.digest)
        dest.parent.mkdir(parents=True)
        with tempfile.TemporaryDirectory(dir=dest.parent) as scratch:
            stage = Path(scratch) / "pre-dispatch"
            relative = Path("artwork") / "accepted" / self.digest / (self.sha + ".png")
            self.assertGreater(len(str(stage / relative)), 260)
            file = stage / relative
            file.parent.mkdir(parents=True)
            file.write_bytes(b"image")
            write_record(stage / "artwork" / "inputs" / (self.digest + ".json"), {"group": 1})
            stage.rename(dest)
        self.assertEqual((dest / relative).read_bytes(), b"image")
        (dest / relative).unlink()
        (dest / relative).parent.rmdir()
        (dest / relative).parent.parent.rmdir()
        snapshot = dest / "artwork" / "inputs" / (self.digest + ".json")
        snapshot.unlink()
        snapshot.parent.rmdir()
        (dest / "artwork").rmdir()
        dest.rmdir()

    def test_rejects_changed_primary_before_uploading_the_group(self):
        batch = json.loads(self.packet.read_bytes())
        batch["groups"][0]["variantAtReadback"] = "reviewed"
        live = self.task["items"][0]
        live["currentVariantId"] = "later"
        with self.assertRaises(ValueError):
            handoff.validate_groups(batch, self.task, self.folder)
        live["done"] = True
        handoff.validate_groups(batch, self.task, self.folder)

    def test_batch_artwork_is_atomically_staged_using_only_the_requested_new_image(self):
        group = self.groups[0]
        ids = group["memberIds"]
        packet = json.loads(self.packet.read_bytes())
        packet.update(groups=[group], memberCount=len(ids))
        group["person"] = "Actor"
        self.packet.write_text(json.dumps(packet))
        self.digest = hashlib.sha256(self.packet.read_bytes()).hexdigest()
        write_record(self.folder / group["review"], dict(accepted=True, sha256=self.sha, memberIds=ids,
            personId="Actor", portraitPath="new.png", portraitSha256=self.sha, visualReview="定脸相符"))
        write_record(self.folder / "cast.json", {"Actor": {"portrait": "new.png", "memberIds": ids}})
        snapshot = dict(projectId=self.project, environment="prod", linkGroupId="linked", projectBrief={},
                        members=[dict(assetId=i, type="character", sourceVariantId="v") for i in ids])
        key = artwork.digest_record(snapshot)
        shared = self.folder.parents[1] / "pre-dispatch" / "artwork"
        old_file = shared / "approvals" / (artwork.digest_record(ids) + ".json")
        write_record(old_file, dict(inputId=key, sha256="previous"))
        write_record(shared / "inputs" / (key + ".json"), snapshot)
        write_record(self.folder / "asset-links.json", dict(environment="prod", projectId=self.project,
            runId=self.run, verified=True, groups=[dict(representativeAssetId=i["assetId"], assetIds=i["memberIds"],
            verified=True) for i in self.task["items"]], members={i: dict(originalVersion="v", linkGroupId="linked",
            actualMembers=ids) for i in ids}))
        self.transfer()
        dest = handoff.batch_preparation_path(self.folder, self.digest)
        self.q.batch_preparation, self.q.assignment = dest, self.assignment
        self.q.request = lambda url: {"projectId": self.project, "repaintTask": self.task}
        with patch.dict(os.environ, CODEX_THREAD_ID=self.new), patch.object(artwork, "validate_input"):
            with patch.object(artwork, "check_face_review", side_effect=ValueError("脸型不符")), self.assertRaises(ValueError):
                handoff.stage_artwork(self.q, self.packet)
            self.assertFalse(dest.exists())
            result = handoff.stage_artwork(self.q, self.packet)
            self.addCleanup(shutil.rmtree, dest)
            self.assertEqual(result, handoff.stage_artwork(self.q, self.packet))
            self.assertEqual((result["groups"], result["members"]), (1, 5))
            self.assertEqual(json.loads(old_file.read_bytes())["sha256"], "previous")

    def test_receipts_and_all_members_are_checked_without_waiting_for_other_groups(self):
        self.transfer()
        batch = handoff.load_batch(self.folder, json.loads(self.dispatch.read_bytes()))
        rows = []
        for group, item in zip(self.groups, self.task["items"]):
            rep, ids = group["assetId"], group["memberIds"]
            item.update(done=True, variantId=rep, currentVariantId=rep)
            for mid in ids:
                rows.append(dict(assetId=mid, linkGroupId=rep, primaryImage=dict(url=mid, variantId=mid)))
            name = record_name(rep)
            write_record(self.folder / "upload-acks" / name, dict(assetId=rep, sha256=self.sha, receipt={
                "assetId": rep, "runId": self.run, "done": True, "variantId": rep,
                "currentVariantId": rep, "repaintStatus": 3, "total": 16, "doneCount": 15}))
            write_record(self.folder / "upload-verified" / name, dict(capturedBeforeUpload=True,
                baseline=dict(linkGroupId=rep, memberIds=ids), sha256=self.sha, verifiedVariantId=rep))
        self.task["items"].append(dict(assetId="unrelated", done=False))
        self.task.update(status=3, total=16, done=15)
        self.q.request = lambda route: dict(projectId=self.project, repaintStatus=3, repaintTask=self.task)
        self.q.assets = lambda project: {"items": rows}
        def verify():
            return verify_uploads(self.q, self.project, self.run, batch=batch, batch_id=self.digest)
        with patch.dict(os.environ, CODEX_THREAD_ID=self.new):
            with patch("scripts.repaint_delivery.media_digest", return_value=self.sha):
                result = verify()
                self.assertTrue(result["complete"], result["issues"])
                self.assertEqual((len(result["receipts"]), result["verifiedMembers"]), (15, 75))
            with patch("scripts.repaint_delivery.media_digest", side_effect=lambda u: "bad" if u == "a3-4" else self.sha):
                self.assertFalse(verify()["complete"])
