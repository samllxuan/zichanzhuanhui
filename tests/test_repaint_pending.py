import copy
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from scripts import repaint_artwork, repaint_pending
from scripts.repaint_cleanup import read_record
from scripts.repaint_delivery import write_record
from test_repaint_artwork import Studio


class PendingStudio(Studio):
    def __init__(self, directory, size):
        super().__init__(directory)
        template = self.items["A"]
        self.items = {}
        for index in range(size):
            key = f"a{index:03}"
            self.items[key] = {**copy.deepcopy(template), "assetId": key}
        self.generation = 0
        self.history = {}
        self.lose_reply = False
        self.dispatch(*([key] for key in self.items))
        self.task.update(status=1, done=0, total=size)

    def request(self, path, method="GET", **options):
        if not path.endswith("/asset-links") or method != "POST":
            return super().request(path, method, **options)
        body = options["json"]
        groups = [row["assetIds"] for row in body["groups"]]
        key = (body["runId"], tuple(map(tuple, groups)))
        if not body["dryRun"] and key in self.history:
            return self.history[key]
        assert self.task["runId"] == body["runId"] and self.task["status"] == 1
        assert 0 < len(groups) <= 50
        touched = {a for group in groups for a in group}
        items = [row for row in self.task["items"] if row["assetId"] not in touched]
        linked = []
        for ids in groups:
            rep = ids[-1]
            group_id = "group-" + rep
            items.append({"assetId": rep, "memberIds": ids, "done": False})
            linked.append({"assetId": rep, "assetIds": ids, "linkGroupId": group_id, "propagatedAssetIds": []})
            if not body["dryRun"]:
                for a in ids:
                    self.items[a].update(linkGroupId=group_id, linkGroupMembers=ids)
        reply = dict(dryRun=body["dryRun"], runId=body["runId"], previousRunId=body["runId"],
                     status=1, total=len(items), done=0, linked=linked, skipped=[])
        if not body["dryRun"]:
            self.generation += 1
            reply["runId"] = str(self.generation)
            self.task.update(runId=reply["runId"], total=len(items), items=items)
            self.history[key] = reply
            if self.lose_reply:
                self.lose_reply = False
                raise TimeoutError("lost response")
        return reply


class PendingRunTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.q = PendingStudio(Path(tmp.name), 103)
        ids = list(self.q.items)
        self.plan = {"projectId": "p", "environment": "test", "runId": "r",
                     "groups": [{"assetIds": ids[i:i + 2]} for i in range(0, len(ids), 2)]}

    def submit(self):
        return repaint_pending.regroup(self.q, "p", self.plan, True)

    def test_first_prod_start_requires_current_groups_before_changing_status(self):
        self.q.environment = self.plan["environment"] = "prod"
        with patch("scripts.repaint_queue.project_slot", return_value=nullcontext(True)):
            with self.q.start("p", "r") as lease:
                self.assertFalse(lease["working"])
                self.assertEqual(lease["reason"], "awaiting-verified-links")
            self.assertEqual(self.q.task["status"], 1)
            self.assertFalse((self.q.workdir("p", "r") / "started").exists())
            self.assertEqual(len(self.q.task_inputs("p", "r")["items"]), 103)
            new_run = repaint_pending.regroup(self.q, "p", self.plan, False)["dispatch"]["runId"]
            with self.q.start("p", new_run) as lease:
                self.assertTrue(lease["working"])
                self.assertEqual(lease["runId"], new_run)

    def test_all_reviewed_singletons_can_start_without_link_writes(self):
        self.q.environment = self.plan["environment"] = "prod"
        self.plan["groups"] = [{"assetIds": [a]} for a in self.q.items]
        repaint_pending.regroup(self.q, "p", self.plan, False)
        self.assertFalse(self.q.history)
        with patch("scripts.repaint_queue.project_slot", return_value=nullcontext(True)):
            with self.q.start("p", "r") as lease:
                self.assertTrue(lease["working"])

    def test_recover_two_batches_and_bind_final_run(self):
        write_record(self.q.workdir("p", "r") / "scope.json", {"runId": "r", "allowedTypes": ["character"]})
        self.q.lose_reply = True
        with self.assertRaises(TimeoutError):
            self.submit()
        listing = self.q.pending()
        self.assertEqual(listing["prepareLinks"][0]["runId"], "r")
        self.assertFalse(listing["pending"])
        result = self.submit()
        self.assertEqual(result["dispatch"], {"runId": "2", "status": 1, "done": 0, "total": 52})
        self.assertEqual(self.submit(), result)
        self.assertEqual(len(self.q.history), 2)
        self.assertTrue((self.q.workdir("p", "2") / "scope.json").exists())
        self.assertIsNone(repaint_artwork.dispatch_problem(self.q, "p", self.q.task))
        self.assertEqual(len(self.q.dispatch_link_check("p", self.q.task)["matched"]), 52)

    def test_wrong_thread_and_partial_coverage_leave_dispatch_alone(self):
        with patch.object(self.q, "assignment_problem", return_value={"reason": "wrong-thread"}):
            with self.assertRaisesRegex(ValueError, "wrong-thread"):
                self.submit()
        self.plan["groups"].pop()
        with self.assertRaisesRegex(ValueError, "成员"):
            self.submit()
        self.assertFalse(self.q.history)

    def test_foreign_run_with_identical_groups_is_not_bound_after_disconnect(self):
        self.q.lose_reply = True
        with self.assertRaises(TimeoutError):
            self.submit()
        self.q.task["runId"] = "foreign"
        with self.assertRaisesRegex(ValueError, "提交回执不一致"):
            self.submit()
        journal = read_record(repaint_artwork.artwork_folder(self.q, "p").parent / "pending-links.json")
        self.assertIn("batch", journal)
        self.assertEqual(journal["runId"], "r")
        self.assertEqual(self.q.generation, 1)

    def test_source_drift_after_disconnect_stops_before_replaying_batch(self):
        self.q.lose_reply = True
        with self.assertRaises(TimeoutError):
            self.submit()
        for source in ({"variantId": "changed", "url": "https://media.invalid/frame"}, {}):
            self.q.items["a000"]["sourceImage"] = source
            with self.subTest(source=source), patch.object(self.q, "request", wraps=self.q.request) as request:
                with self.assertRaisesRegex(ValueError, "原图或主图已变化"):
                    self.submit()
                self.assertFalse(any(c.args[1:2] == ("POST",) for c in request.call_args_list))

    def test_reported_skip_stops_before_submission(self):
        original = self.q.request

        def skipping(path, method="GET", **options):
            response = original(path, method, **options)
            if path.endswith("/asset-links"):
                response["skipped"] = [{"reason": "changed"}]
            return response
        with patch.object(self.q, "request", side_effect=skipping):
            with self.assertRaisesRegex(ValueError, "回执"):
                self.submit()
        self.assertFalse(self.q.history)
