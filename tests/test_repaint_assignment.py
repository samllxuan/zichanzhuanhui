import copy
import hashlib
import io
import json
import os
import tempfile
import unittest
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch
from uuid import uuid4

import requests
from PIL import Image

from scripts import repaint_queue, repaint_worker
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
        if path == "/projects":
            for row in reply["items"]:
                row["projectId"] = self.project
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

    def start_new_window(self, *, expect_text=False):
        worker, scheduler = str(uuid4()), str(uuid4())
        owner = dict(self.owner, schedulerThreadId=scheduler, slotReserved=True, reservationId="slot",
                     authorizationThreadId=str(uuid4()), authorizationTurnId=str(uuid4()),
                     authorizationUserItemId=str(uuid4()))
        del owner["threadId"]
        write_record(self.assignment.folder / "dispatch.json", owner)
        rpc = MagicMock()
        def call(method, params):
            if method == "thread/start":
                return {"thread": {"id": worker, "projectId": "workspace"}, "cwd": str(self.root),
                        "model": repaint_worker.MODEL, "reasoningEffort": "high", "approvalPolicy": "on-request",
                        "approvalsReviewer": "auto_review"}
            if method == "thread/name/set":
                return {}
            self.assertEqual(method, "turn/start")
            self.assertIn("record-generation", params["input"][0]["text"])
            self.assertEqual("本轮启用 readableTextReview" in params["input"][0]["text"], expect_text)
            return {"turn": {"id": "isolated-turn"}}
        rpc.call.side_effect = call
        rpc.wait.return_value = "completed"
        with patch.dict(os.environ, CODEX_THREAD_ID=scheduler), patch.object(repaint_worker, "project_at", return_value="workspace"), \
                patch.object(repaint_worker, "original_message", return_value="测试授权"):
            result = repaint_worker.run_worker(repaint_queue.Queue(self.credentials.return_value), self.assignment,
                                               self.root.resolve(), rpc)
        self.assertEqual(result["threadId"], worker)
        self.enterContext(patch.dict(os.environ, CODEX_THREAD_ID=worker))

    def test_assigned_character_redraw_to_verified_primary(self):
        settings = self.root / "runs" / ".dispatch" / "scheduler.json"
        write_record(settings, {"environment": "prod", "artworkVersion": 2})
        for item in self.api.task["items"]:
            item["type"] = "character"
        for row in self.api.items.values():
            row.update(type="character", character={"age": "青年"})
        self.capture()
        write_record(settings, {"environment": "prod", "artworkVersion": 1})
        self.capture()
        self.assertEqual(self.assignment.snapshot()["artworkVersion"], 2)
        self.start_new_window()
        work = self.assignment.folder
        plan = work / "plan.json"
        write_record(plan, {"environment": "prod", "projectId": self.project, "runId": self.seed,
                            "groups": [{"assetIds": ["A", "B"]}]})
        self.run_command("prepare-links", self.project, plan, "--repaint")
        with patch("sys.stdin") as stdin, patch("scripts.repaint_approval.wait_for_release", return_value="terminal-closed"):
            stdin.isatty.return_value = True
            self.run_command("start", self.project, self.next_run)
        faces = work.parents[1] / "pre-dispatch" / "artwork" / "faces"
        write_record(faces / "cast.json", {"environment": "prod", "projectId": self.project,
                     "assetPersonIds": {"A": "actor", "B": "actor"}, "castingRoles": {"actor": "lead"}, "portraits": {}})
        inventory = self.run_command("cast-inventory", self.project)
        self.assertEqual(inventory["environment"], "prod")
        group, = self.run_command("group-inputs", self.project)["items"]
        key = group["inputId"]
        image = work / "result.png"
        Image.new("RGB", (32, 24), "navy").save(image)
        original = image.read_bytes()
        library = MagicMock(bucket="test", prefix="people/")
        library.catalog.return_value = {"bucket": "test", "prefix": "people/", "objects": {
            "people/actor.png": {"category": "people", "etag": "version", "bytes": len(original)}}}
        library.fetch.return_value = image
        with patch.object(repaint_queue.artwork.casting, "FaceLibrary", return_value=library):
            page = self.run_command("face-options", self.project, key, "--category", "people")
            with Image.open(page["sheet"]) as sheet:
                sheet.load()
                self.assertGreater(sheet.width, 0)
            choice = self.run_command("face-choice", self.project, key, "--catalog-id", page["catalogId"],
                                      "--reason", "已比对该角色的气质与原帧", "--key", "people/actor.png")
            restored = self.run_command("face-options", self.project, key)
            self.assertEqual(Path(restored["referenceImage"]).read_bytes(), original)
        self.assertEqual(choice["sourceSha256"], hashlib.sha256(original).hexdigest())
        costume, design, review = (work / name for name in ("costume.json", "design.txt", "review.json"))
        design.write_text("初稿", encoding="utf8")
        write_record(costume, {"projectId": self.project, "assetId": "A", "scopeId": key, "source": "description",
                              "evidence": "角色简介", "lookupResult": "邻镜也未拍到衣着",
                              "constraints": "通勤场景", "outfit": "短外套配长裤"})
        args = ["group-prompt", self.project, key, design, "--costume-review", costume, "--json"]
        first = self.run_command(*args)["generationId"]
        self.run_command("record-generation", self.project, key, first, image)
        Image.new("RGB", (32, 24), "brown").save(image)
        with self.assertRaisesRegex(ValueError, "其他 PNG"):
            self.run_command("record-generation", self.project, key, first, image)
        design.write_text("重绘，外套敞开可见衬衫", encoding="utf8")
        final = self.run_command(*args)["generationId"]
        self.assertNotEqual(first, final)
        with self.assertRaisesRegex(ValueError, "其他 PNG"):
            self.run_command("record-generation", self.project, key, first, image)
        binding = self.run_command("record-generation", self.project, key, final, image)
        portrait = faces / "actor.png"
        portrait.write_bytes(original)
        cast = read_record(faces / "cast.json")
        cast["portraits"]["actor"] = portrait.name
        write_record(faces / "cast.json", cast)
        face = dict(binding, personId="actor", portraitSha256=choice["sourceSha256"], sourceSha256=choice["sourceSha256"],
                    decision="approved", observation="颧颊一致")
        write_record(review, face)
        accept = ["accept-group", self.project, key, image, "--face-review", review]
        with self.assertRaisesRegex(ValueError, "服饰预检"):
            self.run_command(*accept)
        face["costumeObservation"] = "肩部及上胸可见短外套和内搭"
        write_record(review, dict(face, generationId=first))
        with self.assertRaisesRegex(ValueError, "摘要"):
            self.run_command(*accept)
        write_record(review, face)
        with self.assertRaisesRegex(ValueError, "assigned-run"):
            self.run_command(*accept, scoped=False)
        scope = self.root / "runs" / self.project / "auto" / self.next_run / "scope.json"
        write_record(scope, {"excludedAssetIds": ["B"]})
        with self.assertRaisesRegex(ValueError, "范围"):
            self.run_command(*accept)
        scope.unlink()
        accepted = self.run_command(*accept)
        self.assertEqual(accepted["sha256"], binding["sha256"])
        delivered = self.run_command("deliver-groups", self.project, self.next_run, "--image", "A=" + binding["sha256"])
        self.assertTrue(delivered["delivered"][0]["done"])
        self.assertTrue(self.run_command("verify-uploads", self.project, self.next_run)["complete"])
        self.assertEqual(self.api.uploads, ["A"])

    def test_unversioned_dispatch_keeps_legacy_after_rollout(self):
        self.capture()
        path = self.assignment.folder / "dispatch-inputs.json"
        old = read_record(path)
        old.pop("artworkVersion")
        write_record(path, old)
        write_record(self.root / "runs" / ".dispatch" / "scheduler.json", {"environment": "prod", "artworkVersion": 2})
        self.capture()
        self.assertEqual(read_record(path), old)
        self.assertEqual(self.assignment.snapshot()["artworkVersion"], 1)
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            self.run_command("cast-inventory", self.project)

    def test_existing_dispatch_does_not_acquire_new_text_rule(self):
        self.capture()
        record = self.assignment.folder / "dispatch-inputs.json"
        before = record.read_bytes()
        write_record(self.root / "runs/.dispatch/scheduler.json",
                     {"environment": "prod", "artworkVersion": 2, "readableTextReview": True})
        self.capture()
        self.assertEqual(record.read_bytes(), before)
        self.assertFalse(self.assignment.snapshot()["readableTextReview"])

    def test_readable_prop_after_regroup(self):
        self.check_text_dispatch("prop", "en-US", "PAY UP!")

    def test_readable_scene_after_regroup(self):
        self.check_text_dispatch("scene", "ko-KR", "출입 금지")

    def check_text_dispatch(self, kind, language, caption):
        config = self.root / "runs/.dispatch/scheduler.json"
        write_record(config, {"environment": "prod", "artworkVersion": 2, "readableTextReview": True})
        for item in self.api.task["items"]:
            item["type"] = kind
        original = "欠债还钱！" if kind == "prop" else "禁止入内"
        for row in self.api.items.values():
            row.update(type=kind, description=f'白牌上写着“{original}”')
        # The original dispatch often carries country and language on the project itself.
        describe = self.api.request
        def detail(*args, **kwargs):
            data = describe(*args, **kwargs)
            if args[0] == "/projects/p":
                data.update(targetCountry="CN", targetLanguage=language)
            return data
        self.enterContext(patch.object(self.api, "request", side_effect=detail))
        self.capture()
        self.assertEqual(self.assignment.snapshot()["textTargetLanguage"], language)
        self.start_new_window(expect_text=True)
        work = self.assignment.folder
        links, design, plan, visual, png = (work / name for name in ("links.json","design.txt","plan.json","visual.json","out.png"))
        write_record(links, {"environment":"prod", "projectId":self.project, "runId":self.seed,
                             "groups":[{"assetIds":["A","B"]}]})
        self.run_command("prepare-links", self.project, links, "--repaint")
        with patch("sys.stdin") as stdin, patch("scripts.repaint_approval.wait_for_release", return_value="terminal-closed"):
            stdin.isatty.return_value = True
            self.run_command("start", self.project, self.next_run, "--no-deliver")
        group, = self.run_command("group-inputs", self.project)["items"]
        self.assertTrue(group["readableTextReview"])
        self.assertEqual(group["textTargetLanguage"], language)
        key = group["inputId"]
        design.write_text("正面白纸，黑色手写笔，边缘有折痕", encoding="utf8")
        with self.assertRaisesRegex(ValueError, "text-review"):
            self.run_command("group-prompt", self.project, key, design, "--json")
        write_record(plan, {"sourceReview":"核对第1集纸牌正面", "languageReview":"核对标语语气和语义",
                            "targetLanguage":language, "texts":[{"sourceLanguage":"zh-CN", "sourceText":original,
                            "placement":"牌面", "targetText":caption}]})
        args = ["group-prompt", self.project, key, design, "--text-review", plan, "--json"]
        first = self.run_command(*args)
        self.assertIn(caption, first["prompt"])
        self.assertNotIn(original, first["prompt"])
        Image.new("RGB", (160,90), "gray").save(png)
        bound = self.run_command("record-generation", self.project, key, first["generationId"], png)
        proof = dict(bound, targetLanguage=language, decision="approved", observation="放大核对黑色牌面文字",
                     observedTexts={"牌面":original}, matchesLanguage=False, legible=True, extraReadableText=[])
        write_record(visual, proof)
        accept = ["accept-group", self.project, key, png, "--text-review", visual]
        with self.assertRaisesRegex(ValueError, "重绘"):
            self.run_command(*accept)
        proof.update(matchesLanguage=True, observedTexts={"牌面":caption})
        write_record(visual, proof)
        with self.assertRaisesRegex(ValueError, "退回"):
            self.run_command(*accept)
        newer = self.run_command("render-prompt", self.project, self.next_run, "A", design, "--text-review", plan, "--json")
        self.assertNotEqual(newer["generationId"], first["generationId"])
        Image.new("RGB", (160,90), "white").save(png)
        bound = self.run_command("record-generation", self.project, key, newer["generationId"], png)
        write_record(visual, dict(proof, **bound))
        passed = self.run_command(*accept)
        self.assertEqual(passed["sha256"], bound["sha256"])
        self.run_command("deliver-groups", self.project, self.next_run, "--image", "A=" + passed["sha256"])
        self.assertEqual(self.api.uploads, ["A"])

    def test_candidate_frame_evidence_matches_assigned_asset_and_source(self):
        self.capture()
        self.assignment.check_request("group-prompt", {"A": {}},
                                      f"/projects/{self.project}/assets/A/candidate-frames", "GET", {})
        with self.assertRaises(ValueError):
            self.assignment.check_request("group-prompt", {"A": {}},
                                          f"/projects/{self.project}/assets/C/candidate-frames", "GET", {})
        response = {"assetId": "A", "sourceImageVariantId": "A",
                    "frames": [{"timeSeconds": 1.583, "position": "画面右侧"}]}
        original_request = self.api.request

        def get(path, method="GET", **options):
            if path == "/projects/p/assets/A/candidate-frames" and method == "GET":
                return response
            return original_request(path, method, **options)

        with patch.object(self.api, "request", side_effect=get):
            result = self.run_command("candidate-frames", self.project, self.seed, "A")
            self.assertEqual(result["frames"], response["frames"])
            self.assertEqual(len(result["evidenceSha256"]), 64)
            with self.assertRaisesRegex(ValueError, "不在指定轮次"):
                self.run_command("candidate-frames", self.project, self.seed, "C")
            response["sourceImageVariantId"] = "old"
            with self.assertRaisesRegex(ValueError, "版本不符"):
                self.run_command("candidate-frames", self.project, self.seed, "A")
        self.assertEqual(self.writes, [])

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
        Image.new("RGB", (16, 9)).save(image)
        accepted = self.run_command("accept-group", self.project, group["inputId"], image)
        self.assertNotIn("delivery", accepted)
        queued = accepted["queuedUpload"]
        self.assertEqual((queued["runId"], queued["assetId"], queued["memberIds"], queued["sha256"]),
                         (self.next_run, "A", ["A", "B"], accepted["sha256"]))
        # A fresh scheduler process starts with only the platform and the original work directory.
        resumed, = self.run_command("poll", scoped=False)["resume"]
        self.assertEqual(resumed["readyUploads"], [{"assetId": "A", "memberIds": ["A", "B"],
                                                   "sha256": accepted["sha256"]}])
        self.assertFalse(self.api.uploads)
        write_record(work / "scope.json", {"excludedAssetIds": ["B"]})
        self.assertNotIn("readyUploads", self.run_command("poll", scoped=False)["resume"][0])
        (work / "scope.json").unlink()
        pending = work / "upload-pending" / repaint_queue.artwork.record_name("A")
        write_record(pending, {"projectId": self.project, "runId": self.next_run, "assetId": "A", "attempts": 0,
                               "readOnly": True, "file": str(image), "sha256": accepted["sha256"]})
        self.assertNotIn("readyUploads", self.run_command("poll", scoped=False)["resume"][0])
        pending.unlink()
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
        self.assertFalse(any(row.get("readyUploads") for row in self.run_command("poll", scoped=False)["resume"]))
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

    def check_disconnected_worker(self, *, committed):
        self.capture()
        folder = self.assignment.folder
        worker, scheduler = str(uuid4()), str(uuid4())
        binding = dict(self.owner, threadId=worker, schedulerThreadId=scheduler, slotReserved=True,
                       reservationId="slot", workerTransport=repaint_worker.ROUTE, hostId="local",
                       authorizationThreadId=str(uuid4()), authorizationTurnId=str(uuid4()),
                       authorizationUserItemId=str(uuid4()))
        write_record(folder / "dispatch.json", binding)
        plan = folder / "initial plan.json"
        write_record(plan, {"environment": "prod", "projectId": self.project, "runId": self.seed,
                            "groups": [{"assetIds": ["A", "B"]}]})
        attempts, applied = [], {}
        def disconnect(path, method="GET", **options):
            if method == "POST" and path.endswith("/asset-links") and not options["json"]["dryRun"]:
                key = json.dumps(options["json"], sort_keys=True)
                attempts.append(key)
                if len(attempts) == 1 and not committed:
                    raise requests.ConnectionError("disconnected before commit")
                if key not in applied:
                    applied[key] = self.transport(path, method, **options)
                if len(attempts) == 1:
                    raise requests.ConnectionError("disconnected after commit")
                return copy.deepcopy(applied[key])
            return self.transport(path, method, **options)
        self.enterContext(patch.object(repaint_queue.Queue, "request", side_effect=disconnect))
        with patch.dict(os.environ, CODEX_THREAD_ID=worker), self.assertRaises(requests.ConnectionError):
            self.run_command("prepare-links", self.project, plan, "--repaint")
        row, = self.run_command("poll", scoped=False)["prepareLinks"]
        self.assertEqual((row["projectId"], row["runId"]), (self.project, self.seed))
        self.assertEqual(self.assignment.current_run(), self.seed)
        if committed:
            with patch.dict(os.environ, CODEX_THREAD_ID=worker), self.assertRaises(ValueError):
                self.run_command("start", self.project, self.next_run)
        queue = repaint_queue.Queue(self.credentials.return_value)
        rpc = MagicMock()
        def turn(method, params):
            self.assertEqual(params["threadId"], worker)
            if method == "thread/turns/list":
                return {"data": []}
            if method == "thread/resume":
                return {"thread": {"id": worker, "projectId": "workspace"}, "cwd": str(self.root),
                        "model": repaint_worker.MODEL, "reasoningEffort": "high", "approvalPolicy": "on-request",
                        "approvalsReviewer": "auto_review"}
            self.assertEqual(method, "turn/start")
            self.assertIn(f'--assigned-run {self.seed} prepare-links {self.project} "{row["planPath"]}" --repaint',
                          params["input"][0]["text"])
            with patch.dict(os.environ, CODEX_THREAD_ID=worker):
                result = self.run_command("prepare-links", self.project, row["planPath"], "--repaint")
            self.assertTrue(result["verified"])
            self.assertEqual(result["dispatch"]["runId"], self.next_run)
            return {"turn": {"id": "reconnected"}}
        rpc.call.side_effect = turn
        rpc.wait.return_value = "completed"
        self.enterContext(patch.object(repaint_worker, "original_message", return_value="测试授权"))
        self.enterContext(patch.object(repaint_worker, "project_at", return_value="workspace"))
        self.enterContext(patch.object(repaint_worker.platform.repaint_approval, "window_review",
                                      return_value={"reviewer": "auto_review"}))
        with patch.dict(os.environ, CODEX_THREAD_ID=scheduler):
            if committed:
                item = self.api.task["items"][0]
                with patch.dict(item, assetId="B"), self.assertRaisesRegex(ValueError, "批次"):
                    repaint_worker.run_worker(queue, self.assignment, self.root, rpc)
                with patch.dict(self.api.task, status=3), self.assertRaisesRegex(ValueError, "零交付"):
                    repaint_worker.run_worker(queue, self.assignment, self.root, rpc)
                scope = queue.workdir(self.project, self.next_run) / "scope.json"
                write_record(scope, {"excludedAssetIds": ["B"]})
                with self.assertRaisesRegex(ValueError, "范围"):
                    repaint_worker.run_worker(queue, self.assignment, self.root, rpc)
                scope.unlink()
                rpc.call.assert_not_called()
            outcome = repaint_worker.run_worker(queue, self.assignment, self.root, rpc)
        self.assertEqual((outcome["status"], outcome["threadId"]), ("completed", worker))
        self.assertEqual([call.args[0] for call in rpc.call.call_args_list],
                         ["thread/turns/list", "thread/resume", "turn/start"])
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], attempts[1])
        self.assertEqual(len(applied), 1)
        self.assertNotIn("prepareLinks", self.run_command("poll", scoped=False))
        with patch.dict(os.environ, CODEX_THREAD_ID=worker):
            self.run_command("prepare-links", self.project, row["planPath"], "--repaint")
            with patch("sys.stdin") as stdin, patch("scripts.repaint_approval.wait_for_release",
                                                    return_value="terminal-closed"):
                stdin.isatty.return_value = True
                self.assertTrue(self.run_command("start", self.project, self.next_run)["working"])
            group, = self.run_command("group-inputs", self.project)["items"]
            image = folder / "scene.png"
            Image.new("RGB", (16, 9)).save(image)
            accepted = self.run_command("accept-group", self.project, group["inputId"], image)
            command = ("deliver-groups", self.project, self.next_run, "--image", "A=" + accepted["sha256"])
            self.run_command(*command)
            self.run_command(*command)
            self.assertTrue(self.run_command("verify-uploads", self.project, self.next_run)["complete"])
        self.assertEqual(self.api.uploads, ["A"])
        self.assertEqual(len(attempts), 2)

    def test_original_worker_resumes_after_lost_regroup_receipt(self):
        self.check_disconnected_worker(committed=True)

    def test_original_worker_resumes_after_uncommitted_regroup(self):
        self.check_disconnected_worker(committed=False)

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
