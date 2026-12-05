import copy
import hashlib
import io
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests
from PIL import Image

from scripts import repaint_delivery as delivery
from scripts import repaint_queue
from scripts.repaint_cleanup import local_hold, read_record


with io.BytesIO() as sample:
    Image.new("RGB", (32, 24), "navy").save(sample, "PNG")
    PNG = sample.getvalue()
DIGEST = hashlib.sha256(PNG).hexdigest()


class UploadTransportTests(unittest.TestCase):
    def test_candidate_post_streams_from_byte_zero_on_each_attempt(self):
        self.enterContext(patch.dict(repaint_queue.settings["prod"], assigned_api_base="https://example.invalid"))
        queue = repaint_queue.Queue({"REPAINT_API_BASE_URL": "https://example.invalid",
                                     "REPAINT_API_KEY": "test"})
        route = "/repaint/projects/p/runs/r/assets/A/candidates"
        payload = PNG + bytes(range(256)) * 256
        response = requests.Response()
        response.status_code = 200
        response._content = b"{}"
        with patch.object(requests.adapters.HTTPAdapter, "send", return_value=response) as send:
            for _ in range(2):
                queue.request(route, "POST", data=payload)
                request = send.call_args.args[0]
                self.assertEqual(send.call_args.kwargs["timeout"], (120, 120))
                self.assertEqual(request.headers["Content-Length"], str(len(payload)))
                self.assertNotIn("Transfer-Encoding", request.headers)
                self.assertEqual(request.body.read(16384), payload[:16384])
                self.assertEqual(request.body.read(), payload[16384:])
            queue.request("/projects/p")
            self.assertEqual(send.call_args.kwargs["timeout"], (12, 120))
            queue.request("/repaint/projects/p/runs", "POST", json={"token": "test"})
            self.assertEqual(send.call_args.kwargs["timeout"], (12, 120))


class LocalQueue(repaint_queue.Queue):
    """In-memory platform. Exercise Queue, its public CLI and its real disk journal."""

    def __init__(self, directory, project="p", run="r"):
        self.runs_dir = directory
        self.project, self.run = project, run
        self.item = {"assetId": "A", "type": "character", "inputUrl": "https://media.invalid/source",
                     "memberIds": ["A"], "done": False, "variantId": None, "currentVariantId": "v0"}
        self.info = {"assetId": "A", "type": "character", "linkGroupId": None, "linkGroupMembers": [],
                     "candidates": [{"variantId": "older"}], "primaryImage": {"variantId": "v0"},
                     "sourceImage": {"variantId": "source"}}
        self.operations = []
        self.outcomes = []
        self.fail_next_read = False

    def request(self, path, method="GET", **kwargs):
        self.operations.append((method, path))
        if self.fail_next_read and method == "GET":
            self.fail_next_read = False
            raise requests.Timeout()
        status = 2 if self.item["done"] else 3
        if method == "GET":
            if path == f"/projects/{self.project}":
                return {"projectId": self.project, "repaintStatus": status, "repaintTask": {
                    "runId": self.run, "status": status, "done": int(self.item["done"]),
                    "items": [copy.deepcopy(self.item)]}}
            if path == "/projects":
                return {"items": [{"projectId": self.project, "repaintStatus": status}]}
            if path == f"/projects/{self.project}/assets/A":
                return copy.deepcopy(self.info)
            if path == f"/projects/{self.project}/assets":
                return {"items": [copy.deepcopy(self.info)]}
        if method != "POST" or path != f"/repaint/projects/{self.project}/runs/{self.run}/assets/A/candidates":
            raise AssertionError((method, path))
        assert kwargs["data"] == PNG and kwargs["params"] == {"setAsPrimary": "true"}
        assert kwargs["content_type"] == "image/png"
        action = self.outcomes.pop(0)
        if action == "miss":
            raise requests.Timeout()
        if action == "interrupted":
            raise SystemExit("worker terminated")
        if action == "candidate":
            self.info["candidates"].append({"variantId": "pending"})
            raise requests.Timeout()
        if action == "saved":
            raise delivery.PlatformError("HTTP 503 candidateSaved=true", 503, candidate_saved=True)
        if action == "limited":
            raise delivery.PlatformError("HTTP 429 Retry-After=60", 429, "60")
        if action == "unknown":
            self.fail_next_read = True
            raise requests.Timeout()
        self.item.update(done=True, variantId="v1", currentVariantId="v1")
        self.info["primaryImage"] = {"variantId": "v1", "url": "https://media.invalid/result"}
        if action == "lost":
            raise requests.Timeout()
        if action == "ack_then_disconnect":
            self.fail_next_read = True
        return {"assetId": "A", "runId": self.run, "done": True, "variantId": "v1"}

    @property
    def posts(self):
        return sum(method == "POST" for method, path in self.operations)


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.queue = LocalQueue(Path(temp.name).resolve() / "runs")
        self.folder = self.queue.workdir("p", "r")
        self.folder.mkdir(parents=True)
        (self.folder / "started").touch()
        delivery.write_record(self.folder / "start-receipt.json", {"environment": "prod", "projectId": "p", "runId": "r",
                     "status": 3, "source": "patch-response", "ownershipConfirmed": True})
        self.file = self.folder / "image.png"
        self.file.write_bytes(PNG)
        self.name = delivery.record_name("A")
        self.ack = self.folder / "upload-acks" / self.name
        self.pending = self.folder / "upload-pending" / self.name
        self.patcher = patch.object(delivery.time, "sleep")
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        session = MagicMock()
        session.__enter__.return_value = session
        response = session.get.return_value.__enter__.return_value
        response.status_code = 200
        response.is_redirect = False
        response.iter_content.side_effect = lambda size: iter([PNG[:8], PNG[8:]])
        media_session = patch.object(delivery.requests, "Session", return_value=session)
        media_session.start()
        self.addCleanup(media_session.stop)
        media = patch.object(delivery, "media_digest", wraps=delivery.media_digest)
        self.media = media.start()
        self.addCleanup(media.stop)

    def send(self):
        return self.queue.deliver("p", "r", "A", self.file)

    def test_disconnect_and_windows_file_contention_do_not_duplicate_upload(self):
        self.queue.outcomes = ["ack_then_disconnect"]
        verified = self.folder / "upload-verified" / self.name
        faults = {self.ack: [5, 32], self.pending: [33], verified: [5, 32]}
        replace = Path.replace
        def busy(source, target):
            if self.queue.posts and faults.get(target):
                error = PermissionError("busy")
                error.winerror = faults[target].pop(0)
                raise error
            return replace(source, target)
        with patch.object(Path, "replace", busy):
            with self.assertRaises(requests.Timeout):
                self.send()
            self.assertEqual(read_record(self.ack)["receipt"]["variantId"], "v1")
            self.assertTrue(self.send()["alreadyDelivered"])
        self.assertTrue(all(not codes for codes in faults.values()))
        self.assertFalse(self.pending.exists())
        self.assertEqual(read_record(verified)["sha256"], DIGEST)
        self.assertEqual(self.queue.posts, 1)

    def test_rename_failure_preserves_previous_record_and_reports_error(self):
        delivery.write_record(self.pending, {"attempts": 1})
        for code, calls in ((5, 6), (112, 1)):
            error = OSError("cannot replace")
            error.winerror = code
            with self.subTest(code=code), patch.object(Path, "replace", side_effect=error) as replace:
                with self.assertRaises(OSError) as failure:
                    delivery.write_record(self.pending, {"attempts": 2})
                self.assertIs(failure.exception, error)
                self.assertEqual(replace.call_count, calls)
                self.assertEqual(read_record(self.pending), {"attempts": 1})
                self.assertEqual(list(self.pending.parent.iterdir()), [self.pending])

    def test_invalid_scene_never_posts_or_binds_an_upload_journal(self):
        self.queue.item["type"] = self.queue.info["type"] = "scene"
        Image.new("RGB", (1672, 941)).save(self.file)
        with self.assertRaisesRegex(ValueError, "16:9"):
            self.send()
        self.assertEqual(self.queue.posts, 0)
        self.assertFalse(self.pending.exists())

    def archived_crops(self):
        directory = self.folder.parents[1] / "pre-dispatch" / "artwork" / "accepted" / ("b" * 64)
        directory.mkdir(parents=True)
        photo = Image.new("RGB", (34, 21), "green")
        def save(image):
            buf = io.BytesIO()
            image.save(buf, format="PNG")
            contents = buf.getvalue()
            path = directory / (hashlib.sha256(contents).hexdigest() + ".png")
            path.write_bytes(contents)
            return path
        original = save(photo)
        corrected = save(photo.crop((1, 1, 33, 19)))
        self.queue.item["type"] = self.queue.info["type"] = "scene"
        self.queue.info["candidates"] = []
        delivery.write_record(self.folder / "task-inputs.json", {"projectId": "p", "runId": "r", "items": [self.queue.item]})
        state = {"projectId": "p", "runId": "r", "assetId": "A", "file": str(original), "sha256": original.stem,
                 "capturedBeforeUpload": True, "attempts": 1, "readOnly": True, "holdReason": delivery.LOCAL_RATIO_HOLD,
                 "baseline": delivery.baseline(self.queue.item, self.queue.info)}
        delivery.write_record(self.pending, state)
        self.queue.command = "deliver-groups"
        self.queue.delivery_images = {"A": corrected.stem}
        return original, corrected, state

    def test_named_crop_rechecks_and_keeps_prior_attempts(self):
        original, corrected, state = self.archived_crops()
        request = self.queue.request
        reads = []
        def respond(route, method="GET", **kwargs):
            if method == "GET":
                reads.append(route)
                return request(route)
            self.assertEqual(kwargs["data"], corrected.read_bytes())
            self.assertGreaterEqual(reads.count("/projects/p/assets/A"), 3)
            self.queue.item.update(done=True, variantId="v1", currentVariantId="v1")
            self.queue.info["primaryImage"] = {"variantId": "v1"}
            return {"assetId": "A", "runId": "r", "done": True, "variantId": "v1"}
        with patch.object(self.queue, "check_artwork_upload"), patch.object(self.queue, "request", side_effect=respond):
            receipt = self.queue.deliver("p", "r", "A", corrected)
        self.assertTrue(receipt["done"])
        result = read_record(self.folder / "upload-verified" / self.name)
        self.assertEqual((result["attempts"], result["superseded"], result["sha256"]), (2, state, corrected.stem))

    def test_replacement_checks_unchanged_platform_and_honors_other_holds(self):
        _, corrected, state = self.archived_crops()
        with patch.object(self.queue, "check_artwork_upload"):
            with patch.object(delivery.time, "sleep", side_effect=lambda _: self.queue.info["candidates"].append("late")):
                with self.assertRaisesRegex(ValueError, "快照"):
                    self.queue.deliver("p", "r", "A", corrected)
        self.assertEqual(state, read_record(self.pending))
        self.assertEqual(self.queue.posts, 0)
        state["holdReason"] = "审批拒绝"
        self.assertFalse(delivery.verified_ratio_crop(self.folder, state, corrected))
        state.update(holdCode="scene-aspect-ratio", holdReason="本地导出待裁切")
        self.assertTrue(delivery.verified_ratio_crop(self.folder, state, corrected))
        state.update(holdCode="approval-denied", holdReason=delivery.LOCAL_RATIO_HOLD)
        self.assertFalse(delivery.verified_ratio_crop(self.folder, state, corrected))
        state.pop("holdCode")
        state["holdReason"] = delivery.LOCAL_RATIO_HOLD
        state["inFlightUntil"] = delivery.time.time() + 600
        self.assertFalse(delivery.verified_ratio_crop(self.folder, state, corrected))

    def test_poll_reopens_identity_review_when_frame_annotations_change(self):
        frames = [{"frameId": "f", "timeSeconds": 1.583, "position": "画面右侧", "url": "signed-1"}]
        original = self.queue.request

        def get(path, method="GET", **kwargs):
            if path == "/projects/p/assets/A/candidate-frames" and method == "GET":
                return {"assetId": "A", "sourceImageVariantId": "source", "frames": frames}
            return original(path, method, **kwargs)

        self.queue.environment = "prod"
        record = {"environment": "prod", "projectId": "p", "runId": "r", "status": "awaiting-item-review",
                  "identityReviewPending": ["A"]}
        path = self.folder / "dispatch.json"
        delivery.write_record(path, record)
        with patch.object(self.queue, "request", side_effect=get):
            row, = self.queue.pending()["resume"]
            change, = row["identityReviewChanges"]
            self.assertEqual(change["assetId"], "A")
            self.assertEqual(read_record(path), record)
            record["identityReviewEvidence"] = {"A": change["evidenceSha256"]}
            delivery.write_record(path, record)
            frames[0]["url"] = "signed-2"
            self.assertNotIn("identityReviewChanges", self.queue.pending()["resume"][0])
            self.assertEqual(self.queue.pending()["resume"][0]["identityReviewDue"][0]["assetId"], "A")
            record.update(status="dispatched", threadId="owner")
            delivery.write_record(path, record)
            with patch.dict("os.environ", {"CODEX_THREAD_ID": "owner"}), patch("time.time", return_value=1000):
                check = self.queue.record_identity_review("p", "r", "A", change["evidenceSha256"], "复查邻镜，右侧脸部遮挡")
                self.assertEqual(check["nextCheckAt"], 1300)
                self.assertNotIn("identityReviewDue", self.queue.pending()["resume"][0])
            with patch("time.time", return_value=1301):
                self.assertIn("identityReviewDue", self.queue.pending()["resume"][0])
            frames[0]["note"] = "与持喇叭男子同框"
            updated, = self.queue.pending()["resume"][0]["identityReviewChanges"]
            self.assertNotEqual(updated["evidenceSha256"], change["evidenceSha256"])

    def test_poll_returns_independent_face_work_with_unresolved_identity_and_delivered_sibling(self):
        self.queue.environment = "prod"
        record = {"environment": "prod", "projectId": "p", "runId": "r", "status": "awaiting-item-review",
                  "identityReviewPending": ["X"], "continuityReviewPending": ["A", "B", "X"]}
        delivery.write_record(self.folder / "dispatch.json", record)
        original = self.queue.detail
        def details(project):
            task = original(project)
            task["items"].extend([dict(self.queue.item, assetId="B", memberIds=["B"], done=True),
                                  dict(self.queue.item, assetId="X", memberIds=["X"])])
            return task
        with patch.object(self.queue, "detail", side_effect=details), patch.object(
                self.queue, "candidate_frames", return_value={"evidenceSha256":"unchanged"}):
            entry, = self.queue.pending()["resume"]
            self.assertEqual(entry["continuityRedraw"], ["A"])
            self.assertEqual(entry["continuityAfterDelivery"], ["B"])
            self.assertIn("identityReviewChanges", entry)
            delivery.write_record(self.folder / "scope.json", {"excludedAssetIds":["A"]})
            self.assertNotIn("continuityRedraw", self.queue.pending()["resume"][0])
        self.assertFalse(any(method != "GET" for method, _ in self.queue.operations))

    def test_review_notification_failure_does_not_repeat_upload(self):
        self.queue.outcomes=["ok"]
        ticket = "0"*32+"."+"f"*64
        with patch.object(repaint_queue.requests,"post",side_effect=requests.Timeout()) as post:
            receipt = self.cli("deliver","p","r","A",self.file,"--review-ticket",ticket)
            self.assertEqual(receipt["reviewNotice"],"pending-reconciliation")
            self.assertTrue(receipt["done"])
            self.assertEqual(self.queue.posts,1)
            self.cli("notify-review","p","A","v1","--review-ticket",ticket)
            self.assertEqual(self.queue.posts,1)
            self.assertEqual(post.call_args.kwargs["json"],{"projectId":"p","assetId":"A","variantId":"v1"})

    def cli(self, *args):
        output = io.StringIO()
        with patch.object(repaint_queue, "configuration"), patch.object(repaint_queue, "Queue", return_value=self.queue), \
                patch("sys.argv", ["repaint_queue.py", *map(str, args)]), redirect_stdout(output):
            repaint_queue.main()
        return json.loads(output.getvalue())

    def test_lost_response_recovered_from_identical_bytes_without_second_post(self):
        self.queue.outcomes = ["lost"]
        self.assertTrue(self.cli("deliver", "p", "r", "A", self.file)["done"])
        self.assertEqual(self.queue.posts, 1)
        self.assertTrue(read_record(self.ack)["recoveredFromReadback"])
        self.assertTrue(self.cli("verify-uploads", "p", "r")["complete"])

    def test_confirmed_absent_retries_only_this_asset(self):
        self.queue.outcomes = ["miss", "ok"]
        self.assertTrue(self.send()["done"])
        self.assertEqual(self.queue.posts, 2)
        self.assertNotIn("recoveredFromReadback", read_record(self.ack))
        self.assertFalse(self.pending.exists())
        self.media.assert_not_called()

    def test_delayed_commit_between_readbacks_prevents_second_post(self):
        self.queue.outcomes = ["miss"]
        def commit(_):
            self.queue.item.update(done=True, variantId="v1", currentVariantId="v1")
            self.queue.info["primaryImage"] = {"variantId": "v1", "url": "https://media.invalid/result"}
        with patch.object(delivery.time, "sleep", side_effect=commit):
            self.assertTrue(self.send()["done"])
        self.assertTrue(read_record(self.ack)["recoveredFromReadback"])
        self.assertEqual(self.queue.posts, 1)

    def test_legacy_uncertain_upload_with_existing_candidate_is_only_read_back(self):
        delivery.write_record(self.folder / "delivery-pending.json", {"A": "previous timeout"})
        with self.assertRaisesRegex(ValueError, "旧版"):
            self.send()
        self.assertEqual(self.queue.posts, 0)
        self.assertTrue(self.pending.exists())

    def test_candidate_uncertain_stays_pending_across_restart(self):
        self.queue.outcomes = ["candidate"]
        with self.assertRaises(ValueError):
            self.send()
        self.assertTrue(self.cli("resume-uploads", "p", "r")["issues"])
        self.assertTrue(self.pending.exists())
        self.assertEqual(self.queue.posts, 1)
        self.assertFalse(self.ack.exists())

    def test_explicitly_saved_candidate_never_reposted_even_if_not_visible(self):
        self.queue.outcomes = ["saved"]
        with self.assertRaises(ValueError):
            self.send()
        self.assertTrue(self.cli("resume-uploads", "p", "r")["issues"])
        self.assertEqual(self.queue.posts, 1)

    def test_wrong_media_hash_stays_unverified(self):
        self.queue.outcomes = ["lost"]
        self.media.return_value = "different"
        with self.assertRaises(ValueError):
            self.send()
        self.assertFalse(self.ack.exists())
        self.assertFalse(self.cli("verify-uploads", "p", "r")["complete"])
        self.assertEqual(self.queue.posts, 1)

    def test_final_ack_survives_readback_outage_and_scheduler_finds_closed_run(self):
        self.queue.outcomes = ["ack_then_disconnect"]
        with self.assertRaises(requests.Timeout):
            self.send()
        self.assertTrue(self.ack.exists())
        self.assertTrue(local_hold(self.folder))
        recovering = self.cli("poll")["resume"][0]
        self.assertTrue(recovering["readbackOnly"])
        self.assertEqual(recovering["uploadStates"], [{"assetId": "A", "stage": "awaiting-receipt-verification"}])
        with patch.object(repaint_queue, "ROOT", self.folder.parents[3]):
            with self.queue.start("p", "r") as started:
                self.assertTrue(started["readbackOnly"])
                self.assertEqual(self.cli("resume-uploads", "p", "r")["confirmed"], 1)
                self.assertTrue(self.cli("verify-uploads", "p", "r")["complete"])
        self.assertFalse(local_hold(self.folder))
        self.assertFalse(self.cli("poll")["resume"])
        self.assertEqual(self.queue.posts, 1)
        self.media.assert_not_called()

    def test_scope_changed_while_readback_failed(self):
        self.queue.outcomes = ["unknown"]
        with self.assertRaises(requests.Timeout):
            self.send()
        delivery.write_record(self.folder / "scope.json", {"excludedAssetIds": ["A"]})
        self.assertTrue(self.cli("resume-uploads", "p", "r")["issues"])
        self.assertEqual(self.queue.posts, 1)

    def test_changed_file_cannot_be_retried(self):
        self.queue.outcomes = ["unknown"]
        with self.assertRaises(requests.Timeout):
            self.send()
        self.file.write_bytes(PNG + b"edited")
        self.assertTrue(self.cli("resume-uploads", "p", "r")["issues"])
        self.assertEqual(self.queue.posts, 1)

    def test_rate_limit_honors_deadline_across_calls(self):
        self.queue.outcomes = ["limited", "ok"]
        with patch.object(delivery.time, "time", return_value=1000):
            with self.assertRaises(delivery.PlatformError):
                self.send()
        with patch.object(delivery.time, "time", return_value=1059):
            self.assertIn("deferred", self.cli("resume-uploads", "p", "r"))
            self.assertEqual(self.queue.posts, 1)
        with patch.object(delivery.time, "time", return_value=1061):
            self.assertEqual(self.cli("resume-uploads", "p", "r")["confirmed"], 1)
        self.assertEqual(self.queue.posts, 2)

    def test_rate_limited_first_read_is_resumable(self):
        self.queue.outcomes = ["ok"]
        with patch.object(delivery.time, "time", return_value=1000), \
                patch.object(self.queue, "detail", side_effect=delivery.PlatformError("HTTP 429", 429, "20")):
            with self.assertRaises(delivery.PlatformError):
                self.send()
        self.assertEqual(self.queue.posts, 0)
        self.assertTrue(self.pending.exists())
        with patch.object(delivery.time, "time", return_value=1021):
            self.assertEqual(self.cli("resume-uploads", "p", "r")["confirmed"], 1)
        self.assertEqual(self.queue.posts, 1)

    def test_other_assets_continue_when_one_record_is_unresolvable(self):
        self.queue.outcomes = ["unknown", "ok"]
        with self.assertRaises(requests.Timeout):
            self.send()
        delivery.write_record(self.pending.parent / "0000.json",
                              {"assetId": "B", "projectId": "p", "runId": "r"})
        result = self.cli("resume-uploads", "p", "r")
        self.assertEqual((result["confirmed"], len(result["issues"])), (1, 1))

    def test_repeat_timeout_budget_survives_restart(self):
        self.queue.outcomes = ["miss"] * 10
        with patch.object(delivery,"MAX_POSTS",3):
            with self.assertRaisesRegex(ValueError,"3 次"):
                self.send()
        self.assertEqual(self.queue.posts,3)
        resumed = self.cli("resume-uploads", "p", "r")
        self.assertTrue(resumed["issues"])
        self.assertEqual(self.queue.posts,10,resumed)
        self.assertEqual(delivery.read_record(self.pending)["attempts"],10)
        self.assertTrue(self.cli("resume-uploads", "p", "r")["issues"])
        self.assertEqual(self.queue.posts,10)

    def test_crashed_worker_leaves_time_for_inflight_post_to_finish(self):
        self.queue.outcomes = ["interrupted", "ok"]
        with patch.object(delivery.time, "time", return_value=1000):
            with self.assertRaises(SystemExit):
                self.send()
        with patch.object(delivery.time, "time", return_value=1001):
            self.assertTrue(self.cli("resume-uploads", "p", "r")["issues"])
            self.assertEqual(self.queue.posts, 1)
        with patch.object(delivery.time, "time", return_value=1151):
            self.assertEqual(self.cli("resume-uploads", "p", "r")["confirmed"], 1)
        self.assertEqual(self.queue.posts, 2)

    def test_grouped_members_share_one_post_and_are_checked_again_at_close(self):
        self.queue.item["memberIds"] = ["A", "B"]
        self.queue.info.update(linkGroupId="group", linkGroupMembers=[{"assetId": "B"}])
        self.queue.outcomes = ["ok"]
        self.send()
        rows = [self.queue.info, {"assetId": "B", "linkGroupId": "group",
                                  "primaryImage": {"variantId": "member-variant", "url": "https://media.invalid/member"}}]
        with patch.object(self.queue, "assets", return_value={"items": rows}):
            self.assertTrue(self.cli("verify-uploads", "p", "r")["complete"])
            with patch.object(delivery, "media_digest", return_value="wrong-picture"):
                result = self.cli("verify-uploads", "p", "r")
                self.assertFalse(result["complete"])
                self.assertIn("同组成员 B", result["issues"][0]["reason"])
            rows.pop()
            self.assertFalse(self.cli("verify-uploads", "p", "r")["complete"])
        self.assertEqual(self.queue.posts, 1)

    def test_wrong_thread_and_opening_group_drift_prevent_any_post(self):
        with patch.object(self.queue, "assignment_problem", return_value={"reason": "wrong-thread"}):
            with self.assertRaises(ValueError):
                self.send()
        delivery.write_record(self.folder / "input-versions.json", {"A": {"linkGroupId": "previous"}})
        with self.assertRaisesRegex(ValueError, "开工快照"):
            self.send()
        self.assertEqual(self.queue.posts, 0)

    def test_no_cross_asset_or_cross_run_receipt_accepted(self):
        self.queue.outcomes = ["ok"]
        self.send()
        ack = read_record(self.ack)
        ack["receipt"]["runId"] = "other"
        delivery.write_record(self.ack, ack)
        with self.assertRaises(ValueError):
            self.send()
        self.assertFalse(self.cli("verify-uploads", "p", "r")["complete"])
        self.assertEqual(self.queue.posts, 1)

    def test_two_deliveries_only_post_once(self):
        self.queue.outcomes = ["ok"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.send) for _ in range(2)]
            self.assertTrue(all(f.result()["done"] for f in futures))
        self.assertEqual(self.queue.posts, 1)

    def test_group_changes_detected_on_close(self):
        self.queue.outcomes = ["ok"]
        self.send()
        self.queue.info["linkGroupId"] = "new-group"
        result = self.cli("verify-uploads", "p", "r")
        self.assertFalse(result["complete"])
        self.assertEqual(result["issues"][0]["assetId"], "A")

    def test_dispatch_mixing_two_local_designs_blocks_upload(self):
        self.queue.environment = "test"
        self.queue.item["memberIds"] = ["A", "B"]
        self.queue.info.update(linkGroupId="g", linkGroupMembers=[{"assetId": "B"}])
        delivery.write_record(self.queue.workdir("p").parent / "pre-dispatch/plan.json", {
            "projectId": "p", "environment": "test", "groups": [{"assetIds": ["A"]}, {"assetIds": ["B"]}]})
        with self.assertRaisesRegex(ValueError, "需要不同成图"):
            self.send()
        self.assertEqual(self.queue.posts, 0)

    def test_verified_post_run_link_preserves_receipt_but_detects_later_drift(self):
        self.queue.outcomes = ["ok"]
        self.send()
        self.queue.info["linkGroupId"] = "new-group"
        change = {"before": {"linkGroupId": None, "memberIds": ["A"], "primaryVariantId": "v1"},
                  "after": {"linkGroupId": "new-group", "memberIds": ["A", "B"], "primaryVariantId": "v1"}}
        delivery.write_record(self.folder / "post-run-links.json", {"A": change})
        rows = [self.queue.info, {"assetId": "B", "linkGroupId": "new-group"}]
        with patch.object(self.queue, "assets", return_value={"items": rows}):
            self.assertTrue(self.cli("verify-uploads", "p", "r")["complete"])
            rows.append({"assetId": "C", "linkGroupId": "new-group"})
            self.assertFalse(self.cli("verify-uploads", "p", "r")["complete"])

    def test_older_raw_receipt_verified_against_opening_evidence(self):
        self.queue.item.update(done=True, variantId="v9", currentVariantId="v9")
        self.queue.info["primaryImage"] = {"variantId": "v9", "url": "https://media.invalid/v9"}
        delivery.write_record(self.ack, {"assetId": "A", "sha256": DIGEST, "receipt": {
            "assetId": "A", "runId": "r", "done": True, "variantId": "v9"}})
        delivery.write_record(self.folder / "input-versions.json", {"A": {"linkGroupId": None}})
        delivery.write_record(self.folder / "task-inputs.json",
                              {"projectId": "p", "runId": "r", "items": [self.queue.item]})
        self.assertTrue(self.cli("verify-uploads", "p", "r")["complete"])
        self.assertTrue(self.send()["alreadyDelivered"])
        self.assertEqual(self.queue.posts, 0)

    def test_corrected_primary_preserves_closure_and_detects_drift(self):
        self.queue.outcomes = ["ok"]
        self.send()
        self.assertTrue(self.cli("verify-uploads", "p", "r")["complete"])
        closure = self.folder / "upload-verification.json"
        original = closure.read_bytes()
        digest = "c" * 64
        change = dict(stage="verified", runId="r", projectId="p", assetId="A", memberIds=["A"],
                      previous=dict(variantId="v1", sha256=DIGEST), sha256=digest, variantId="v2")
        delivery.write_record(self.folder / "post-close-corrections" / (digest + ".json"), change)
        self.queue.info["primaryImage"] = {"variantId": "v2", "url": "https://media.invalid/v2"}
        self.queue.item["currentVariantId"] = "v2"
        with patch.object(delivery, "primary_digest", side_effect=[digest, "changed"]):
            self.assertTrue(self.cli("verify-uploads", "p", "r")["complete"])
            self.assertFalse(self.cli("verify-uploads", "p", "r")["complete"])
        self.assertEqual(closure.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
