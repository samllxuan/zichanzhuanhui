import hashlib
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from threading import Barrier, Lock
from unittest.mock import patch

from PIL import Image
import requests

import test_repaint_artwork as studio
import test_repaint_casting as library
from scripts import repaint_artwork as art
from scripts import repaint_queue, repaint_video
from scripts.repaint_delivery import PlatformError, content_type


class HandoffTests(unittest.TestCase):
    def fixture(self, kind=studio.ArtworkTests):
        case = kind()
        case.setUp()
        self.addCleanup(case.doCleanups)
        return case

    def test_environment_rejects_the_other_deployment(self):
        settings = repaint_queue.settings
        for env, other in (("test", "prod"), ("prod", "test")):
            config = {"REPAINT_API_BASE_URL": settings[env]["assigned_api_base"],
                      "REPAINT_ENVIRONMENT": env, "REPAINT_API_KEY": "unused"}
            self.assertEqual(repaint_queue.Queue(config).environment, env)
            config["REPAINT_API_BASE_URL"] = settings[other]["assigned_api_base"]
            with self.assertRaisesRegex(ValueError, "环境"):
                repaint_queue.Queue(config)

    def test_changing_from_original_to_library_requires_fresh_generation(self):
        c = self.fixture(library.CastingTests)
        s, group = c.studio, c.first
        s.cast["portraits"].pop("one")
        c.save_cast()
        page = c.browse(group)
        c.choose(group, page, "--no-match", "--category", "local")
        g = art.artwork_prompt(c.q, "p", group["inputId"], "原创", costume_review=s.costume(group), structured=True)
        output = art.record_generation(c.q, "p", group["inputId"], g["generationId"], s.png)
        choice = c.choose(group, page, "--key", c.key)
        s.cast["portraits"]["one"] = "one.png"
        c.save_cast()
        path = c.q.runs_dir / "face-review.json"
        art.write_record(path, {**output, "costumeVisual": s.jacket_visual(), "costumeObservation": "夹克及腰", "personId": "one", "decision": "approved",
                                "observation": "核对首脸", "sourceSha256": choice["sourceSha256"],
                                "portraitSha256": hashlib.sha256((c.faces / "one.png").read_bytes()).hexdigest()})
        with self.assertRaisesRegex(ValueError, "选角决定"):
            art.accept_artwork(c.q, "p", group["inputId"], s.png, path)
        self.assertNotIn("portraitSha256", art.casting.decisions(c.faces)["one"])
        self.assertIsNone(art.approved_image(s.folder, group["memberIds"], group["inputId"]))

    def test_redraw_blocks_old_image_on_start_and_allows_new_image(self):
        s = self.fixture()
        ab, c = s.approve()
        art.request_repaint(s.q, "p", s.plan)
        key = ab["inputId"]
        result = json.loads(s.command("redraw-group", "p", key, "--reason", "服装需调整"))
        self.assertTrue(result["pending"])
        self.assertIsNone(art.approved_image(s.folder, ab["memberIds"], key))
        self.assertTrue(art.approved_image(s.folder, c["memberIds"], c["inputId"]))
        s.q.dispatch("BA", "C")
        s.q.task["status"] = 1
        s.start_command()
        self.assertEqual(s.q.uploads, ["C"])
        self.assertFalse(art.deliver_groups(s.q, "p", "r", images={"B": result["sha256"]})["delivered"])
        Image.new("RGB", (64, 32), "green").save(s.png)
        self.assertTrue(s.accept(ab)["delivery"]["delivered"])
        self.assertEqual(s.q.uploads, ["C", "B"])

    def test_missing_primary_even_for_singleton(self):
        s = self.fixture()
        s.approve()
        art.request_repaint(s.q, "p", s.plan)
        s.q.dispatch("BA", "C")
        s.q.task["status"] = 1
        s.start_command()
        s.q.items["C"]["primaryImage"]["url"] = "   "
        report = json.loads(s.command("verify-uploads", "p", "r"))
        self.assertFalse(report["complete"])
        self.assertEqual(report["issues"][0]["assetId"], "C")

    def test_video_uses_requested_members_episode_and_time(self):
        s = self.fixture()
        s.q.dispatch("BA", "C")
        s.q.task["items"][0].update(episodeId="ep1", refTime=5, sourceVideoUrl="https://media.invalid/1")
        s.q.items["A"].update(episodeId="ep7", refTime=0, sourceVideoUrl="https://media.invalid/7")
        self.assertEqual(repaint_video.resolve(s.q, "p", "r", "A"), ("https://media.invalid/7", "ep7", 0))
        with self.assertRaisesRegex(ValueError, "本轮"):
            repaint_video.resolve(s.q, "p", "r", "absent")

    def test_png_must_decode_and_have_a_complete_end_chunk(self):
        s = self.fixture()
        s.q.items["C"]["type"] = "scene"
        _, scene = s.prepare()
        Image.new("RGB", (160, 90)).save(s.png)
        original = s.png.read_bytes()
        self.assertEqual(content_type(original), "image/png")
        for partial in (original[:24], original[:-1], original[:len(original)//2]):
            s.png.write_bytes(partial)
            with self.assertRaisesRegex(ValueError, "PNG"):
                art.accept_artwork(s.q, "p", scene["inputId"], s.png)
        self.assertFalse((s.folder / "accepted").exists())

    def test_competing_machines_only_acknowledged_winner_starts(self):
        platform = self.fixture().q
        platform.dispatch("A")
        platform.task["status"] = 1
        barrier, gate = Barrier(2), Lock()
        original = platform.request

        def request(path, method="GET", **kwargs):
            if method == "PATCH":
                barrier.wait(timeout=5)
                with gate:
                    if platform.task["status"] != 1:
                        raise PlatformError("occupied", 409)
                    return original(path, method, **kwargs)
            return original(path, method, **kwargs)

        def claim(q):
            with q.start("p", "r", deliver_ready=False) as result:
                return result

        with tempfile.TemporaryDirectory() as directory, patch.object(repaint_queue, "project_slot", return_value=nullcontext(True)):
            clients = [studio.Studio(Path(directory) / name) for name in ("one", "two")]
            for client in clients:
                client.request = request
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(claim, clients))
            self.assertEqual(sum(r["working"] for r in results), 1)
            self.assertEqual(platform.task["status"], 3)
            for q, result in zip(clients, results):
                self.assertEqual(q.confirmed_start("p", "r"), result["working"])
                if not result["working"]:
                    self.assertFalse(claim(q)["working"])
                    with self.assertRaisesRegex(ValueError, "领取归属"):
                        q.check_write_hold("p", "r")

    def test_lost_start_response_records_readback_without_claiming_ownership(self):
        s = self.fixture()
        s.q.dispatch("A")
        s.q.task["status"] = 1
        request = s.q.request

        def disconnect(path, method="GET", **kwargs):
            response = request(path, method, **kwargs)
            if method == "PATCH":
                raise requests.Timeout()
            return response

        with patch.object(s.q, "request", side_effect=disconnect), self.assertRaises(requests.Timeout):
            s.start_command()
        self.assertTrue(s.q.pending()["resume"][0]["startReadbackOnly"])
        self.assertEqual(s.start_command()["reason"], "start-owner-unconfirmed")
        folder = s.q.workdir("p", "r")
        receipt = art.read_record(folder / "start-receipt.json")
        self.assertEqual((receipt["source"], receipt["status"], receipt["ownershipConfirmed"]),
                         ("platform-readback", 3, False))
        self.assertFalse((folder / "started").exists())
        self.assertEqual(s.q.pending()["waitingForStartOwner"][0]["runId"], "r")
