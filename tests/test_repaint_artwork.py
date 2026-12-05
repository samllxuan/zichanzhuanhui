import copy
import hashlib
import io
import json
import tempfile
import unittest
from contextlib import nullcontext, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import requests
from PIL import Image

from scripts import repaint_artwork as artwork
from scripts import repaint_queue
from scripts.repaint_delivery import PlatformError, write_record
from scripts.repaint_links import prepare_links
from scripts.repaint_queue import Queue


class Studio(Queue):
    def __init__(self, directory):
        self.runs_dir = directory
        self.environment = "test"
        self.items = {}
        for asset in "ABC":
            self.items[asset] = {
                "assetId": asset, "name": asset, "type": "character", "description": "校园同学",
                "episodeGenres": ["成长"], "character": {"age": "20", "subjectKind": "individual"},
                "primaryImage": {"variantId": "v0", "url": "https://media.invalid/v0"},
                "sourceImage": {"variantId": asset, "url": "https://media.invalid/" + asset},
                "linkGroupId": None, "linkGroupMembers": [], "candidates": [],
            }
        self.task = None
        self.uploads = []
        self.preview = {"token": "1" * 64, "emptyReason": None, "items": [
            {"assetId": "B", "memberIds": ["B", "A"], "linkGroupId": "g"},
            {"assetId": "C", "memberIds": ["C"], "linkGroupId": None}]}
        self.run_tokens = []

    def request(self, path, method="GET", **options):
        if path == "/repaint/projects/p/runs":
            if method == "GET":
                return copy.deepcopy(self.preview)
            assert method == "POST" and options["content_type"] == "application/json"
            self.run_tokens.append(options["json"]["token"])
            assert options["json"] == {"token": self.preview["token"]}
            self.dispatch("BA", "C")
            self.task["status"] = 1
            return {"runId": "r", "status": 1, "total": 2, "done": 0}
        if path == "/projects":
            return {"items": [{"projectId": "p", "repaintStatus": self.task["status"] if self.task else 0}]}
        if path == "/projects/p/assets" and method == "GET":
            return {"items": list(copy.deepcopy(self.items).values()), "nextCursor": None}
        if path == "/projects/p" and method == "PATCH":
            assert self.task["status"] == 1 and options["json"]["runId"] == self.task["runId"]
            self.task["status"] = 3
            return {"runId": self.task["runId"], "status": 3}
        if path == "/projects/p":
            return {"projectId": "p", "sourceStorySetting": "校园至职场", "sourceGenres": ["都市"],
                    "repaintStatus": self.task["status"] if self.task else 0,
                    "repaintTask": copy.deepcopy(self.task)}
        if path.startswith("/projects/p/assets/") and method == "GET":
            return copy.deepcopy(self.items[path.rsplit("/", 1)[1]])
        if path == "/projects/p/asset-links" and method == "POST":
            linked = []
            for group in options["json"]["groups"]:
                ids = group["assetIds"]
                if not options["json"]["dryRun"]:
                    for asset in ids:
                        self.items[asset].update(linkGroupId="g", linkGroupMembers=[a for a in ids if a != asset])
                linked.append({"assetIds": ids, "propagatedAssetIds": []})
            return {"linked": linked, "skipped": []}
        if method == "POST" and path.startswith("/repaint/projects/p/runs/r/assets/"):
            asset = path.split("/")[-2]
            assert self.task["status"] == 3 and options["params"] == {"setAsPrimary": "true"}
            self.uploads.append(asset)
            item = next(i for i in self.task["items"] if i["assetId"] == asset)
            item.update(done=True, variantId="new", currentVariantId="new")
            for a in item["memberIds"]:
                self.items[a]["primaryImage"] = {"variantId": "new", "url": "https://media.invalid/new"}
            if all(i["done"] for i in self.task["items"]):
                self.task["status"] = 2
            return {"assetId": asset, "runId": "r", "done": True, "variantId": "new"}
        raise AssertionError((method, path))

    def dispatch(self, *groups):
        self.task = {"runId": "r", "status": 3, "items": [
            {"assetId": g[0], "memberIds": list(g), "type": self.items.get(g[0], {}).get("type", "character"), "done": False,
             "inputUrl": "https://media.invalid/" + g[0], "currentVariantId": "v0", "variantId": None}
            for g in groups]}


class ArtworkTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.q = Studio(Path(tmp.name))
        def platform_frame(url):
            return hashlib.sha256(self.original_frame(url.rsplit("/", 1)[-1])).hexdigest()
        self.enterContext(patch.object(artwork.costume, "media_digest", side_effect=platform_frame))
        self.folder = artwork.artwork_folder(self.q, "p")
        self.plan = {"projectId": "p", "environment": "test", "groups": [
            {"assetIds": ["B", "A"]}, {"assetIds": ["C"]}]}
        self.png = Path(tmp.name) / "reviewed.png"
        Image.new("RGB", (32, 24), "blue").save(self.png)
        self.cast = {"projectId": "p", "environment": "test", "assetPersonIds": {"A": "one", "B": "one", "C": "two"},
                     "portraits": {"one": "one.png", "two": "two.png"}}
        faces = self.folder / "faces"
        write_record(faces / "cast.json", self.cast)
        for person in self.cast["portraits"]:
            (faces / (person + ".png")).write_bytes(self.png.read_bytes() + person.encode())

    @staticmethod
    def original_frame(member):
        stream = io.BytesIO()
        Image.new("RGB", (20, 20), tuple(hashlib.sha256(member.encode()).digest()[:3])).save(stream, "PNG")
        return stream.getvalue()

    def costume(self, group, asset=None):
        member = asset or group["memberIds"][0]
        frame = self.q.workdir("p").parent / (member + ".png")
        frame.write_bytes(self.original_frame(member))
        return {"projectId": "p", "scopeId": group["inputId"], "assetId": member, "storyColors": {}, "frameFile": frame.name,
                "source": "frame", "evidence": "对应成员正面校门镜头，上半身清楚", "originalOutfit": "单层套头毛衣",
                "constraints": "在校期间穿着便于活动", "designedCategory": "分层穿搭", "outfit": "衬衣上叠穿短夹克",
                "axis": "叠穿", "before": "单层", "after": "内外两层", "visibleDifference": "夹克敞开露出衬衣前襟"}

    @staticmethod
    def jacket_visual():
        return {"category": "分层穿搭", "front": "敞开的夹克里可见衬衣", "side": "侧面两层衣摆",
                "back": "短夹克盖住衬衣后背", "retained": {}, "axis": "叠穿", "observedShape": "内外两层",
                "difference": "原有单层套头毛衣换成夹克叠穿衬衣"}

    def face_review(self, group):
        person = self.cast["assetPersonIds"][group["memberIds"][0]]
        portrait = self.folder / "faces" / self.cast["portraits"][person]
        path = self.png.parent / (group["inputId"] + "-review.json")
        trace = {}
        if group.get("artworkVersion") == 2:
            generation = artwork.artwork_prompt(self.q, "p", group["inputId"], "按组试装",
                                                costume_review=self.costume(group), structured=True)["generationId"]
            artwork.record_generation(self.q, "p", group["inputId"], generation, self.png)
            trace = {"generationId": generation, "costumeVisual": self.jacket_visual(), "costumeObservation": "短夹克敞开，衬衫前襟在特写可见"}
        write_record(path, {**trace, "inputId": group["inputId"], "sha256": hashlib.sha256(self.png.read_bytes()).hexdigest(),
                            "personId": person, "portraitSha256": hashlib.sha256(portrait.read_bytes()).hexdigest(),
                            "decision": "approved", "observation": "眼形和眉尾与已定正脸一致"})
        return path

    def accept(self, item):
        return artwork.accept_artwork(self.q, "p", item["inputId"], self.png, self.face_review(item))

    def command(self, *args):
        output = io.StringIO()
        with patch("sys.argv", ["queue", "--env", "test", *map(str, args)]), \
                patch.object(repaint_queue, "configuration"), \
                patch.object(repaint_queue, "Queue", return_value=self.q), redirect_stdout(output):
            repaint_queue.main()
        return output.getvalue()

    def start_command(self):
        with patch.object(repaint_queue, "project_slot", return_value=nullcontext(True)), \
                patch("sys.stdin") as stdin:
            stdin.isatty.return_value = True
            return json.loads(self.command("start", "p", "r"))

    def prepare(self):
        prepare_links(self.q, "p", self.plan)
        return artwork.group_inputs(self.q, "p")["items"]

    def approve(self):
        items = self.prepare()
        for item in items:
            self.accept(item)
        return items

    def test_group_inputs_retries_only_the_interrupted_get_when_enabled(self):
        expected = self.prepare()
        original = self.q.request
        paths = []

        def interrupt(path):
            paths.append(path)
            if path == "/projects/p/assets/B" and paths.count(path) == 1:
                raise requests.ReadTimeout()
            return original(path)

        with patch.object(self.q, "request", side_effect=interrupt), patch.object(artwork.time, "sleep") as sleep:
            with self.assertRaises(requests.ReadTimeout):
                self.command("group-inputs", "p")
            sleep.assert_not_called()
            paths.clear()
            actual = json.loads(self.command("group-inputs", "p", "--retry-reads"))
            self.assertEqual(actual["items"], expected)
            self.assertEqual(paths.count("/projects/p/assets/A"), 1)
            self.assertEqual(paths.count("/projects/p/assets/B"), 2)
            sleep.assert_called_once_with(3)

    def test_group_read_retries_are_bounded_and_do_not_retry_certificate_errors(self):
        for error, attempts in ((requests.ReadTimeout(), 4), (requests.exceptions.SSLError(), 1)):
            with self.subTest(error=type(error).__name__), patch.object(self.q, "request", side_effect=error) as get, \
                    patch.object(artwork.time, "sleep") as sleep:
                with self.assertRaises(type(error)):
                    artwork.read_group_input(self.q, "/projects/p", True)
                self.assertEqual(get.call_count, attempts)
                self.assertEqual(sleep.call_count, attempts - 1)

    def test_named_delivery_leaves_other_accepted_groups_queued(self):
        self.approve()
        self.q.dispatch("BA", "C")
        digest = hashlib.sha256(self.png.read_bytes()).hexdigest()
        result = artwork.deliver_groups(self.q, "p", "r", images={"C": digest})
        self.assertEqual([row["assetId"] for row in result["delivered"]], ["C"])
        self.assertEqual(self.q.uploads, ["C"])
        self.assertFalse(self.q.task["items"][0]["done"])

    def test_prepare_without_run_then_deliver_to_different_representative_once(self):
        with self.assertRaisesRegex(ValueError, "写回"):
            artwork.group_inputs(self.q, "p")
        items = self.approve()
        self.assertIsNone(self.q.task)
        group = items[0]
        self.assertEqual(group["memberIds"], ["A", "B"])
        prompt = artwork.artwork_prompt(self.q, "p", group["inputId"], "新脸和剪裁", "B",
                                       costume_review=self.costume(group, "B"), preview=True)
        for text in ("校园至职场", "成长", "新脸和剪裁", "本项名称：B"):
            self.assertIn(text, prompt)
        self.assertNotIn("本项名称：A", prompt)
        combined = artwork.artwork_prompt(self.q, "p", group["inputId"], "新脸和剪裁", costume_review=self.costume(group), preview=True)
        for asset in group["memberIds"]:
            self.assertIn("本项名称：" + asset, combined)
        self.assertEqual(artwork.group_inputs(self.q, "p")["items"][0]["inputId"], group["inputId"])
        self.assertTrue(Path(artwork.group_inputs(self.q, "p")["items"][0]["acceptedImage"]).is_file())
        with self.assertRaisesRegex(ValueError, "开工"):
            artwork.deliver_groups(self.q, "p", "old")
        self.assertEqual(self.q.uploads, [])
        self.q.dispatch("BA", "C")
        pending = self.q.task_inputs("p", "r")["items"]
        self.assertEqual(pending[0]["preparedImage"], artwork.group_inputs(self.q, "p")["items"][0]["acceptedImage"])
        result = artwork.deliver_groups(self.q, "p", "r")
        self.assertEqual(result["skipped"], [])
        self.assertEqual(self.q.uploads, ["B", "C"])
        self.assertEqual(artwork.deliver_groups(self.q, "p", "r")["alreadyDone"], 2)
        self.assertEqual(self.q.uploads, ["B", "C"])

    def test_group_reapproval_uses_current_order_brief(self):
        artwork.begin_preparation(self.q, "p")
        old = self.prepare()[0]
        self.q.dispatch("BA", "C")
        self.q.task.update(sourceStorySetting="本轮背景", sourceGenres=[], targetCountry="本轮市场")
        refreshed = artwork.group_inputs(self.q, "p")["items"][0]
        self.assertNotEqual(old["inputId"], refreshed["inputId"])
        with self.assertRaisesRegex(ValueError, "创作资料变化"):
            artwork.artwork_prompt(self.q, "p", old["inputId"], "本组设计")
        prompt = artwork.artwork_prompt(self.q, "p", refreshed["inputId"], "本组设计", costume_review=self.costume(refreshed))
        self.assertIn("本轮背景", prompt)
        self.assertIn("本轮市场", prompt)
        self.assertNotIn("全剧题材：", prompt)
        self.accept(refreshed)
        self.assertTrue(artwork.deliver_groups(self.q, "p", "r")["delivered"][0]["done"])

    def test_new_source_on_nonrepresentative_holds_only_its_group_and_can_be_reapproved(self):
        items = self.approve()
        self.q.dispatch("BA", "C")
        self.q.items["A"]["sourceImage"]["variantId"] = "reshoot"
        pending = self.q.task_inputs("p", "r")["items"]
        self.assertIn("preparationIssue", pending[0])
        self.assertIn("preparedImage", pending[1])
        result = artwork.deliver_groups(self.q, "p", "r")
        self.assertEqual(self.q.uploads, ["C"])
        self.assertEqual(result["skipped"][0]["assetId"], "B")
        self.assertIn("原图版本", result["skipped"][0]["reason"])
        updated = artwork.group_inputs(self.q, "p")["items"][0]
        self.assertNotEqual(items[0]["inputId"], updated["inputId"])
        self.assertIsNone(updated["acceptedImage"])
        self.png.write_bytes(self.png.read_bytes() + b"new")
        self.accept(updated)
        self.assertEqual(artwork.deliver_groups(self.q, "p", "r")["skipped"], [])
        self.assertEqual(self.q.uploads, ["C", "B"])

    def test_split_dispatch_does_not_reuse_group_art(self):
        self.approve()
        self.q.dispatch("A", "B", "C")
        result = artwork.deliver_groups(self.q, "p", "r")
        self.assertEqual(self.q.uploads, ["C"])
        self.assertEqual([r["assetId"] for r in result["skipped"]], ["A", "B"])

    def test_pause_and_mismatched_dispatch_input_prevent_upload(self):
        group = self.approve()[0]
        self.q.dispatch("BA")
        self.q.task["items"][0]["inputUrl"] = "https://media.invalid/different"
        with patch.object(artwork, "media_digest", side_effect=lambda url, **kwargs: url):
            self.assertIn("派单原图", artwork.deliver_groups(self.q, "p", "r")["skipped"][0]["reason"])
        write_record(self.folder / "scope.json", {"hold": True, "projectId": "p"})
        with self.assertRaisesRegex(ValueError, "暂停"):
            artwork.artwork_prompt(self.q, "p", group["inputId"], "设计")
        with self.assertRaisesRegex(ValueError, "暂停"):
            artwork.deliver_groups(self.q, "p", "r")
        self.assertEqual(self.q.uploads, [])

    def test_new_unverified_plan_and_changed_file(self):
        self.approve()
        modified_plan = dict(self.plan, groups=[{"assetIds": ["A", "C"]}])
        write_record(self.folder.parent / "plan.json", modified_plan)
        with self.assertRaisesRegex(ValueError, "尚未核验"):
            artwork.group_inputs(self.q, "p")
        write_record(self.folder.parent / "plan.json", self.plan)
        group = artwork.group_inputs(self.q, "p")["items"][0]
        Path(group["acceptedImage"]).write_bytes(self.png.read_bytes() + b"tampered")
        self.q.dispatch("BA")
        self.assertIn("验收记录", artwork.deliver_groups(self.q, "p", "r")["skipped"][0]["reason"])
        self.assertEqual(self.q.uploads, [])

    def test_reapprove_after_network_error_before_first_post(self):
        self.approve()
        self.q.dispatch("BA")
        request = self.q.request

        def fail_member_read(path, *args, **kwargs):
            if path == "/projects/p/assets/A":
                raise requests.Timeout()
            return request(path, *args, **kwargs)

        with patch.object(self.q, "request", side_effect=fail_member_read), self.assertRaises(requests.Timeout):
            artwork.deliver_groups(self.q, "p", "r")
        self.assertEqual(self.q.uploads, [])
        self.q.items["A"]["sourceImage"]["variantId"] = "changed"
        group = artwork.group_inputs(self.q, "p")["items"][0]
        self.png.write_bytes(self.png.read_bytes() + b"rechecked")
        self.accept(group)
        self.assertEqual(artwork.deliver_groups(self.q, "p", "r")["skipped"], [])
        self.assertEqual(self.q.uploads, ["B"])

    def test_poll_resumes_only_requested_work_and_honors_project_pause(self):
        items = self.prepare()
        self.assertNotIn("prepareArtwork", self.q.pending())
        artwork.request_repaint(self.q, "p", self.plan)
        self.assertEqual(self.q.pending()["prepareArtwork"][0]["acceptedGroups"], 0)
        self.accept(items[0])
        self.assertEqual(self.q.pending()["prepareArtwork"][0]["acceptedGroups"], 1)
        scope = self.folder / "scope.json"
        write_record(scope, {"projectId": "p", "hold": True})
        self.assertNotIn("prepareArtwork", self.q.pending())
        write_record(scope, {"projectId": "p", "hold": False})
        self.accept(items[1])
        self.assertNotIn("prepareArtwork", self.q.pending())

    def test_changed_group_is_caught_before_prompt_and_approval(self):
        item = self.prepare()[0]
        self.q.items["A"]["linkGroupMembers"] = []
        with self.assertRaisesRegex(ValueError, "关联成员"):
            artwork.artwork_prompt(self.q, "p", item["inputId"], "新造型")
        with self.assertRaisesRegex(ValueError, "关联成员"):
            artwork.accept_artwork(self.q, "p", item["inputId"], self.png)

    def test_cli_from_preparation_through_delivery(self):
        command = self.command
        intake = json.loads(command("begin-preparation", "p"))
        self.assertEqual(intake["total"], 3)
        self.assertEqual(json.loads(command("poll"))["prepareInventory"][0]["projectId"], "p")
        path = self.folder.parent / "plan.json"
        write_record(path, self.plan)
        preparation = json.loads(command("prepare-links", "p", path, "--repaint"))
        self.assertTrue(preparation["verified"])
        self.assertEqual(preparation["dispatch"], {"runId": "r", "status": 1, "total": 2})
        groups = json.loads(command("group-inputs", "p"))["items"]
        design = self.png.parent / "design.txt"
        design.write_text("颧下渐收，肩线舒展", encoding="utf-8")
        review = self.png.parent / "costume.json"
        write_record(review, self.costume(groups[0]))
        self.assertIn("颧下渐收", command("group-prompt", "p", groups[0]["inputId"], design, "--costume-review", review))
        for group in groups:
            command("accept-group", "p", group["inputId"], self.png, "--face-review", self.face_review(group))
        self.assertEqual(self.q.run_tokens, [self.q.preview["token"]])
        self.assertEqual(json.loads(command("poll"))["pending"][0]["projectId"], "p")
        self.assertEqual(self.q.uploads, [])
        lease = self.start_command()
        self.assertTrue(lease["readbackOnly"])
        result = lease["delivery"]
        self.assertEqual([i["assetId"] for i in result["delivered"]], ["B", "C"])
        self.assertEqual(self.q.task["status"], 2)
        self.assertTrue(json.loads(command("verify-uploads", "p", "r"))["complete"])
        self.assertEqual(json.loads(command("deliver-groups", "p", "r"))["alreadyDone"], 2)
        (self.folder / "faces" / "one.png").unlink()
        self.assertNotIn("prepareArtwork", json.loads(command("poll")))
        self.assertEqual(self.q.uploads, ["B", "C"])
        self.q.task["items"].pop()
        close = json.loads(command("verify-uploads", "p", "r"))
        self.assertFalse(close["complete"])
        self.assertEqual(close["issues"][0]["assetId"], "C")

    def test_auto_dispatch_requires_exact_preview_and_repaint_authorization(self):
        self.command("begin-preparation", "p")
        plan = self.folder.parent / "plan.json"
        write_record(plan, self.plan)
        self.command("prepare-links", "p", plan)
        with self.assertRaisesRegex(ValueError, "缺少"):
            self.command("dispatch-prepared", "p")
        right = copy.deepcopy(self.q.preview)
        rows = right["items"]
        cases = [[], [rows[0]], [*rows, rows[1]],
                 [dict(rows[0], linkGroupId="other"), rows[1]],
                 [rows[0], dict(rows[1], linkGroupId="old-singleton")],
                 [dict(rows[0], memberIds=["B"]), rows[1]]]
        for items in cases:
            self.q.preview["items"] = items
            with self.subTest(items=items), self.assertRaises(ValueError):
                self.command("prepare-links", "p", plan, "--repaint")
            self.assertIsNone(self.q.task)
            self.assertEqual(self.q.run_tokens, [])
        self.assertEqual(self.q.pending()["prepareDispatch"][0]["projectId"], "p")
        self.q.preview = right
        self.assertEqual(json.loads(self.command("dispatch-prepared", "p"))["runId"], "r")

    def test_lost_dispatch_response_is_reconciled_and_withdrawal_does_not_create_another(self):
        self.command("begin-preparation", "p")
        plan = self.folder.parent / "plan.json"
        write_record(plan, self.plan)
        original = self.q.request

        def lose_reply(path, method="GET", **kwargs):
            reply = original(path, method, **kwargs)
            if path.endswith("/runs") and method == "POST":
                raise requests.Timeout()
            return reply

        with patch.object(self.q, "request", side_effect=lose_reply), self.assertRaises(requests.Timeout):
            self.command("prepare-links", "p", plan, "--repaint")
        result = json.loads(self.command("prepare-links", "p", plan, "--repaint"))
        self.assertEqual(result["dispatch"]["runId"], "r")
        self.q.task = None
        with self.assertRaisesRegex(ValueError, "撤回"):
            self.command("dispatch-prepared", "p")
        self.assertEqual(self.q.run_tokens, ["1" * 64])

    def test_dispatch_conflict_rechecks_before_using_new_token(self):
        self.command("begin-preparation", "p")
        plan = self.folder.parent / "plan.json"
        write_record(plan, self.plan)
        original = self.q.request
        calls = []

        def reject_stale(path, method="GET", **kwargs):
            calls.append((path, method))
            if path.endswith("/runs") and method == "POST" and kwargs["json"]["token"] == "1" * 64:
                self.q.preview["token"] = "2" * 64
                raise PlatformError("changed", 409)
            return original(path, method, **kwargs)

        with patch.object(self.q, "request", side_effect=reject_stale):
            self.command("prepare-links", "p", plan, "--repaint")
        attempts = [i for i, (path, method) in enumerate(calls) if path.endswith("/runs") and method == "POST"]
        self.assertEqual(len(attempts), 2)
        between = calls[attempts[0]+1:attempts[1]]
        self.assertIn(("/projects/p", "GET"), between)
        self.assertIn(("/repaint/projects/p/runs", "GET"), between)
        self.assertEqual(self.q.run_tokens, ["2" * 64])

    def test_premature_dispatch_is_blocked_at_every_worker_entry(self):
        self.assertEqual(artwork.begin_preparation(self.q, "p")["total"], 3)
        self.q.dispatch("C")
        self.q.task["status"] = 1
        listing = self.q.pending()
        self.assertEqual(listing["pending"], [])
        self.assertEqual(listing["waitingForLinks"][0]["missingMembers"], ["A", "B"])
        with patch.object(repaint_queue, "project_slot", return_value=nullcontext(True)):
            with self.q.start("p", "r") as lease:
                self.assertEqual(lease["reason"], "awaiting-verified-links")
        self.assertEqual(self.q.task["status"], 1)
        folder = self.q.workdir("p", "r")
        self.assertFalse((folder / "started").exists())
        with self.assertRaisesRegex(ValueError, "写回"):
            self.q.task_inputs("p", "r")
        write_record(folder / "task-inputs.json", {"projectId":"p","runId":"r","projectBrief":{},
                                                  "items": self.q.task["items"]})
        with self.assertRaisesRegex(ValueError, "写回"):
            self.q.group_prompt("p", "r", "C", "本地缓存")
        self.q.task["status"] = 3
        (folder / "started").touch()
        self.assertEqual(self.q.pending()["resume"], [])
        with self.assertRaisesRegex(ValueError, "写回"):
            self.q.deliver("p", "r", "C", self.png)
        with self.assertRaisesRegex(ValueError, "写回"):
            artwork.deliver_groups(self.q, "p", "r")
        self.assertEqual(self.q.uploads, [])
        self.assertFalse((folder / "pre-dispatch-links.json").exists())

    def test_active_run_acceptance_sends_only_new_group_and_recovers_unsent_approval(self):
        artwork.begin_preparation(self.q, "p")
        artwork.request_repaint(self.q, "p", self.plan)
        ab, c = self.prepare()
        self.q.dispatch("BA", "C")
        self.q.task["status"] = 1
        self.assertEqual(self.start_command()["delivery"]["delivered"], [])
        result = json.loads(self.command("accept-group", "p", ab["inputId"], self.png, "--face-review", self.face_review(ab)))
        self.assertEqual(result["delivery"]["delivered"], [{"assetId": "B", "runId": "r", "variantId": "new", "done": True}])
        self.accept(ab)
        self.assertEqual(self.q.uploads, ["B"])
        before = self.png.read_bytes()
        self.png.write_bytes(before + b"different revision")
        with self.assertRaisesRegex(ValueError, "已有回执"):
            self.accept(ab)
        approval = self.folder / "approvals" / (artwork.digest_record(ab["memberIds"]) + ".json")
        self.assertEqual(json.loads(approval.read_text())["sha256"], hashlib.sha256(before).hexdigest())
        self.png.write_bytes(before)
        # Interrupt the fresh run read after persisting approval, before any upload journal exists.
        with patch.object(self.q, "detail", side_effect=requests.Timeout):
            self.assertIn("deferred", self.accept(c)["delivery"])
        self.assertEqual(self.q.uploads, ["B"])
        resumed = json.loads(self.command("resume-uploads", "p", "r"))
        self.assertEqual([r["assetId"] for r in resumed["delivery"]["delivered"]], ["C"])
        self.assertTrue(json.loads(self.command("verify-uploads", "p", "r"))["complete"])
        self.command("resume-uploads", "p", "r")
        self.assertEqual(self.q.uploads, ["B", "C"])

    def test_foreign_run_and_links_only_authorization_do_not_auto_upload(self):
        artwork.begin_preparation(self.q, "p")
        ab, c = self.prepare()
        self.accept(ab)
        self.q.dispatch("BA", "C")
        self.assertEqual(self.start_command()["reason"], "started-elsewhere")
        self.q.task["status"] = 1
        self.assertNotIn("delivery", self.start_command())
        self.assertNotIn("delivery", self.accept(c))
        self.assertEqual(self.q.uploads, [])

    def test_person_review_must_match_current_cast_final_png_and_portrait(self):
        artwork.begin_preparation(self.q, "p")
        artwork.request_repaint(self.q, "p", self.plan)
        ab, c = self.prepare()
        review_file = self.face_review(ab)
        review = json.loads(review_file.read_text())
        for changes in ({"personId": "two"}, {"decision": "redraw"}, {"inputId": c["inputId"]},
                        {"sha256": "0" * 64}, {"portraitSha256": "1" * 64}, {"observation": ""}):
            with self.subTest(changes=changes):
                write_record(review_file, dict(review, **changes))
                with self.assertRaises(ValueError):
                    artwork.accept_artwork(self.q, "p", ab["inputId"], self.png, review_file)
        with self.assertRaisesRegex(ValueError, "正脸"):
            artwork.accept_artwork(self.q, "p", ab["inputId"], self.png)
        self.accept(ab)
        self.accept(c)
        # A legacy approval with no visual review must be rechecked before posting.
        record = self.folder / "approvals" / (artwork.digest_record(c["memberIds"]) + ".json")
        legacy = json.loads(record.read_text())
        del legacy["faceReview"]
        write_record(record, legacy)
        self.assertIsNone(artwork.group_inputs(self.q, "p")["items"][1]["acceptedImage"])
        (self.folder / "faces" / "one.png").write_bytes(b"portrait replaced")
        self.assertEqual(self.q.pending()["prepareArtwork"][0]["acceptedGroups"], 0)
        self.q.dispatch("BA", "C")
        self.q.task["status"] = 1
        self.assertEqual(len(self.start_command()["delivery"]["skipped"]), 2)
        self.assertEqual(self.q.uploads, [])
        Image.new("RGB", (32, 24), "green").save(self.png)
        self.assertTrue(self.accept(c)["delivery"]["delivered"][0]["done"])
        self.assertEqual(self.q.uploads, ["C"])

    def test_nonhuman_assets_need_no_face_review(self):
        for asset in "AB":
            self.q.items[asset].update(type="scene", scene={})
        self.q.items["C"]["character"]["form"] = "非人形态"
        Image.new("RGB", (16, 9)).save(self.png)
        for group in self.prepare():
            approval = artwork.accept_artwork(self.q, "p", group["inputId"], self.png)
            self.assertNotIn("faceReview", approval)

    def test_costume_review_binds_group_and_reference_on_both_prompt_paths(self):
        artwork.begin_preparation(self.q, "p")
        self.prepare()
        self.q.dispatch("BA", "C")
        self.q.task["status"] = 1
        group = artwork.group_inputs(self.q, "p")["items"][0]
        key = group["inputId"]
        for review in (None, self.costume(group, "C"), self.costume(group, "A"), dict(self.costume(group, "B"), after="单层")):
            with self.subTest(review=review), self.assertRaises(ValueError):
                artwork.artwork_prompt(self.q, "p", key, "新造型", "B", costume_review=review)
        with self.assertRaisesRegex(ValueError, "服饰"):
            self.q.group_prompt("p", "r", "B", "重绘")
        self.assertFalse((self.folder / "prompts").exists())
        review = self.costume(group, "B")
        self.assertIn(review["visibleDifference"], self.q.group_prompt("p", "r", "B", "重绘", costume_review=review))
        saved, = (self.folder / "prompts" / key).glob("?" * 64 + ".json")
        frame = self.q.workdir("p").parent / review["frameFile"]
        self.assertEqual(json.loads(saved.read_text())["costumeReview"], dict(review, frameSha256=hashlib.sha256(frame.read_bytes()).hexdigest()))

    def test_existing_test_preparation_keeps_old_acceptance_contract(self):
        self.prepare()
        latest = self.folder.parent / "latest.json"
        receipt = json.loads(latest.read_text())
        receipt.pop("artworkVersion")
        write_record(latest, receipt)
        legacy = self.prepare()[0]
        self.assertNotIn("artworkVersion", legacy)
        accepted = self.accept(legacy)
        self.assertNotIn("generationId", accepted["faceReview"])

    def test_props_are_grouped_prompted_accepted_and_delivered_without_costume_review(self):
        for item in self.q.items.values():
            item.update(type="prop")
        groups = self.prepare()
        self.assertEqual([g["memberIds"] for g in groups], [["A", "B"], ["C"]])
        for group in groups:
            prompt = artwork.artwork_prompt(self.q, "p", group["inputId"], "完整呈现关键部件")
            self.assertIn("单件道具完整入画", prompt)
            artwork.accept_artwork(self.q, "p", group["inputId"], self.png)
        self.q.dispatch("BA", "C")
        self.assertEqual(len(artwork.deliver_groups(self.q, "p", "r")["delivered"]), 2)
        self.assertEqual(self.q.uploads, ["B", "C"])

    def test_reject_scene_ratio_before_archiving_approval(self):
        for asset in "AB":
            self.q.items[asset].update(type="scene", scene={})
        group = self.prepare()[0]
        Image.new("RGB", (1672, 941)).save(self.png)
        with self.assertRaisesRegex(ValueError, "16:9"):
            artwork.accept_artwork(self.q, "p", group["inputId"], self.png)
        self.assertFalse((self.folder / "accepted" / group["inputId"]).exists())
        Image.new("RGB", (1664, 936)).save(self.png)
        approved = artwork.accept_artwork(self.q, "p", group["inputId"], self.png)
        self.assertEqual(approved["sha256"], hashlib.sha256(self.png.read_bytes()).hexdigest())

    def test_active_run_final_accept_auto_closes_without_flush_command(self):
        artwork.begin_preparation(self.q, "p")
        artwork.request_repaint(self.q, "p", self.plan)
        groups = self.prepare()
        self.q.dispatch("BA", "C")
        self.q.task["status"] = 1
        self.start_command()
        for group in groups:
            accepted = json.loads(self.command("accept-group", "p", group["inputId"], self.png,
                                               "--face-review", self.face_review(group)))
            self.assertTrue(accepted["delivery"]["delivered"][0]["done"])
        self.assertEqual(self.q.uploads, ["B", "C"])
        self.assertEqual(self.q.task["status"], 2)
        self.assertTrue(json.loads(self.command("verify-uploads", "p", "r"))["complete"])

    def test_start_and_resume_honor_pause_and_frozen_representative(self):
        artwork.begin_preparation(self.q, "p")
        artwork.request_repaint(self.q, "p", self.plan)
        ab, c = self.prepare()
        self.accept(ab)
        self.q.dispatch("BA", "C")
        self.q.task["status"] = 1
        scope = self.q.workdir("p", "r") / "scope.json"
        write_record(scope, {"hold": True})
        self.assertFalse(self.start_command()["working"])
        self.assertEqual(self.q.task["status"], 1)
        write_record(scope, {"excludedAssetIds": ["A"]})
        self.assertEqual(len(self.start_command()["delivery"]["skipped"]), 1)
        self.assertEqual(self.q.uploads, [])
        write_record(scope, {})
        self.q.task["items"][0].update(assetId="A", inputUrl=self.q.items["A"]["sourceImage"]["url"])
        result = json.loads(self.command("resume-uploads", "p", "r"))
        self.assertIn("首次绑定", result["delivery"]["skipped"][0]["reason"])
        self.assertEqual(self.q.uploads, [])
        self.assertTrue(self.accept(c)["delivery"]["delivered"][0]["done"])

    def test_partial_plan_and_split_or_missing_dispatch_then_correct_redispatch(self):
        artwork.begin_preparation(self.q, "p")
        with self.assertRaisesRegex(ValueError, "覆盖"):
            prepare_links(self.q, "p", dict(self.plan, groups=[{"assetIds": ["C"]}]))
        receipt = prepare_links(self.q, "p", self.plan)
        self.assertTrue(receipt["readyForDispatch"])
        for groups in (("A", "B", "C"), ("C",), ("BA", "C", "X")):
            self.q.dispatch(*groups)
            self.q.task["status"] = 1
            with self.subTest(groups=groups):
                self.assertEqual(self.q.pending()["waitingForLinks"][0]["reason"], "dispatch-groups-mismatch")
                self.assertNotIn("boundRunId", json.loads((self.folder.parent / "latest.json").read_text()))
        self.q.dispatch("BA", "C")
        self.q.task.update(status=1, runId="corrected")
        self.assertEqual(len(self.q.pending()["pending"]), 1)
        with patch.object(repaint_queue, "project_slot", return_value=nullcontext(True)):
            with self.q.start("p", "corrected") as lease:
                self.assertTrue(lease["working"])
        self.assertEqual(self.q.task["status"], 3)

    def test_dispatch_during_final_readback_cannot_issue_readiness(self):
        artwork.begin_preparation(self.q, "p")
        request = self.q.request
        def race(path, method="GET", **kwargs):
            result = request(path, method, **kwargs)
            if path == "/projects/p/assets/C" and self.q.items["A"]["linkGroupId"]:
                self.q.dispatch("A", "B", "C")
            return result
        with patch.object(self.q, "request", side_effect=race), self.assertRaisesRegex(ValueError, "已派单"):
            prepare_links(self.q, "p", self.plan)
        self.assertFalse(json.loads((self.folder.parent/"latest.json").read_text())["verified"])
        self.assertEqual(self.q.pending()["waitingForLinks"][0]["reason"], "awaiting-verified-links")

    def test_existing_dedicated_project_waits_even_before_first_inventory(self):
        write_record(self.q.workdir("p","pre-dispatch") / "dispatch.json",
                     {"projectId": "p", "runId":"pre-dispatch", "threadId": "owner"})
        self.q.dispatch("A", "B", "C")
        self.q.task["status"] = 1
        self.assertEqual(self.q.pending()["pending"], [])
        self.assertEqual(self.q.pending()["waitingForLinks"][0]["reason"], "awaiting-verified-links")

    def test_changed_intake_invalidates_receipt_and_cached_group_input(self):
        artwork.begin_preparation(self.q, "p")
        self.prepare()
        item = artwork.group_inputs(self.q, "p")["items"][0]
        scope = self.folder.parent / "intake-scope.json"
        token = json.loads(scope.read_text())["preparationId"]
        artwork.begin_preparation(self.q, "p")
        self.assertEqual(json.loads(scope.read_text())["preparationId"], token)
        self.q.items["D"] = dict(self.q.items["C"], assetId="D")
        artwork.begin_preparation(self.q, "p")
        self.assertNotEqual(json.loads(scope.read_text())["preparationId"], token)
        with self.assertRaisesRegex(ValueError, "关联回执"):
            artwork.artwork_prompt(self.q, "p", item["inputId"], "设计")
        with self.assertRaisesRegex(ValueError, "关联回执"):
            artwork.accept_artwork(self.q, "p", item["inputId"], self.png)

    def test_direct_upload_in_managed_run_requires_approved_group_content(self):
        artwork.begin_preparation(self.q, "p")
        item = self.prepare()[0]
        self.q.dispatch("BA", "C")
        with self.assertRaisesRegex(ValueError, "尚无验收图"):
            self.q.deliver("p", "r", "B", self.png)
        self.accept(item)
        different = self.png.with_name("different.png")
        different.write_bytes(self.png.read_bytes() + b"unreviewed")
        with self.assertRaisesRegex(ValueError, "验收记录"):
            self.q.deliver("p", "r", "B", different)
        self.assertEqual(self.q.uploads, [])
        self.assertTrue(self.q.deliver("p", "r", "B", self.png)["done"])
        self.assertEqual(self.q.uploads, ["B"])

    def test_intake_original_or_eligibility_drift_stops_before_link_writes(self):
        artwork.begin_preparation(self.q, "p")
        self.q.items["A"]["sourceImage"]["variantId"] = "changed"
        with self.assertRaisesRegex(ValueError, "原图已变"):
            prepare_links(self.q, "p", self.plan)
        self.assertIsNone(self.q.items["B"]["linkGroupId"])
        artwork.begin_preparation(self.q, "p")
        self.q.items["C"]["primaryImage"] = None
        with self.assertRaisesRegex(ValueError, "可转绘资产"):
            prepare_links(self.q, "p", self.plan)
        self.assertIsNone(self.q.items["B"]["linkGroupId"])

    def test_only_required_groups_are_drawn_and_skipped_work_stays_visible(self):
        self.q.items["C"]["primaryImage"] = None
        artwork.begin_preparation(self.q, "p")
        artwork.request_repaint(self.q, "p", self.plan)
        with self.assertRaisesRegex(ValueError, "范围外"):
            prepare_links(self.q, "p", dict(self.plan, groups=[{"assetIds": list("ABC")}]))
        items = self.prepare()
        self.assertEqual([i["memberIds"] for i in items], [["A", "B"]])
        self.q.items["A"]["sourceImage"] = None
        self.assertEqual(len(artwork.group_inputs(self.q, "p")["skipped"]), 1)
        progress = self.q.pending()["prepareArtwork"][0]
        self.assertEqual((progress["totalGroups"], progress["acceptedGroups"], progress["skippedGroups"]), (1, 0, 1))

    def test_source_changed_during_writeback_cannot_authorize_artwork(self):
        artwork.begin_preparation(self.q, "p")
        request = self.q.request
        def change_source(path, method="GET", **kwargs):
            result = request(path, method, **kwargs)
            if method == "POST" and kwargs["json"].get("dryRun") is False:
                self.q.items["B"]["sourceImage"]["variantId"] = "new-frame"
            return result
        with patch.object(self.q, "request", side_effect=change_source), self.assertRaisesRegex(ValueError, "原图已变"):
            prepare_links(self.q, "p", self.plan)
        with self.assertRaisesRegex(ValueError, "尚未核验"):
            artwork.group_inputs(self.q, "p")

    def test_different_scene_times_need_reviewed_lighting_before_write(self):
        self.q.items["A"].update(type="scene", scene={"timeOfDay": "黄昏"})
        self.q.items["B"].update(type="scene", scene={"timeOfDay": "拂晓"})
        artwork.begin_preparation(self.q, "p")
        with self.assertRaisesRegex(ValueError, "时段不同"):
            prepare_links(self.q, "p", self.plan)
        self.assertIsNone(self.q.items["A"]["linkGroupId"])
        evidence = "两项原帧都是无窗档案室，同一排顶灯开着，地面阴影方向一致"
        self.plan["groups"][0]["sharedLightingEvidence"] = evidence
        self.assertTrue(prepare_links(self.q, "p", self.plan)["readyForDispatch"])
        saved = json.loads((self.folder.parent / "latest.json").read_text())
        self.assertEqual(saved["groups"][0]["sharedLightingEvidence"], evidence)
