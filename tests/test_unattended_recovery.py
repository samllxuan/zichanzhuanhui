"""Offline end-to-end checks for independent work in the same dispatch."""
import unittest
from unittest.mock import patch

from PIL import Image
import test_repaint_artwork as artwork_fixture
import test_repaint_casting as casting_fixture
import test_upload_decisions as approval_fixture
import test_repaint_legacy_resume as legacy_fixture
from scripts import repaint_artwork as art, repaint_cleanup as cleanup, repaint_delivery as delivery


class UnattendedTests(unittest.TestCase):
    def fixture(self, case):
        fixture = case()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        return fixture

    def test_wrong_members_frame_cannot_issue_generation(self):
        f = self.fixture(artwork_fixture.ArtworkTests)
        art.begin_preparation(f.q, "p")
        group, _ = f.prepare()
        review = f.costume(group, "A")
        frame = f.q.workdir("p").parent / review["frameFile"]
        frame.write_bytes(f.original_frame("C"))
        with self.assertRaisesRegex(ValueError, "取材|原图"):
            art.artwork_prompt(f.q, "p", group["inputId"], "棚拍", costume_review=review, structured=True)
        self.assertFalse(list((f.folder / "prompts").rglob("current-generation.json")))

    def test_cross_episode_minor_review_without_user_or_empty_catalog_barrier(self):
        f = self.fixture(casting_fixture.CastingTests)
        f.studio.cast["castingRoles"]["one"] = "minor"
        f.save_cast()
        for asset, episode in (("A", 1), ("B", 7)):
            f.q.items[asset]["episodeNumber"] = episode
        group = art.group_inputs(f.q, "p")["items"][0]
        with self.assertRaisesRegex(ValueError, "face-options"):
            f.prompt(group, "首套")
        info = art.casting.appearances(f.q, "p")["people"]["one"]
        f.studio.cast["minorRoleReviews"] = {"one": {"appearanceKey": info["appearanceKey"], "reason": "两集各一次短暂路过"}}
        f.save_cast()
        self.assertIn("首套", f.prompt(group, "首套"))
        f.studio.cast["minorRoleReviews"].clear()
        f.save_cast()
        f.rows.clear()
        index = art.casting.options(f.q, "p", group["inputId"])
        self.assertEqual(f.choose(group, index, "--no-match")["source"], "generated")

    def test_broken_pending_isolated_from_eligible_upload_and_repeat_poll(self):
        f = self.fixture(approval_fixture.DecisionTests)
        f.deny(members=("unrelated",))
        journal = f.work / "upload-pending" / delivery.record_name("A")
        journal.parent.mkdir()
        journal.write_text("{", encoding="utf-8")
        for _ in range(2):
            report = f.poll()
            plan = report["resume"][0]["approvalWork"]
            self.assertEqual(plan["eligibleRepresentatives"], ["C"])
            self.assertEqual(plan["heldUploads"][0]["reason"], "unreadable-upload-journal")
            self.assertNotIn("waitingForAdmin", report)
        with self.assertRaises(ValueError):
            f.q.deliver("p", "r", "A", f.picture)
        f.q.deliver("p", "r", "C", f.picture)
        self.assertEqual(f.q.uploads, ["C"])
        self.assertFalse(delivery.verify_uploads(f.q, "p", "r")["complete"])

    def test_recovery_only_cleans_verified_previous_round(self):
        f = self.fixture(approval_fixture.DecisionTests)
        for item in f.q.task["items"]:
            f.q.deliver("p", "r", item["assetId"], f.picture)
        original = f.work / "originals" / "A.png"
        original.parent.mkdir()
        original.write_bytes(b"raw")
        # Simulate verification with a still-live worker lease. Next poll sees the successor.
        with (f.work / "worker.lock").open("a+b") as lock:
            cleanup.acquire(lock)
            self.assertTrue(delivery.verify_uploads(f.q, "p", "r")["complete"])
            self.assertTrue(original.exists())
        f.q.dispatch("C")
        f.q.task["runId"] = "successor"
        newer = f.q.workdir("p", "successor") / "originals" / "C.png"
        newer.parent.mkdir(parents=True)
        newer.write_bytes(b"new")
        report = cleanup.clean_cache(f.q, apply=True)
        self.assertFalse(original.exists(), report)
        self.assertTrue(newer.is_file())
        self.assertTrue((f.work / "upload-acks" / delivery.record_name("A")).is_file())

    def test_only_one_ready_scan_per_poll_with_mixed_approval(self):
        f = self.fixture(approval_fixture.DecisionTests)
        ids = [f"sample-{i}" for i in range(20)]
        f.q.dispatch(*[(asset,) for asset in ids])
        f.deny(members=(ids[0],))
        folder = art.artwork_folder(f.q, "p")
        for item in f.q.task["items"]:
            asset = item["assetId"]
            ids_key = art.digest_record([asset])
            key = art.digest_record(["input", asset])
            digest = approval_fixture.DIGEST
            art.write_record(folder / "approvals" / (ids_key + ".json"), {"inputId":key, "memberIds":[asset], "sha256":digest})
            art.write_record(folder / "inputs" / (key + ".json"), {"members":[{"assetId":asset, "type":"prop"}]})
            target = folder / "accepted" / key / (digest + ".png")
            target.parent.mkdir(parents=True)
            target.write_bytes(approval_fixture.PNG)
        art.write_record(f.work / "pre-dispatch-links.json", {"environment":"prod", "boundRunId":"r", "projectId":"p",
                          "verified":True, "dispatchedItems":{asset:[asset] for asset in ids}})
        with patch.object(art, "approved_image", wraps=art.approved_image) as checked:
            report = f.poll()["resume"][0]
        self.assertEqual(checked.call_count, len(ids))
        self.assertEqual(len(report["readyUploads"]), 19)
        self.assertEqual([x["assetId"] for x in report["approvalWork"]["heldUploads"]], ids[:1])
        self.assertFalse(f.q.uploads)

    def test_legacy_owner_only_continues_independent_groups_with_damaged_ack(self):
        f = self.fixture(legacy_fixture.LegacyResumeTests)
        f.token()
        f.claim.update(owned=True, claimId="owned")
        art.write_record(f.work / "start-receipt.json", {"environment":"prod", "projectId":"p", "runId":"r", "status":3})
        f.q.deliver("p", "r", "A", f.c.png)
        (f.work / "start-receipt.json").unlink()
        ack = f.work / "upload-acks" / delivery.record_name("A")
        ack.write_text("{", encoding="utf-8")
        with f.q.start("p", "r", deliver_ready=False) as lease:
            self.assertTrue(lease["working"])
            receipt = art.read_record(f.work / "start-receipt.json")
            self.assertIs(receipt["completedUploadsChecked"], False)
            self.assertEqual(receipt["independentUploadsChecked"], {"B":["B"]})
            self.assertTrue(f.q.candidate_proof("p", "r", "B", f.c.png.read_bytes()))
            f.q.task["items"][1]["memberIds"].append("A")
            with self.assertRaisesRegex(ValueError, "范围"):
                f.q.candidate_proof("p", "r", "B", f.c.png.read_bytes())
            f.q.task["items"][1]["memberIds"].remove("A")
            f.q.deliver("p", "r", "B", f.c.png)
        self.assertEqual(f.q.uploads, ["A","B"])
        self.assertFalse(delivery.verify_uploads(f.q,"p","r")["complete"])

    def test_corrupt_completed_pending_recovers_from_member_readback_once(self):
        f = self.fixture(approval_fixture.DecisionTests)
        f.q.deliver("p", "r", "A", f.picture)
        pending = f.work / "upload-pending" / delivery.record_name("A")
        pending.write_text("{", encoding="utf-8")
        f.q.items["B"]["primaryImage"]["url"] = ""
        report = delivery.resume_uploads(f.q, "p", "r")
        self.assertTrue(report["issues"])
        self.assertTrue(pending.is_file())
        self.assertEqual(f.q.uploads, ["A"])
        f.q.items["B"]["primaryImage"]["url"] = "https://media.invalid/new"
        self.assertFalse(delivery.resume_uploads(f.q, "p", "r")["issues"])
        self.assertFalse(pending.exists())
        self.assertTrue((f.work / "damaged-upload-records" / pending.name).is_file())
        f.q.deliver("p", "r", "C", f.picture)
        self.assertTrue(delivery.verify_uploads(f.q, "p", "r")["complete"])
        self.assertEqual(f.q.uploads, ["A","C"])

    def test_pre_upgrade_closure_needs_matching_historical_receipts(self):
        f = self.fixture(approval_fixture.DecisionTests)
        for asset in ("A", "C"):
            f.q.deliver("p", "r", asset, f.picture)
        report = delivery.verify_uploads(f.q, "p", "r", cleanup=False)
        self.assertTrue(report["complete"])
        report.pop("environment")
        report.pop("verifiedOutputs")
        art.write_record(f.work / "upload-verification.json", report)
        original = f.work / "originals" / "A.png"
        original.parent.mkdir()
        original.write_bytes(b"temporary")
        path = f.work / "upload-acks" / delivery.record_name("C")
        ack = art.read_record(path)
        art.write_record(path, {**ack, "sha256": "0" * 64})
        f.q.dispatch("C")
        f.q.task["runId"] = "successor"
        cleanup.clean_cache(f.q, apply=True)
        self.assertTrue(original.exists())
        art.write_record(path, ack)
        cleanup.clean_cache(f.q, apply=True)
        self.assertFalse(original.exists())

    def test_video_frame_receipt_is_bound_to_member_run_version_and_bytes(self):
        from scripts import repaint_video as video
        f = self.fixture(artwork_fixture.ArtworkTests)
        group, _ = f.prepare()
        f.q.dispatch("BA","C")
        asset = "A"
        info = f.q.items[asset]
        info.update(episodeId="ep", refTime=0, sourceVideoUrl="https://media.invalid/episode")
        group = art.group_inputs(f.q,"p")["items"][0]
        def extract(args, **kwargs):
            Image.new("RGB", (8, 8), "orange").save(args[-1], "JPEG")
        with patch.object(video, "media_file", return_value=(f.png, 2)), patch.object(video.subprocess, "run", side_effect=extract):
            result = video.review(f.q,"p","r",asset)
        review = f.costume(group, asset)
        review["frameFile"] = result["frames"][0]["path"]
        self.assertIn("本组服饰设计", art.artwork_prompt(f.q,"p",group["inputId"],"试装",costume_review=review))
        with self.assertRaisesRegex(ValueError, "原图|取材"):
            art.artwork_prompt(f.q,"p",group["inputId"],"试装",costume_review=dict(review, assetId="B"))
        from pathlib import Path
        Image.new("RGB", (8, 8), "purple").save(Path(review["frameFile"]), "JPEG")
        with self.assertRaisesRegex(ValueError, "邻镜"):
            art.artwork_prompt(f.q,"p",group["inputId"],"试装",costume_review=review)
