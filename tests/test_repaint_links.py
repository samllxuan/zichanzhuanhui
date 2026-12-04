import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.repaint_delivery import PlatformError, write_record
from scripts.repaint_links import prepare_links
from scripts.repaint_queue import Queue


class LinkPlatform(Queue):
    """Exercise queue entry points with mutable membership and a frozen dispatch."""

    def __init__(self, root):
        self.runs_dir = root
        self.environment = "test"
        self.groups = {key: None for key in "ABCDE"}
        self.types = dict.fromkeys(self.groups, "character")
        self.task = None
        self.writes = []
        self.conflict = self.skip = self.lost_response = False

    def request(self, path, method="GET", **kwargs):
        status = self.task["status"] if self.task else 0
        if path == "/projects":
            return {"items": [{"projectId": "p", "repaintStatus": status}]}
        if path == "/projects/p":
            return {"projectId": "p", "repaintStatus": status, "repaintTask": copy.deepcopy(self.task)}
        asset = path.split("/")[-1]
        if path.startswith("/projects/p/assets/") and method == "GET":
            group = self.groups[asset]
            others = [key for key, val in self.groups.items() if group and val == group and key != asset]
            return {"assetId": asset, "type": self.types[asset], "linkGroupId": group if others else None,
                    "linkGroupMembers": [{"assetId": key} for key in others], "primaryImage": {"variantId": asset}}
        if method == "DELETE":
            self.writes.append(("delete", asset))
            self.groups[asset] = None
            return {"assetId": asset, "linkGroupId": None}
        if path == "/projects/p/asset-links" and method == "POST":
            data = kwargs["json"]
            linked = []
            if self.skip:
                return {"linked": [], "skipped": [{"reason": "NOT_FOUND"}]}
            for row in data["groups"]:
                ids = row["assetIds"]
                if not data["dryRun"]:
                    if self.conflict:
                        raise PlatformError("409 REPAINT_LINK_CONFLICT", 409)
                    self.writes.append(("link", ids))
                    self.groups.update(dict.fromkeys(ids, "-".join(ids)))
                    if self.lost_response:
                        self.lost_response = False
                        raise TimeoutError("response lost after commit")
                linked.append({"assetIds": ids, "propagatedAssetIds": []})
            return {"linked": linked, "skipped": []}
        raise AssertionError((method, path))

    def dispatch(self, *groups):
        self.task = {"runId": "r", "status": 1, "items": [
            {"assetId": ids[0], "memberIds": list(ids), "done": False, "inputUrl": "https://media.invalid/image"}
            for ids in groups]}


class LinkTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.q = LinkPlatform(Path(tmp.name))
        self.plan = {"projectId": "p", "environment": "test", "groups": [{"assetIds": ["A", "B"]}]}

    def prepare(self):
        return prepare_links(self.q, "p", self.plan)

    def test_prepare_then_dispatch_one_representative(self):
        write_record(self.q.workdir("p").parent / "pre-dispatch/plan.json", self.plan)
        self.assertEqual(self.q.pending()["prepareLinks"][0]["projectId"], "p")
        self.assertTrue(self.prepare()["verified"])
        self.assertNotIn("prepareLinks", self.q.pending())
        self.assertTrue(self.prepare()["verified"])
        self.assertEqual(self.q.writes, [("link", ["A", "B"])])
        self.q.dispatch("BA")
        result = self.q.task_inputs("p", "r")
        self.assertEqual([i["assetId"] for i in result["items"]], ["B"])
        self.assertEqual(result["linkCheck"]["matched"], ["B"])
        self.q.task["runId"] = "later"
        self.assertNotIn("linkCheck", self.q.task_inputs("p", "later"))

    def test_active_run_rejected_before_any_write(self):
        self.q.dispatch("A", "B")
        for status in (1, 3):
            self.q.task["status"] = status
            with self.assertRaisesRegex(ValueError, "已派单"):
                self.prepare()
        self.assertEqual(self.q.writes, [])

    def test_only_named_completed_round_can_be_used_for_late_links(self):
        self.q.dispatch("A", "B")
        self.q.task["status"] = 2
        with self.assertRaises(ValueError):
            self.prepare()
        self.plan["afterRunId"] = "r"
        self.assertTrue(self.prepare()["verified"])
        self.assertNotIn("linkCheck", self.q.task_inputs("p", "r"))
        self.assertEqual(len(self.q.task["items"]), 2)

    def test_split_all_members_even_when_next_dispatch_is_partial(self):
        self.q.groups.update(dict.fromkeys("ABCD", "old"))
        with self.assertRaisesRegex(ValueError, "旧组|原组"):
            self.prepare()
        self.plan["groups"] += [{"assetIds": ["C"]}, {"assetIds": ["D"]}]
        self.prepare()
        self.assertEqual(self.q.writes, [("delete", "C"), ("delete", "D")])
        self.q.dispatch("AB")
        self.assertEqual(self.q.task_inputs("p", "r")["linkCheck"]["outsideDispatch"], ["C", "D"])

    def test_split_one_existing_group_into_two_multi_member_groups(self):
        self.q.groups.update(dict.fromkeys("ABCD", "old"))
        self.plan["groups"].append({"assetIds": ["C", "D"]})
        request = self.q.request

        def platform_adds_to_existing_group(path, method="GET", **kwargs):
            if path.endswith("/asset-links") and method == "POST" and not kwargs["json"]["dryRun"]:
                for group in kwargs["json"]["groups"]:
                    ids = group["assetIds"]
                    old = next((self.q.groups[a] for a in ids if self.q.groups[a]), None)
                    if old:
                        self.q.groups.update(dict.fromkeys(ids, old))
                        return {"linked": [{"assetIds": ids, "propagatedAssetIds": []}], "skipped": []}
            return request(path, method, **kwargs)

        with patch.object(self.q, "request", side_effect=platform_adds_to_existing_group):
            self.assertTrue(self.prepare()["verified"])
            self.assertTrue(self.prepare()["verified"])
        self.assertEqual(self.q.groups["A"], self.q.groups["B"])
        self.assertEqual(self.q.groups["C"], self.q.groups["D"])
        self.assertNotEqual(self.q.groups["A"], self.q.groups["C"])
        self.assertEqual(self.q.writes, [("delete", "C"), ("delete", "D"), ("link", ["C", "D"])])

    def test_dispatch_conflict_and_independent_fallback(self):
        self.q.conflict = True
        with self.assertRaises(PlatformError):
            self.prepare()
        self.q.dispatch("A", "B", "E")
        result = self.q.task_inputs("p", "r")
        self.assertEqual(result["linkCheck"]["separatelyDispatched"], ["A", "B"])
        self.assertEqual(result["total"], 3)
        self.q.dispatch("AC", "B", "E")
        result = self.q.task_inputs("p", "r")
        self.assertEqual(result["linkCheck"]["conflicting"], ["A"])
        self.assertEqual([i["assetId"] for i in result["items"]], ["B", "E"])

    def test_response_lost_after_commit_is_reconciled(self):
        self.q.lost_response = True
        with self.assertRaises(TimeoutError):
            self.prepare()
        self.assertTrue(self.prepare()["verified"])
        self.assertEqual(len(self.q.writes), 1)

    def test_skip_type_mismatch_and_wrong_environment_do_not_write(self):
        self.q.skip = True
        with self.assertRaisesRegex(ValueError, "NOT_FOUND"):
            self.prepare()
        self.q.types["B"] = "scene"
        with self.assertRaisesRegex(ValueError, "不同类型"):
            self.prepare()
        self.plan["environment"] = "prod"
        with self.assertRaisesRegex(ValueError, "环境"):
            self.prepare()
        self.assertEqual(self.q.writes, [])

    @patch("scripts.repaint_queue.requests.request")
    def test_delete_carries_operator(self, request):
        from scripts.repaint_settings import settings
        self.enterContext(patch.dict(settings["prod"], assigned_api_base="https://invalid.example"))
        request.return_value.status_code = 200
        q = Queue({"REPAINT_API_BASE_URL": "https://invalid.example", "REPAINT_API_KEY": "test"})
        q.request("/projects/p/asset-links/A", "DELETE")
        self.assertEqual(request.call_args.kwargs["headers"]["X-Operator"], "partner-studio")
