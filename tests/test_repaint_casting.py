import hashlib
import io
import json
import shutil
from pathlib import Path
from uuid import uuid4
import unittest
from unittest.mock import patch

from PIL import Image
import requests

import test_repaint_artwork as fixture
from scripts import repaint_artwork as art
from scripts import repaint_cleanup, repaint_delivery
from scripts.repaint_face_library import FaceLibrary, qiniu_etag


class CastingTests(unittest.TestCase):
    def setUp(self):
        self.studio = fixture.ArtworkTests()
        self.studio.setUp()
        self.addCleanup(self.studio.doCleanups)
        self.studio.cast["castingRoles"] = {"one": "lead", "two": "recurring"}
        self.faces = self.studio.folder / "faces"
        self.save_cast()
        self.q = self.studio.q
        self.path = self.q.runs_dir / "七牛素材库配置.env"
        self.path.write_text("QINIU_ACCESS_KEY=ak\nQINIU_SECRET_KEY=sk\nQINIU_BUCKET=fixture\n"
                             "QINIU_PREFIX=people/\nQINIU_DOWNLOAD_DOMAIN=https://media.invalid\n", encoding="utf-8")
        stream = io.BytesIO()
        Image.new("RGB", (32, 24), "orange").save(stream, "JPEG")
        self.original = stream.getvalue()
        self.key = "people/local/脸.jpg"
        self.rows = [{"key": self.key, "hash": qiniu_etag(self.original), "mimeType": "image/jpeg",
                      "fsize": len(self.original)}]
        self.status = 200
        self.net = self.enterContext(patch("scripts.repaint_face_library.requests.get", side_effect=self.get))
        self.first, self.second = self.studio.prepare()

    def save_cast(self):
        art.write_record(self.faces / "cast.json", self.studio.cast)

    def get(self, url, **kwargs):
        response = requests.Response()
        response.status_code = self.status
        if url.startswith("https://rsf.qiniuapi.com/"):
            self.assertIn("Authorization", kwargs["headers"])
            response._content = json.dumps({"items": self.rows}).encode()
        else:
            self.assertTrue(url.startswith("https://media.invalid/people/"))
            self.assertNotIn("headers", kwargs)
            response._content = self.original
        response._content_consumed = True
        return response

    def browse(self, group):
        return json.loads(self.studio.command("face-options", "p", group["inputId"], "--category", "local"))

    def choose(self, group, page, *selection):
        return json.loads(self.studio.command("face-choice", "p", group["inputId"], "--catalog-id",
                                             page["catalogId"], "--reason", "已打开候选，对照本项目角色设定", *selection))

    def prompt(self, group, design):
        return art.artwork_prompt(self.q, "p", group["inputId"], design, costume_review=self.studio.costume(group))

    def test_library_aliases_costumes_and_receipts(self):
        self.studio.cast["assetPersonIds"]["C"] = "one"
        self.save_cast()
        with self.assertRaisesRegex(ValueError, "先运行"):
            self.prompt(self.first, "首套")
        page = self.browse(self.first)
        self.assertTrue(Path(page["sheet"]).is_file())
        chosen = self.choose(self.first, page, "--key", self.key)
        self.assertEqual(chosen["sourceSha256"], hashlib.sha256(self.original).hexdigest())
        ref = art.casting.reference(self.faces, chosen)
        self.assertIn(str(ref), self.prompt(self.first, "首套"))
        with self.assertRaisesRegex(ValueError, "首套"):
            self.prompt(self.second, "换装")
        with self.assertRaisesRegex(ValueError, "sourceSha256"):
            self.studio.accept(self.first)
        for item in (self.first, self.second):
            review_path = self.studio.face_review(item)
            art.write_record(review_path, {**art.read_record(review_path), "sourceSha256": chosen["sourceSha256"]})
            art.accept_artwork(self.q, "p", item["inputId"], self.studio.png, review_path)
            preview = art.artwork_prompt(self.q, "p", self.second["inputId"], "换装",
                                         costume_review=self.studio.costume(self.second), preview=True)
            self.assertIn(str((self.faces / "one.png").resolve()), preview)
        art.request_repaint(self.q, "p", self.studio.plan)
        self.q.dispatch("BA", "C")
        self.q.task["status"] = 1
        self.assertTrue(self.studio.start_command()["readbackOnly"])
        self.assertTrue(json.loads(self.studio.command("verify-uploads", "p", "r"))["complete"])
        self.assertEqual(self.q.uploads, ["B", "C"])
        (self.faces / "one.png").write_bytes(b"wrong portrait")
        self.assertIsNone(art.approved_image(self.studio.folder, self.first["memberIds"], self.first["inputId"]))

    def test_resume_existing_windows_candidate_page_in_default_temp(self):
        project, run = str(uuid4()), str(uuid4())
        # Use the old cache layout, as it existed on disk before the shorter paths.
        faces = self.q.runs_dir / "runs-test" / project / "pre-dispatch" / "artwork" / "faces"
        faces.mkdir(parents=True)
        scope = repaint_cleanup.legacy_casting_cache_root(faces, run)
        person = "lead"
        old = scope / "searches" / art.digest_record(person)
        catalog = {"bucket": "fixture", "prefix": "people/", "objects": {
            self.key: {"etag": self.rows[0]["hash"], "bytes": len(self.original), "category": "local"}}}
        version = art.digest_record(catalog)
        page = old / version / art.digest_record("local") / "1.json"
        self.assertGreaterEqual(len(str(page.resolve()).encode("utf-16-le")) // 2, 400)
        art.write_record(old / "index.json", catalog)
        art.write_record(page, {"keys": [self.key]})
        # rmtree on Windows must also be able to traverse this deliberately old tree.
        self.addCleanup(shutil.rmtree, repaint_cleanup.io_path(page).parents[5])
        snapshot = {"artworkScope": run, "members": [{"assetId": "A"}]}
        with patch.object(art.casting, "context", return_value=(faces, snapshot, person)):
            self.assertEqual(art.casting.options(self.q, project, "input")["catalogId"], version)
            self.net.assert_not_called()
            art.write_record(page, {"keys": []})
            with self.assertRaisesRegex(ValueError, "候选页"):
                art.casting.choose(self.q, project, "input", key=self.key, categories=[], reason="核对旧页", catalog_id=version)
            art.write_record(page, {"keys": [self.key]})
            choice = art.casting.choose(self.q, project, "input", key=self.key, categories=[],
                                        reason="按已看过的旧页续选", catalog_id=version)
            self.assertEqual(choice["sourceSha256"], hashlib.sha256(self.original).hexdigest())
            self.assertEqual(art.casting.reference(faces, choice).read_bytes(), self.original)
            reopened = art.casting.options(self.q, project, "input")
            self.assertEqual(reopened["choice"]["key"], self.key)
            # Existing page and catalog suffice. Only downloading the selected original is expected.
            self.assertEqual(self.net.call_count, 1)

    def test_collision_and_no_match_after_review(self):
        self.choose(self.first, self.browse(self.first), "--key", self.key)
        self.studio.cast["portraits"].pop("two")
        self.save_cast()
        page = self.browse(self.second)
        with self.assertRaisesRegex(ValueError, "其他人物"):
            self.choose(self.second, page, "--key", self.key)
        fallback = self.choose(self.second, page, "--no-match", "--category", "local")
        self.assertEqual(fallback["source"], "generated")
        self.assertIsNone(art.casting.prompt_reference(self.faces, self.second))
        self.studio.cast["portraits"]["two"] = "two.png"
        self.save_cast()
        self.studio.accept(self.second)
        with self.assertRaisesRegex(ValueError, "已验收"):
            self.choose(self.second, page, "--key", self.key)

    def test_failed_listing_or_failed_page_is_not_no_match(self):
        self.status = 503
        args = self.q, "p", self.first["inputId"]
        with patch("scripts.repaint_face_library.time.sleep") as wait, self.assertRaisesRegex(ValueError, "503"):
            art.casting.options(*args)
        self.assertEqual(wait.call_count, 2)
        self.status = 200
        index = art.casting.options(*args)
        self.status = 404
        with self.assertRaisesRegex(ValueError, "404"):
            self.browse(self.first)
        with self.assertRaisesRegex(ValueError, "完整查看"):
            self.choose(self.first, index, "--no-match", "--category", "local")
        self.assertFalse((self.faces / "casting.json").exists())

    def test_429_retry_after_and_verified_round_cache_cleanup(self):
        throttled = requests.Response()
        throttled.status_code = 429
        throttled.headers["Retry-After"] = "6"
        def get(url, **kw):
            if self.net.call_count == 1:
                return throttled
            return self.get(url, **kw)
        throttled._content_consumed = True
        self.net.side_effect = get
        with patch("scripts.repaint_face_library.time.sleep") as wait:
            page = self.browse(self.first)
        wait.assert_called_once_with(6)
        choice = self.choose(self.first, page, "--key", self.key)
        saved = art.casting.reference(self.faces, choice)
        cached = Path(page["candidates"][0]["file"])
        self.q.dispatch("BA", "C")
        work = self.q.workdir("p", "r").resolve()
        self.q.dispatch_link_check("p", self.q.task)
        # The readback and every representative's receipt must agree before cleaning this round.
        self.assertTrue(repaint_cleanup.clean_run(self.q, work, True).get("skipped"))
        self.assertTrue(cached.is_file())
        self.q.task.update(status=2, done=2, total=2)
        for row in self.q.task["items"]:
            a = row["assetId"]
            row.update(done=True, variantId="v1", currentVariantId="v1")
            digest = hashlib.sha256(self.original).hexdigest()
            for asset in row["memberIds"]:
                self.q.items[asset]["primaryImage"] = {"variantId": "v1", "url": "https://media.invalid/final"}
            art.write_record(work / "upload-acks" / art.record_name(a),
                             {"assetId": a, "sha256": digest, "receipt": {"assetId": a, "runId": "r", "done": True, "variantId": "v1"}})
            art.write_record(work / "upload-verified" / art.record_name(a),
                             {"baseline": {"linkGroupId": self.q.items[a]["linkGroupId"], "memberIds": sorted(row["memberIds"])},
                              "sha256": digest, "verifiedVariantId": "v1", "capturedBeforeUpload": True})
        other = repaint_cleanup.casting_cache_root(self.faces, "next") / "library-cache" / cached.name
        other.parent.mkdir(parents=True)
        other.write_bytes(self.original)
        self.assertTrue(repaint_delivery.verify_uploads(self.q, "p", "r", cleanup=False)["complete"])
        self.assertEqual(repaint_cleanup.clean_run(self.q, work, False)["files"], 2)
        self.assertEqual(repaint_cleanup.clean_run(self.q, work, True)["files"], 2)
        self.assertFalse(cached.exists())
        self.assertFalse(Path(page["sheet"]).exists())
        self.assertTrue(saved.is_file() and other.is_file())
        self.assertIsNone(repaint_cleanup.clean_run(self.q, work, True))

    def test_verified_group_and_test_environment_required(self):
        (self.studio.folder.parent / "latest.json").unlink()
        with self.assertRaisesRegex(ValueError, "写回平台"):
            self.browse(self.first)
        self.q.environment = "prod"
        with self.assertRaisesRegex(ValueError, "测试环境"):
            art.casting.options(self.q, "p", self.first["inputId"])
        self.net.assert_not_called()

    def test_inventory_counts_aliases_and_discovers_lead_outside_current_group(self):
        self.studio.cast["castingRoles"]["one"] = "minor"
        self.save_cast()
        self.q.items["A"].update(name="主角别名", episodeNumber=1)
        self.q.items["B"].update(episodeNumber=7, character={"leadRole": "lead"})
        self.q.items["C"].update(episodeNumber=1)
        inventory = json.loads(self.studio.command("cast-inventory", "p"))
        self.assertEqual(inventory["people"]["one"]["episodeCount"], 2)
        self.assertTrue(inventory["people"]["one"]["platformLead"])
        self.assertEqual(inventory["unmapped"], [])
        with self.assertRaisesRegex(ValueError, "face-options"):
            art.casting.casting_state(self.faces, self.first)

    def test_catalog_retries_transient_read_without_committing_an_empty_search(self):
        timeout_then_ok = [requests.Timeout(), self.get("https://rsf.qiniuapi.com/list",
                                                        headers={"Authorization": "fake"})]
        self.net.side_effect = timeout_then_ok
        with patch("scripts.repaint_face_library.time.sleep"):
            result = art.casting.options(self.q, "p", self.first["inputId"])
        self.assertEqual(result["categories"], {"local": 1})
        self.assertEqual(self.net.call_count, 2)

    def test_confirmed_external_alias_is_the_face_from_prompt_through_upload(self):
        c, q = self.studio, self.q
        q.dispatch("BA", "C")
        q.dispatch_link_check("p", q.task)
        q.items["historical"] = dict(q.items["C"], name="第一集人物别名", assetId="historical", episodeNumber=1,
                                     repaintState="confirmed", primaryImage={"variantId": "face-v1", "url": "https://media.invalid/confirmed"})
        with self.assertRaisesRegex(ValueError, "补齐"):
            self.prompt(self.first, "第二集造型")
        c.cast["assetPersonIds"]["historical"] = "one"
        self.save_cast()
        group = art.group_inputs(q, "p")["items"][0]
        self.assertEqual(group["casting"]["confirmedFaceSources"][0]["assetId"], "historical")
        with self.assertRaisesRegex(ValueError, "已有确认主图"):
            self.browse(group)
        def download(url, *, output):
            self.assertEqual(url, "https://media.invalid/confirmed")
            output.write(self.original)
            return hashlib.sha256(self.original).hexdigest()
        with patch.object(art, "media_digest", side_effect=download):
            result = art.artwork_prompt(q, "p", group["inputId"], "第二集换装", costume_review=c.costume(group), structured=True)
        q.items["later"] = dict(q.items["historical"], assetId="later", episodeNumber=3,
                                primaryImage={"variantId":"other", "url":"https://media.invalid/other"})
        c.cast["assetPersonIds"]["later"] = "one"
        self.save_cast()
        change = {**c.costume(group), "confirmedFaceAssetId": "later"}
        with self.assertRaisesRegex(ValueError, "必须沿用"):
            art.artwork_prompt(q, "p", group["inputId"], "第三套新服装", costume_review=change, preview=True)
        with patch.object(art, "media_digest", side_effect=AssertionError("应复用原图")):
            retry = art.artwork_prompt(q, "p", group["inputId"], "重绘衣袖", costume_review=c.costume(group), preview=True)
        self.assertIn("人物面部参考图", retry)
        key = group["inputId"]
        trace = art.record_generation(q, "p", key, result["generationId"], c.png)
        _, generated = art.generation_record(c.folder, key, result["generationId"], current=True)
        self.assertEqual(Path(generated["faceReference"]).read_bytes(), self.original)
        self.assertEqual(generated["castingSelection"]["variantId"], "face-v1")
        proof = dict(trace, decision="approved", personId="one", observation="与第一集已确认主图的脸形一致",
                     costumeObservation="敞开夹克露出衬衣", costumeVisual=c.jacket_visual(), sourceSha256="wrong")
        proof_path = c.png.with_suffix(".json")
        art.write_record(proof_path, proof)
        with self.assertRaises(ValueError):
            art.accept_artwork(q, "p", key, c.png, proof_path, deliver_ready=False)
        proof["sourceSha256"] = generated["faceReferenceSha256"]
        art.write_record(proof_path, proof)
        accepted = art.accept_artwork(q, "p", key, c.png, proof_path, deliver_ready=False)
        q.items["historical"]["primaryImage"]["variantId"] = "face-v2"
        item = q.task["items"][0]
        with self.assertRaisesRegex(ValueError, "主图|参考脸"):
            art.check_artwork_upload(q, "p", q.task, item, c.png, accepted["sha256"])
        q.items["historical"]["primaryImage"]["variantId"] = "face-v1"
        self.assertTrue(art.deliver_groups(q, "p", "r", images={"B": accepted["sha256"]})["delivered"])
        self.assertEqual(q.uploads, ["B"])

    def test_catalog_uses_configured_qiniu_region(self):
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write("QINIU_REGION=as0\n")
        response = self.get("https://rsf.qiniuapi.com/list", headers={"Authorization": "fake"})
        self.net.side_effect = [response]
        self.assertIn(self.key, FaceLibrary(self.path).catalog()["objects"])
        url, = self.net.call_args.args
        self.assertTrue(url.startswith("https://rsf-as0.qiniuapi.com/list?"))
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write("QINIU_REGION=https://example.invalid/\n")
        with self.assertRaisesRegex(ValueError, "QINIU_REGION"):
            FaceLibrary(self.path)

    def test_confirmed_face_crop_pins_both_image_hashes_and_version(self):
        refs = [dict(assetId="ep1", personId="one", variantId="v1", url="https://media.invalid/face")]
        def download(url, *, output):
            output.write(self.original)
            return hashlib.sha256(self.original).hexdigest()
        with patch.object(art, "media_digest", side_effect=download):
            with self.assertRaisesRegex(ValueError, "版本"):
                art.casting.confirmed_reference(self.faces, refs, "ep1", variant="old", crop=[0, 0, 4, 4])
            with self.assertRaisesRegex(ValueError, "裁区"):
                art.casting.confirmed_reference(self.faces, refs, "ep1", variant="v1", crop=[0, 0, 99, 4])
            binding, file = art.casting.confirmed_reference(self.faces, refs, "ep1", variant="v1", crop=[3, 2, 15, 10])
        self.assertEqual(binding["sourceSha256"], hashlib.sha256(self.original).hexdigest())
        self.assertEqual(binding["portraitSha256"], hashlib.sha256(file.read_bytes()).hexdigest())
        with Image.open(file) as face:
            self.assertEqual(face.size, (12, 8))

    def test_minor_does_not_open_library(self):
        self.studio.cast["castingRoles"]["two"] = "minor"
        self.studio.cast["portraits"].pop("two")
        self.save_cast()
        self.assertIn("新配角", self.prompt(self.second, "新配角"))
        self.net.assert_not_called()

    def test_new_round_prefers_historical_approved_portrait(self):
        cast = self.studio.cast
        portrait = self.faces / "one.png"
        digest = hashlib.sha256(portrait.read_bytes()).hexdigest()
        art.write_record(self.faces.parent / "approvals" / "historical.json", {
            "faceReview": {"personId": "one", "portraitSha256": digest, "decision": "approved"}})
        self.assertEqual(art.casting.prompt_reference(self.faces, self.first), portrait.resolve())
        with self.assertRaisesRegex(ValueError, "已定正脸"):
            self.browse(self.first)
        cast["portraits"].pop("one")
        self.save_cast()
        with self.assertRaisesRegex(ValueError, "恢复"):
            self.browse(self.first)
        self.net.assert_not_called()
