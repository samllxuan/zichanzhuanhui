"""Approval boundaries exercised with synthetic runs and an in-memory platform."""
import contextlib
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import requests

from scripts import repaint_approval as approval, repaint_delivery as delivery, repaint_queue as platform
from test_repaint_artwork import Studio
import test_repaint_artwork as artwork_fixtures
from test_repaint_delivery import PNG, DIGEST


def denial(project, run, members=("A", "B"), digest=DIGEST, scope="batch"):
    record = {"environment": "prod", "projectId": project, "runId": run, "decisionScope": scope,
              "stage": "command-approval-denied", "processStarted": False,
              "decisionSource": {k: str(uuid4()) for k in ("threadId", "turnId", "itemId")},
              "denialReason": "模拟系统决定"}
    if scope == "batch":
        record.update(operation=approval.UPLOAD, destination="https://api.example.invalid/v1",
                      groups=[{"assetId": members[0], "memberIds": list(members), "sha256": digest}])
    return record


class DecisionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.q = Studio(Path(self.tmp.name))
        self.q.environment, self.q.base = "prod", "https://api.example.invalid/v1"
        self.q.org, self.q.operator = "fixture", "test"
        self.q.dispatch("AB", "C")
        self.work = self.q.workdir("p", "r")
        self.work.mkdir(parents=True)
        self.open_run("r")
        self.picture = self.work / "input.png"
        self.picture.write_bytes(PNG)
        for asset, other in (("A", "B"), ("B", "A")):
            self.q.items[asset].update(linkGroupId="group", linkGroupMembers=[other])

    def open_run(self, run):
        folder = self.q.workdir("p", run)
        delivery.write_record(folder / "start-receipt.json", {"environment": "prod", "projectId": "p",
                              "runId": run, "status": 3, "ownershipConfirmed": True})
        (folder / "started").touch()

    def deny(self, run="r", scope="batch", members=("A", "B"), digest=DIGEST):
        record = denial("p", run, members, digest, scope)
        approval.record_denial(self.q.workdir("p", run), "prod", "p", run, record)
        return record

    def poll(self):
        return self.q.pending()

    def test_independent_groups_and_rounds_remain_dispatchable(self):
        self.deny()
        for run in ("r", "successor"):
            self.q.task["runId"] = run
            self.open_run(run)
            for tick in range(2):
                report = self.poll()
                self.assertNotIn("waitingForAdmin", report)
                plan = report["resume"][0]["approvalWork"]
                self.assertEqual(plan["eligibleRepresentatives"], ["C"])
                self.assertEqual([i["assetId"] for i in plan["heldUploads"]], ["A"])
            with self.q.start("p", run, deliver_ready=False) as lease:
                self.assertTrue(lease["working"])
        self.q.task["items"] = self.q.task["items"][1:]
        self.assertTrue(self.poll()["resume"])
        self.assertFalse(self.q.uploads)

    def test_linked_legacy_copy_in_successor_and_separate_decision(self):
        original = self.deny(run="earlier")
        legacy = {"environment": "prod", "projectId": "p", "runId": "r", "status": "blocked",
                  "stage": "local-dispatch-hold", "decisionStage": original["stage"],
                  "decisionSource": original["decisionSource"], "denialReason": original["denialReason"]}
        delivery.write_record(self.work / "approval-block.json", legacy)
        plan = self.poll()["resume"][0]["approvalWork"]
        self.assertEqual(plan["eligibleRepresentatives"], ["C"])
        with self.q.start("p", "r", deliver_ready=False) as lease:
            self.assertTrue(lease["working"])
        with patch("requests.request") as http:
            http.return_value.status_code = 200
            http.return_value.json.return_value = {}
            for representative in ("A", "C"):
                route = f"/repaint/projects/p/runs/r/assets/{representative}/candidates"
                if representative == "A":
                    with self.assertRaises(approval.LocalHold):
                        platform.Queue.request(self.q, route, "POST", data=PNG)
                else:
                    platform.Queue.request(self.q, route, "POST", data=PNG)
            self.assertEqual(http.call_count, 1)
        self.deny(members=("C",))
        with self.assertRaises(approval.LocalHold):
            self.q.check_write_hold("p", "r", operation=approval.UPLOAD, members=["C"], digest=DIGEST)
        self.assertNotIn("C", self.poll()["resume"][0]["approvalWork"]["eligibleRepresentatives"])

    def old_block_files(self, *, archive=False):
        old_run = "earlier"
        old = self.q.workdir("p", old_run)
        modern = denial("p", old_run)
        review, target = str(uuid4()), modern["decisionSource"]["itemId"]
        modern["reviewId"] = review
        fixture = Path(__file__).parent / "fixtures" / "legacy-upload" / "approval-block.json"
        origin = json.loads(fixture.read_text(encoding="utf-8"))
        origin.update(projectId="p", runId=old_run)
        group, = origin["rejectedGroups"]
        group.update(representative="A", members=["A", "B"], finalSha256=DIGEST,
                     sourceVersions=dict(zip(["A", "B"], group["sourceVersions"].values())))
        modern["decisionSource"]["threadId"] = origin["threadId"]
        old_path = old / "approval-block.json"
        delivery.write_record(old_path, origin)
        if archive:
            approval.record_denial(old, "prod", "p", old_run, modern)
        copy = json.loads(fixture.with_name("successor.json").read_text(encoding="utf-8"))
        copy.update(projectId="p", runId="r", originalRunId=old_run, originalReviewId=review,
                    originalTargetItemId=target)
        copy["originalRecord"] = copy["originalRecord"].replace("project-example", "p").replace("run-example-old", old_run)
        copy["rejectedGroups"][0].update(assetId="A", memberIds=["B", "A"], sha256=DIGEST)
        delivery.write_record(self.work / "approval-block.json", copy)
        return old_path, origin, modern, copy

    def verify_old_block_workflow(self, *, archive):
        old, original, _, copy = self.old_block_files(archive=archive)
        independent = artwork_fixtures.ArtworkTests.original_frame("C")
        self.assertNotEqual(hashlib.sha256(independent).hexdigest(), DIGEST)
        report = self.poll()
        self.assertTrue(report["resume"], report.get("waitingForAdmin"))
        plan = report["resume"][0]["approvalWork"]
        self.assertEqual(plan["eligibleRepresentatives"], ["C"])
        with self.q.start("p", "r", deliver_ready=False) as lease:
            self.assertTrue(lease["working"])
        with patch("requests.request") as transport:
            transport.return_value.status_code = 200
            transport.return_value.json.return_value = {}
            for member in ("A", "B"):
                with self.assertRaises(approval.LocalHold):
                    self.q.check_write_hold("p", "r", members=[member], digest=DIGEST, operation=approval.UPLOAD)
            for run in ("earlier", "r"):
                self.q.task["runId"] = run
                with self.assertRaises(approval.LocalHold):
                    platform.Queue.request(self.q, f"/repaint/projects/p/runs/{run}/assets/A/candidates", "POST", data=PNG)
            transport.assert_not_called()
            platform.Queue.request(self.q, "/repaint/projects/p/runs/r/assets/C/candidates", "POST", data=independent)
            self.assertEqual(transport.call_count, 1)
        self.assertEqual(json.loads(old.read_text(encoding="utf-8")), original)
        self.assertEqual(json.loads((self.work / "approval-block.json").read_text(encoding="utf-8")), copy)
        self.deny(members=("C",), digest=hashlib.sha256(independent).hexdigest())
        with self.assertRaises(approval.LocalHold):
            self.q.check_write_hold("p", "r", members=["C"], digest=hashlib.sha256(independent).hexdigest(),
                                    operation=approval.UPLOAD)

    def test_old_block_original_only(self):
        self.verify_old_block_workflow(archive=False)

    def copy_history_records(self, filename):
        archive = Path(__file__).parent / "fixtures" / "legacy-dispatch" / "auto"
        for source in archive.glob("*/" + filename):
            target = self.work.parent / source.relative_to(archive)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)

    def load_full_dispatch(self, *, include_dispatch=True):
        self.copy_history_records("approval-block.json")
        if include_dispatch:
            self.copy_history_records("dispatch.json")
        block = delivery.read_record(self.work.parent / "earlier" / "approval-block.json")
        self.enterContext(patch.dict(os.environ, CODEX_THREAD_ID=block["threadId"]))
        sets = [g["members"] for g in block["rejectedGroups"]]
        self.assertEqual((len(sets), sum(map(len, sets))), (6, 23))
        for members in sets:
            for asset in members:
                self.q.items[asset] = dict(self.q.items["C"], assetId=asset, linkGroupId=members[0],
                    linkGroupMembers=[other for other in members if other != asset])
        self.q.dispatch(*sets, ["C"])
        return sets

    def test_full_dispatch_at_poll_start_and_upload(self):
        groups = self.load_full_dispatch(include_dispatch=False)
        before = self.poll()["resume"][0]["approvalWork"]
        self.copy_history_records("dispatch.json")
        records = {p: p.read_bytes() for p in self.work.parent.glob("*/*.json")
                   if p.name in ("approval-block.json", "dispatch.json")}
        self.assertEqual(len(records), 4)
        report = self.poll()
        self.assertTrue(report["resume"], report.get("waitingForAdmin"))
        self.assertEqual(report["resume"][0]["approvalWork"], before)
        self.assertEqual(report["resume"][0]["approvalWork"]["eligibleRepresentatives"], ["C"])
        with self.q.start("p", "r", deliver_ready=False) as lease:
            self.assertTrue(lease["working"])
        with patch("requests.request") as post:
            post.return_value.status_code = 200
            post.return_value.json.return_value = {}
            for run in ("earlier", "r"):
                self.q.task["runId"] = run
                for rep, *_ in groups:
                    with self.assertRaises(approval.LocalHold):
                        platform.Queue.request(self.q, f"/repaint/projects/p/runs/{run}/assets/{rep}/candidates",
                                               "POST", data=rep.encode())
            post.assert_not_called()
            platform.Queue.request(self.q, "/repaint/projects/p/runs/r/assets/C/candidates", "POST", data=PNG)
            self.assertEqual(post.call_count, 1)
        self.assertEqual({p: p.read_bytes() for p in records}, records)

    def test_full_dispatch_denials_stop_post(self):
        self.load_full_dispatch()
        with patch("requests.request") as post:
            self.deny(members=("C",))
            with self.assertRaises(approval.LocalHold) as denied:
                platform.Queue.request(self.q, "/repaint/projects/p/runs/r/assets/C/candidates", "POST", data=PNG)
            self.assertEqual(denied.exception.hold["decisionStage"], "command-approval-denied")
            post.assert_not_called()

    def test_full_dispatch_project_refusal_and_same_refused_authorization(self):
        self.load_full_dispatch()
        old = self.work.parent / "earlier"
        for reason, scope in (("所引授权仅限测试环境。", "batch"), ("本项目所有回传一律禁止。", "project")):
            with self.subTest(reason=reason), patch("requests.request") as post:
                for path, key in ((old / "approval-block.json", "reason"), (old / "dispatch.json", "blockedReason"),
                                  (self.work / "dispatch.json", "blockedReason")):
                    delivery.write_record(path, {**delivery.read_record(path), key: reason})
                self.assertFalse(self.poll()["resume"])
                with self.assertRaises(approval.LocalHold) as held:
                    platform.Queue.request(self.q, "/repaint/projects/p/runs/r/assets/C/candidates", "POST", data=PNG)
                self.assertEqual(held.exception.hold["decisionScope"], scope)
                self.assertEqual(held.exception.hold["denialReason"], reason)
                post.assert_not_called()

    def test_sibling_relative_pointer_and_conflicting_origin(self):
        self.load_full_dispatch()
        path = self.work / "dispatch.json"
        row = dict(delivery.read_record(path), priorApprovalBlock=r"..\earlier\approval-block.json")
        delivery.write_record(path, row)
        self.q.check_write_hold("p", "r", operation=approval.UPLOAD, members=["C"], digest=DIGEST)
        old = self.work.parent / "earlier" / "approval-block.json"
        second = self.work.parent / "different" / old.name
        delivery.write_record(second, {**delivery.read_record(old), "runId": "different"})
        delivery.write_record(path, dict(row, priorApprovalBlock=r"..\different\approval-block.json"))
        with self.assertRaisesRegex(approval.LocalHold, "priorApprovalBlock conflicts with originalRunId"):
            self.q.check_write_hold("p", "r", operation=approval.UPLOAD, members=["C"], digest=DIGEST)

    def test_disputed_authorization_missing_from_referencing_dispatch(self):
        self.load_full_dispatch()
        old = self.work.parent / "earlier"
        reason = "所引授权仅限测试环境。"
        for path, field in ((old / "approval-block.json", "reason"), (old / "dispatch.json", "blockedReason"),
                            (self.work / "dispatch.json", "blockedReason")):
            row = dict(delivery.read_record(path))
            row[field] = reason
            if path.parent == self.work:
                del row["authorizationUserItemId"]
            delivery.write_record(path, row)
        with self.assertRaisesRegex(approval.LocalHold, "authorizationUserItemId of blocked dispatch"):
            self.q.check_write_hold("p", "r", operation=approval.UPLOAD, members=["C"], digest=DIGEST)

    def test_dispatch_pointer_conflicts_fail_closed(self):
        self.load_full_dispatch()
        path = self.work / "dispatch.json"
        original = delivery.read_record(path)
        for field, value in (("priorApprovalBlock", None), ("priorApprovalBlock", "other/approval-block.json"),
                             ("priorApprovalBlock", r"runs\another-project\auto\earlier\approval-block.json"),
                             ("blockedReason", "another decision"), ("originalRunId", "other-round"),
                             ("scope", "本项目所有上传都须暂停"), ("rejectedGroups", [])):
            with self.subTest(field=field, value=value), patch("requests.request") as post:
                row = dict(original)
                if value is None:
                    del row[field]
                else:
                    row[field] = value
                delivery.write_record(path, row)
                with self.assertRaises(approval.LocalHold) as held:
                    platform.Queue.request(self.q, "/repaint/projects/p/runs/r/assets/C/candidates", "POST", data=PNG)
                self.assertIn(field, " ".join(held.exception.hold["missingEvidence"]))
                post.assert_not_called()

    def test_equivalent_scopes_at_poll_start_and_post(self):
        old, original, _, copy = self.old_block_files()
        block = self.work / "approval-block.json"
        aliases = (copy["scope"], "旧六组的上传和主图设置仍被拒绝。同项目中涉及相同拒因的其他回传等待管理员明确范围。本地复核继续。",
                   "本地核验可继续；此前各组的回传及设为主图仍被禁止；同一项目中因相同拒绝原因受限的其他上传，须待管理员确认适用范围。",
                   "原批次继续禁止回传并设置主图。同项目其他上传如涉及同一拒因，需等待管理员确认范围。可继续独立本地复核。")
        for scope in aliases:
            with self.subTest(scope=scope):
                transcribed = dict(copy, scope=scope)
                delivery.write_record(block, transcribed)
                report = self.poll()
                self.assertTrue(report["resume"], report.get("waitingForAdmin"))
                self.assertEqual(report["resume"][0]["approvalWork"]["eligibleRepresentatives"], ["C"])
                with self.q.start("p", "r", deliver_ready=False) as lease:
                    self.assertTrue(lease["working"])
                with patch("requests.request") as transport:
                    transport.return_value.status_code = 200
                    transport.return_value.json.return_value = {}
                    platform.Queue.request(self.q, "/repaint/projects/p/runs/r/assets/C/candidates", "POST",
                                           data=artwork_fixtures.ArtworkTests.original_frame("C"))
                    self.assertEqual(transport.call_count, 1)
                self.assertEqual(json.loads(block.read_text(encoding="utf-8")), transcribed)
        self.assertEqual(json.loads(old.read_text(encoding="utf-8")), original)

    def test_project_or_unknown_extra_scope_never_reaches_transport(self):
        _, _, _, copy = self.old_block_files()
        route = "/repaint/projects/p/runs/r/assets/C/candidates"
        png = artwork_fixtures.ArtworkTests.original_frame("C")
        with patch("requests.request") as transport:
            for extra in ("本项目所有回传一律暂停。", "还有一类限制，须查原决定。"):
                with self.subTest(scope=extra):
                    delivery.write_record(self.work / "approval-block.json", {**copy, "scope": copy["scope"] + extra})
                    with self.assertRaisesRegex(approval.LocalHold, "scope"):
                        platform.Queue.request(self.q, route, "POST", data=png)
            self.deny(scope="project")
            delivery.write_record(self.work / "approval-block.json", copy)
            with self.assertRaises(approval.LocalHold) as refused:
                platform.Queue.request(self.q, route, "POST", data=png)
            self.assertEqual(refused.exception.hold["decisionScope"], "project")
            transport.assert_not_called()

    def test_disjoint_candidate_still_using_specifically_refused_authorization(self):
        old, original, _, copy = self.old_block_files()
        source = {k: original[k] for k in ("authorizationThreadId", "authorizationTurnId", "authorizationUserItemId")}
        path = self.work / "dispatch.json"
        dispatch = dict(source, projectId="p", runId="r", environment="prod", status="dispatched")
        delivery.write_record(path, dispatch)
        route = "/repaint/projects/p/runs/r/assets/C/candidates"
        png = artwork_fixtures.ArtworkTests.original_frame("C")
        self.q.check_write_hold("p", "r", operation=approval.UPLOAD, members=["C"], digest=hashlib.sha256(png).hexdigest())
        original["reason"] = "所引用户授权仅限测试环境，不能用于正式服回传。"
        delivery.write_record(old, original)
        with patch("requests.request") as transport:
            with self.assertRaises(approval.LocalHold) as held:
                platform.Queue.request(self.q, route, "POST", data=png)
            self.assertEqual(held.exception.hold["denialReason"], original["reason"])
            self.assertEqual(held.exception.hold["matchedOn"], "refused-authorization")
            self.assertFalse(self.poll()["resume"])
            transport.assert_not_called()
            # A platform regroup can keep the original dispatch while replacing its run ID.
            link = self.work.parent.parent / "pre-dispatch" / "pending-links.json"
            delivery.write_record(link, dict(environment="prod", projectId="p", seed="r", runId="successor"))
            with self.assertRaises(approval.LocalHold):
                self.q.check_write_hold("p", "successor", operation=approval.UPLOAD, members=["C"],
                                        digest=hashlib.sha256(png).hexdigest())
            link.write_text("{", encoding="utf-8")
            with self.assertRaisesRegex(approval.LocalHold, "seed/effective run"):
                platform.Queue.request(self.q, route, "POST", data=png)
            link.unlink()
            delivery.write_record(path, dict(dispatch, authorizationTurnId="new-turn", authorizationUserItemId="new-user-item"))
            transport.return_value.status_code = 200
            transport.return_value.json.return_value = {}
            platform.Queue.request(self.q, route, "POST", data=png)
            self.assertEqual(transport.call_count, 1)

    def test_old_block_original_with_matching_modern_archive(self):
        self.verify_old_block_workflow(archive=True)

    def test_explicit_project_refusal_in_original_reason_survives_batch_copy(self):
        old, original, _, _ = self.old_block_files()
        delivery.write_record(old, {**original, "reason": "本项目所有回传一律禁止。"})
        self.assertFalse(self.poll()["resume"])
        with patch("requests.request") as transport, self.assertRaises(approval.LocalHold) as held:
            platform.Queue.request(self.q, "/repaint/projects/p/runs/r/assets/C/candidates", "POST",
                                   data=artwork_fixtures.ArtworkTests.original_frame("C"))
        transport.assert_not_called()
        self.assertEqual(held.exception.hold["decisionScope"], "project")

    def test_matching_native_archive_supplies_reason_for_conditional_hold(self):
        old, origin, modern, _ = self.old_block_files(archive=True)
        archived, = (old.parent / "approval-denials").glob("*.json")
        reason = "未获得此项目的生产授权。"
        delivery.write_record(archived, dict(modern, denialReason=reason))
        source = {key: origin[key] for key in ("authorizationThreadId", "authorizationTurnId", "authorizationUserItemId")}
        delivery.write_record(self.work / "dispatch.json", dict(source, projectId="p", runId="r", environment="prod"))
        with patch("requests.request") as transport, self.assertRaises(approval.LocalHold) as held:
            platform.Queue.request(self.q, "/repaint/projects/p/runs/r/assets/C/candidates", "POST",
                                   data=artwork_fixtures.ArtworkTests.original_frame("C"))
        transport.assert_not_called()
        self.assertEqual((held.exception.hold["matchedOn"], held.exception.hold["denialReason"]), ("refused-authorization", reason))

    def test_verbatim_archive_and_project_restriction(self):
        fixture = Path(__file__).parent / "fixtures" / "legacy-upload"
        for filename in ("approval-block.json", "successor.json"):
            row = json.loads((fixture / filename).read_text(encoding="utf-8"))
            folder = self.q.workdir(row["projectId"], row["runId"])
            delivery.write_record(folder / "approval-block.json", row)
        project, run = row["projectId"], row["runId"]
        saved = approval.decisions(folder.parent, "prod", project)
        def hold(records, members, digest):
            return approval.restriction(records, run, self.q.base, operation=approval.UPLOAD, members=members, digest=digest)
        self.assertIsNone(hold(saved, ["independent"], DIGEST))
        group, = row["rejectedGroups"]
        denied = hold(saved, group["memberIds"], group["sha256"])
        self.assertEqual((denied["missingEvidence"], denied["originRunId"]), ([], row["originalRunId"]))
        self.assertIsNotNone(hold(saved, ["independent"], group["sha256"]))
        self.assertIsNotNone(hold(saved, [group["assetId"], "another"], DIGEST))
        approval.record_denial(folder, "prod", project, run, denial(project, run, scope="project"))
        hold_all = hold(approval.decisions(folder.parent, "prod", project), ["independent"], DIGEST)
        self.assertEqual(hold_all["decisionScope"], "project")

    def test_old_copy_missing_origin_ambiguity_and_conflicting_fields(self):
        old, origin, modern, copy = self.old_block_files(archive=True)
        block = self.work / "approval-block.json"
        def held(reason):
            with self.assertRaises(approval.LocalHold) as hold:
                self.q.check_write_hold("p", "r", operation=approval.UPLOAD, members=["C"], digest="e" * 64)
            self.assertIn(reason, " ".join(hold.exception.hold["missingEvidence"]))
        for field, value in (("originalRecord", copy["originalRecord"].replace("runs", "runs-test")),
                             ("originalReviewId", "different"), ("originalTargetItemId", "different"),
                             ("scope", "所有项目回传暂缓"), ("decisionScope", "project"), ("operation", "start"),
                             ("destination", "https://foreign.invalid"), ("originalCommand", "python foreign-command.py"),
                             ("groups", [dict(copy["rejectedGroups"][0], sha256="1" * 64)]),
                             ("rejectedGroups", [dict(copy["rejectedGroups"][0], priorGroupNumber=90)])):
            with self.subTest(field=field):
                delivery.write_record(block, {**copy, "decisionSource": modern["decisionSource"], field: value})
                held(field if field != "rejectedGroups" else "priorGroupNumber")
        delivery.write_record(block, copy)
        archived, = (old.parent / "approval-denials").glob("*.json")
        duplicate = archived.with_name("duplicate.json")
        delivery.write_record(duplicate, modern)
        held("unique original")
        duplicate.unlink()
        old.unlink()
        held("originalRecord")
        delivery.write_record(old, origin)
        with self.assertRaises(approval.LocalHold):
            self.q.check_write_hold("p", "earlier", operation=approval.UPLOAD, members=["B", "C"], digest=DIGEST)

    def test_new_batch_denial_stops_actual_transport(self):
        self.old_block_files()
        independent = artwork_fixtures.ArtworkTests.original_frame("C")
        self.deny(members=("C",), digest=hashlib.sha256(independent).hexdigest())
        with patch("requests.request") as transport:
            with self.assertRaises(approval.LocalHold):
                platform.Queue.request(self.q, "/repaint/projects/p/runs/r/assets/C/candidates", "POST", data=independent)
            transport.assert_not_called()

    def test_transcription_must_agree_on_every_group_and_have_one_review_target(self):
        old, origin, _, copy = self.old_block_files()
        images = {"A": PNG}
        for num, size in enumerate((4, 4, 4, 4, 5), 8):
            members = [f"asset-{num}-{n}" for n in range(size)]
            asset = members[0]
            images[asset] = artwork_fixtures.ArtworkTests.original_frame(asset)
            digest = hashlib.sha256(images[asset]).hexdigest()
            for m in members:
                self.q.items[m] = dict(self.q.items["C"], assetId=m, linkGroupId=str(num),
                                       linkGroupMembers=[other for other in members if other != m])
            origin["rejectedGroups"].append({"number": num, "representative": asset, "members": members,
                "sourceVersions": {m: "v-" + m for m in members}, "status": "approval-rejected", "finalSha256": digest})
            copy["rejectedGroups"].append({"priorGroupNumber": num, "assetId": asset,
                                           "memberIds": members[::-1], "sha256": digest})
        delivery.write_record(old, origin)
        block = self.work / "approval-block.json"
        delivery.write_record(block, copy)
        before = old.read_bytes(), block.read_bytes()
        groups = [g["members"] for g in origin["rejectedGroups"]]
        self.assertEqual((len(groups), sum(map(len, groups))), (6, 23))
        self.q.dispatch(*groups, ["C"])
        self.assertEqual(self.poll()["resume"][0]["approvalWork"]["eligibleRepresentatives"], ["C"])
        with patch("requests.request") as post:
            for run in ("earlier", "r"):
                self.q.task["runId"] = run
                for asset, png in images.items():
                    with self.assertRaises(approval.LocalHold):
                        platform.Queue.request(self.q, f"/repaint/projects/p/runs/{run}/assets/{asset}/candidates", "POST", data=png)
            post.assert_not_called()
        self.assertEqual((old.read_bytes(), block.read_bytes()), before)
        def check():
            self.q.check_write_hold("p", "r", operation=approval.UPLOAD, members=["C"], digest="b" * 64)
        check()
        delivery.write_record(block, {**copy, "rejectedGroups": copy["rejectedGroups"][:-1]})
        with self.assertRaisesRegex(approval.LocalHold, "rejectedGroups"):
            check()
        delivery.write_record(block, copy)
        other = self.q.workdir("p", "another") / "approval-block.json"
        delivery.write_record(other, {**copy, "runId": "another", "originalTargetItemId": "different-command"})
        with self.assertRaisesRegex(approval.LocalHold, "unique original"):
            check()

    def test_conflicting_copy_even_with_same_source_stays_held(self):
        original = self.deny()
        for changed in ({"operation": "start"}, {"denialReason": "another decision"},
                        {"decisionScope": "project"}, {"processStarted": True}, {"decisionStage": "platform-error"}):
            with self.subTest(changed=changed):
                delivery.write_record(self.work / "approval-block.json", {
                    "environment": "prod", "projectId": "p", "runId": "r", "status": "blocked",
                    "decisionSource": original["decisionSource"], **changed})
                with self.assertRaises(approval.LocalHold):
                    self.q.check_write_hold("p", "r", operation=approval.UPLOAD, members=["C"], digest=DIGEST)

    def historical_copy(self):
        original = denial("p", "older")
        source = original["decisionSource"]
        source["reviewId"] = str(uuid4())
        saved = approval.record_denial(self.q.workdir("p", "older"), "prod", "p", "older", original)
        path = Path(saved["record"])
        return original, {"status": "blocked", "environment": "prod", "projectId": "p", "runId": "r",
                "originalRunId": "older", "originalReviewId": source["reviewId"],
                "originalTargetItemId": source["itemId"], "originalRecord": "X:\\other-host\\runs\\p\\auto\\older"
                + "\\approval-denials\\" + path.name, "rejectedGroups": original["groups"],
                "destination": original["destination"], "operation": original["operation"]}

    def test_historical_copy_without_decision_source_poll_start_and_upload(self):
        _, copy = self.historical_copy()
        self.assertEqual(self.poll()["resume"][0]["approvalWork"]["eligibleRepresentatives"], ["C"])
        path = self.work / "approval-block.json"
        delivery.write_record(path, copy)
        plan = self.poll()["resume"][0]["approvalWork"]
        self.assertEqual(plan["eligibleRepresentatives"], ["C"])
        with self.q.start("p", "r", deliver_ready=False) as lease:
            self.assertTrue(lease["working"])
        for members in (["A"], ["A", "B"], ["B", "C"]):
            with self.assertRaises(approval.LocalHold):
                self.q.check_write_hold("p", "r", operation=approval.UPLOAD, members=members, digest=DIGEST)
        with patch("requests.request") as transport:
            transport.return_value.status_code = 200
            transport.return_value.json.return_value = {}
            for asset in ("A", "C"):
                route = f"/repaint/projects/p/runs/r/assets/{asset}/candidates"
                if asset == "A":
                    with self.assertRaises(approval.LocalHold):
                        platform.Queue.request(self.q, route, "POST", data=PNG)
                else:
                    platform.Queue.request(self.q, route, "POST", data=PNG)
            self.assertEqual(transport.call_count, 1)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), copy)
        self.deny(members=("C",))
        with self.assertRaises(approval.LocalHold):
            self.q.check_write_hold("p", "r", operation=approval.UPLOAD, members=["C"], digest=DIGEST)

    def test_new_source_does_not_override_contradictory_historical_fields(self):
        original, copy = self.historical_copy()
        copy["decisionSource"] = original["decisionSource"]
        for field, value in (("originalRunId", "wrong"), ("originalReviewId", "different"),
                             ("originalTargetItemId", "different"), ("originalRecord", "/other/file.json"),
                             ("rejectedGroups", [dict(original["groups"][0], sha256="a"*64)])):
            with self.subTest(field=field):
                delivery.write_record(self.work / "approval-block.json", {**copy, field: value})
                with self.assertRaises(approval.LocalHold) as hold:
                    self.q.check_write_hold("p", "r", operation=approval.UPLOAD, members=["C"], digest=DIGEST)
                self.assertIn(field, " ".join(hold.exception.hold["missingEvidence"]))

    def test_historical_review_item_and_separate_target_require_one_intact_original(self):
        original = denial("p", "older")
        source = original["decisionSource"]
        target = str(uuid4())
        original["targetItemId"] = target
        receipt = approval.record_denial(self.q.workdir("p", "older"), "prod", "p", "older", original)
        path = Path(receipt["record"])
        copy = {"status": "blocked", "originalRunId": "older", "originalReviewId": source["itemId"],
                "originalTargetItemId": target, "originalRecord": "/previous-host/runs/p/auto/older/approval-denials/" + path.name,
                "rejectedGroups": [dict(original["groups"][0], memberIds=["B", "A"])]}
        block = self.work / "approval-block.json"
        delivery.write_record(block, copy)
        def check_c():
            self.q.check_write_hold("p", "r", operation=approval.UPLOAD, members=["C"], digest=DIGEST)
        check_c()
        delivery.write_record(block, {**copy, "originalRecord": "/archive-from-previous-host/" + path.name})
        check_c()
        for changed in ({"environment": "test"}, {"projectId": "different"}, {"destination": "https://other.invalid"},
                        {"originalRecord": copy["originalRecord"].replace("/runs/", "/runs-test/")},
                        {"operation": "start"}, {"rejectedGroups": [dict(original["groups"][0], memberIds="AB")]},
                        {"rejectedGroups": [dict(original["groups"][0], memberIds=["A"])]},
                        {"rejectedGroups": [dict(original["groups"][0], assetId="B")]},
                        {"decisionSource": dict(source, itemId="other")}, {"originalTargetItemId": "missing"}):
            with self.subTest(fields=changed):
                delivery.write_record(block, {**copy, **changed})
                with self.assertRaises(approval.LocalHold):
                    check_c()
        delivery.write_record(block, copy)
        duplicate = path.with_name("other-original.json")
        delivery.write_record(duplicate, original)
        with self.assertRaises(approval.LocalHold):
            check_c()
        duplicate.unlink()
        path.unlink()
        delivery.write_record(block, {k: v for k, v in copy.items() if k != "status"})
        with self.assertRaises(approval.LocalHold):
            check_c()

    def test_historical_project_decision_remains_project_wide(self):
        original = denial("p", "older", scope="project")
        original["reviewId"] = str(uuid4())
        receipt = approval.record_denial(self.q.workdir("p", "older"), "prod", "p", "older", original)
        delivery.write_record(self.work / "approval-block.json", {"status": "blocked", "originalRunId": "older",
            "originalReviewId": original["reviewId"], "originalTargetItemId": original["decisionSource"]["itemId"],
            "originalRecord": Path(receipt["record"]).name, "rejectedGroups": []})
        for run in ("older", "r", "later"):
            with self.assertRaises(approval.LocalHold) as hold:
                self.q.check_write_hold("p", run, operation=approval.UPLOAD, members=["C"], digest=DIGEST)
            self.assertEqual((hold.exception.hold["decisionScope"], hold.exception.hold["missingEvidence"]), ("project", []))

    def test_scope_in_a_mutable_summary_alone_cannot_release_other_items(self):
        delivery.write_record(self.work / "approval-block.json", dict(denial("p", "r"), status="blocked"))
        with self.assertRaises(approval.LocalHold) as hold:
            self.q.check_write_hold("p", "r", operation=approval.UPLOAD, members=["C"], digest=DIGEST)
        self.assertIn("linked original denial", hold.exception.hold["missingEvidence"])

    def test_same_effect_with_different_window_representative_and_batch_id(self):
        self.deny(run="older")
        self.q.dispatch("BC")
        self.enterContext(patch.object(platform.artwork, "ready_uploads", return_value=[
            {"assetId": "B", "sha256": DIGEST, "memberIds": ["B", "C"]}]))
        for owner in ("old-window", "replacement"):
            with patch.dict(os.environ, CODEX_THREAD_ID=owner):
                with self.assertRaises(approval.LocalHold):
                    self.q.check_write_hold("p", "r", operation=approval.UPLOAD, members=["B", "C"], digest=DIGEST)
                report = self.poll()
                self.assertFalse(report["resume"])
                self.assertEqual(report["waitingForAdmin"][0]["originRunId"], "older")
        # Independent scope and content are eligible for a fresh runtime request.
        self.q.check_write_hold("p", "r", operation=approval.UPLOAD, members=["C"], digest=DIGEST)
        self.q.check_write_hold("p", "r", operation=approval.UPLOAD, members=["B"], digest="2"*64)

    def test_final_transport_rechecks_actual_png_and_live_members(self):
        self.deny(run="older")
        self.q.org, self.q.operator = "fixture", "test"
        route = "/repaint/projects/p/runs/r/assets/A/candidates"
        with patch("requests.request") as http:
            http.return_value.status_code = 200
            http.return_value.json.return_value = {}
            with self.assertRaises(approval.LocalHold):
                platform.Queue.request(self.q, route, "POST", data=PNG, params={"setAsPrimary": "true"})
            http.assert_not_called()
            platform.Queue.request(self.q, route.replace("/A/", "/C/"), "POST", data=PNG, params={"setAsPrimary": "true"})
            self.assertEqual(http.call_count, 1)

    def test_denial_arriving_during_readback_stops_the_post(self):
        self.deny(members=("C",))
        original = self.q.request
        def read_then_deny(path, method="GET", **options):
            reply = original(path, method, **options)
            if path.endswith("/assets/A"):
                self.deny()
            return reply
        with patch.object(self.q, "request", side_effect=read_then_deny), patch("requests.request") as http:
            with self.assertRaises(approval.LocalHold):
                platform.Queue.request(self.q, "/repaint/projects/p/runs/r/assets/A/candidates", "POST", data=PNG)
            http.assert_not_called()

    def test_project_run_destination_and_environment(self):
        self.deny(scope="run")
        self.q.check_write_hold("p", "next", operation=approval.UPLOAD, members=["A"], digest=DIGEST)
        with self.assertRaises(approval.LocalHold):
            self.q.check_write_hold("p", "r")
        self.deny(scope="project")
        with self.assertRaises(approval.LocalHold):
            self.q.check_write_hold("p", "next")
        self.q.check_write_hold("different-project", "r")
        self.q.environment = "test"
        self.q.check_write_hold("p", "r")
        q = self.q
        q.environment = "prod"
        separate = denial("p", "earlier")
        folder = q.workdir("p", "earlier")
        approval.record_denial(folder, "prod", "p", "earlier", separate)
        records = [r for r in approval.decisions(folder.parent, "prod", "p") if r["runId"] == "earlier"]
        check = dict(operation=approval.UPLOAD, members=["A"], digest=DIGEST)
        self.assertTrue(approval.restriction(records, "next", "https://API.EXAMPLE.INVALID:443/v1/", **check))
        self.assertIsNone(approval.restriction(records, "next", "https://other.invalid/v1", **check))

    def test_unscoped_legacy_denial_reports_missing_evidence(self):
        delivery.write_record(self.work / "approval-block.json", {"environment": "prod", "projectId":"p",
            "runId":"r", "status":"blocked", "adminReviewRequired":True})
        hold = self.poll()["waitingForAdmin"][0]
        self.assertIn("decisionScope", hold["missingEvidence"])
        self.assertEqual(hold["stage"], "local-dispatch-hold")
        with self.assertRaises(approval.LocalHold):
            self.q.check_write_hold("p", "successor", operation=approval.UPLOAD, members=["C"], digest=DIGEST)

    def test_decision_is_idempotent_and_cannot_grant_approval(self):
        record = self.deny()
        folder = self.work
        approval.record_denial(folder, "prod", "p", "r", record)
        with self.assertRaises(ValueError):
            approval.record_denial(folder, "prod", "p", "r", dict(record, groups=[]))
        with self.assertRaises(ValueError):
            approval.record_denial(folder, "prod", "p", "r", dict(record, stage="approved"))
        with self.assertRaisesRegex(ValueError, "原始决定"):
            approval.record_denial(folder, "prod", "p", "r", dict(record, denialReason="different"))
        self.assertEqual(len(list((folder / "approval-denials").glob("*.json"))), 1)

    def test_registration_cli_requires_bound_owner_and_matching_environment(self):
        project, run, owner = (str(uuid4()) for _ in range(3))
        root = Path(self.tmp.name)
        for environment in ("test", "prod"):
            folder = root / platform.settings[environment]["runs_directory"] / project / "auto" / run
            record = dict(denial(project, run), environment=environment)
            record["decisionSource"]["threadId"] = owner
            delivery.write_record(folder / "dispatch.json", {"environment": environment, "projectId": project,
                                                            "runId": run, "threadId": owner})
            input_file = root / "decision.json"
            delivery.write_record(input_file, record)
            args = ["queue", "--env", environment, "--assigned-run", run, "record-denial", project, run, str(input_file)]
            with patch.object(platform, "ROOT", root), patch.object(sys, "argv", args), patch.dict(
                    os.environ, CODEX_THREAD_ID=owner), contextlib.redirect_stdout(io.StringIO()) as output:
                platform.main()
                receipt = json.loads(output.getvalue())
                self.assertEqual(receipt["stage"], "command-approval-denied")
                self.assertIs(receipt["processStarted"], False)
                with patch.dict(os.environ, CODEX_THREAD_ID=str(uuid4())), self.assertRaises(ValueError):
                    platform.main()

    def test_mixed_batch_rejected_before_first_post(self):
        self.deny()
        self.q.task["items"].reverse()  # The independent group appears first.
        with patch.object(platform.artwork, "check_access"), self.assertRaises(approval.LocalHold):
            platform.artwork.deliver_groups(self.q, "p", "r", images={"C": DIGEST, "A": DIGEST})
        self.assertEqual(self.q.uploads, [])

    def test_preflight_get_failure_is_not_an_upload_error(self):
        self.deny(members=("C",))
        with patch.object(self.q, "detail", side_effect=requests.Timeout()), patch("requests.request") as transport:
            with self.assertRaises(approval.LocalHold) as failure:
                platform.Queue.request(self.q, "/repaint/projects/p/runs/r/assets/A/candidates",
                                       "POST", params={"setAsPrimary": "true"}, data=PNG)
            self.assertEqual(failure.exception.hold["stage"], "local-dispatch-hold")
            self.assertIs(failure.exception.hold["uploadSent"], False)
            transport.assert_not_called()

    def test_platform_error_is_distinct_from_a_runtime_refusal(self):
        transport = self.q.request
        def reject(path, method="GET", **options):
            if method == "POST":
                raise delivery.PlatformError("platform rejected the upload", 403)
            return transport(path, method, **options)
        with patch.object(self.q, "request", side_effect=reject), self.assertRaises(ValueError):
            self.q.deliver("p", "r", "A", self.picture)
        stages = approval.upload_stages(self.work, "p", "r")
        self.assertEqual(stages, [{"assetId": "A", "stage": "platform-error", "platformStatus": 403}])
        self.assertEqual(approval.decisions(self.work.parent, "prod", "p"), [])

    def test_lost_response_checks_members_before_sending_remaining_group(self):
        # A commits. The process dies before receiving a receipt. C hasn't been sent.
        transport = self.q.request
        def interrupt(path, method="GET", **options):
            result = transport(path, method, **options)
            if method == "POST" and path.endswith("/candidates"):
                raise SystemExit("simulated interruption")
            return result
        with patch.object(self.q, "request", side_effect=interrupt), self.assertRaises(SystemExit):
            self.q.deliver("p", "r", "A", self.picture)
        self.assertEqual(self.q.uploads, ["A"])
        self.deny(members=("unrelated",))
        delivery.write_record(self.work / "upload-pending" / delivery.record_name("C"),
                              {"projectId":"p","runId":"r","assetId":"C","sha256":DIGEST,"file":self.picture.name,"attempts":0})
        self.q.items["B"]["primaryImage"]["url"] = "https://media.invalid/stale"
        with patch.object(delivery, "media_digest", side_effect=lambda url: "mismatch" if url.endswith("/stale") else DIGEST):
            self.assertTrue(delivery.resume_uploads(self.q, "p", "r")["issues"])
            self.assertEqual(self.q.uploads, ["A"])
            self.q.items["B"]["primaryImage"]["url"] = "https://media.invalid/new"
            self.assertFalse(delivery.resume_uploads(self.q, "p", "r")["issues"])
            self.assertTrue(delivery.verify_uploads(self.q, "p", "r")["complete"])
            self.poll()
            delivery.resume_uploads(self.q, "p", "r")
        self.assertEqual(self.q.uploads, ["A", "C"])
        self.q.items["B"]["primaryImage"]["url"] = ""
        self.assertFalse(delivery.verify_uploads(self.q, "p", "r")["complete"])

    def test_reconnect_after_one_effective_upload_only_reads_receipt_and_linked_images(self):
        self.q.dispatch("AB")
        request = self.q.request
        def disconnect(path, method="GET", **options):
            result = request(path, method, **options)
            if method == "POST":
                raise SystemExit("platform applied the upload before connection loss")
            return result
        with patch.object(self.q, "request", side_effect=disconnect), self.assertRaises(SystemExit):
            self.q.deliver("p", "r", "A", self.picture)
        ack = self.work / "upload-acks" / delivery.record_name("A")
        self.assertFalse(ack.exists())
        self.assertEqual(self.q.uploads, ["A"])
        def read_only(path, method="GET", **options):
            self.assertEqual(method, "GET")
            return request(path, method, **options)
        with patch.object(self.q, "request", side_effect=read_only), patch.object(delivery, "media_digest", return_value=DIGEST):
            self.q.items["B"]["primaryImage"]["url"] = ""
            self.assertTrue(delivery.resume_uploads(self.q, "p", "r")["issues"])
            self.q.items["B"]["primaryImage"]["url"] = "https://media.invalid/new"
            for _ in range(2):
                self.assertFalse(delivery.resume_uploads(self.q, "p", "r")["issues"])
            self.assertTrue(delivery.verify_uploads(self.q, "p", "r")["complete"])
        receipt = json.loads(ack.read_text(encoding="utf-8"))
        self.assertTrue(receipt["recoveredFromReadback"])
        self.assertEqual(receipt["sha256"], DIGEST)
        self.assertEqual(receipt["receipt"]["variantId"], self.q.items["B"]["primaryImage"]["variantId"])
        self.assertEqual(self.q.uploads, ["A"])
