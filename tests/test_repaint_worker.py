import copy
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock, patch
from uuid import uuid4

from scripts import repaint_worker as worker
from test_upload_decisions import denial


class WorkerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project, self.seed, self.scheduler, self.thread = [str(uuid4()) for _ in range(4)]
        self.assignment = worker.Assignment(self.root / "runs", self.project, self.seed)
        self.folder = self.assignment.folder
        self.folder.mkdir(parents=True)
        self.dispatch = {"projectId": self.project, "runId": self.seed, "environment": "prod",
                         "reservationId": "slot", "slotReserved": True, "schedulerThreadId": self.scheduler,
                         **{k: str(uuid4()) for k in ("authorizationThreadId", "authorizationTurnId", "authorizationUserItemId")}}
        self.save()
        self.task = {"runId": self.seed, "status": 1, "done": 0, "total": 1, "items": [
            {"assetId": "A", "memberIds": ["A"], "type": "scene", "done": False}]}
        worker.platform.write_record(self.folder / "dispatch-inputs.json",
                                     {**self.dispatch, "task": self.task})
        self.queue = MagicMock()
        self.queue.workdir.return_value = self.folder.parent
        self.queue.detail.return_value = self.task
        self.queue.request.side_effect = lambda path: {"projectId": self.project,
            "repaintStatus": self.queue.detail.return_value["status"], "repaintTask": self.queue.detail.return_value}
        self.rpc = MagicMock()
        self.rpc.call.side_effect = self.call
        self.rpc.wait.return_value = "completed"
        env = patch.dict(os.environ, {"CODEX_THREAD_ID": self.scheduler})
        env.start()
        self.addCleanup(env.stop)

    def save(self):
        worker.platform.write_record(self.folder / "dispatch.json", self.dispatch)

    def call(self, method, p):
        if method == "project/list":
            return {"data": [{"id": "work", "roots": [{"path": str(self.root)}]}]}
        if method == "thread/turns/list":
            if p.get("itemsView") == "full":
                self.assertEqual(p["threadId"], self.dispatch["authorizationThreadId"])
                return {"data": [{"id": self.dispatch["authorizationTurnId"], "itemsView": "full", "items": [
                    {"id": self.dispatch["authorizationUserItemId"], "type": "userMessage",
                     "content": [{"type": "text", "text": "原始业务授权"}]}]}]}
            return {"data": [{"status": "completed"}]}
        if method in ("thread/start", "thread/resume"):
            self.assertEqual(p["approvalsReviewer"], "auto_review")
            self.assertFalse({"sandbox", "approvalPolicy", "permissions"}.intersection(p))
            return {"thread": {"id": self.thread, "projectId": "work"}, "cwd": str(self.root),
                    "model": worker.MODEL, "reasoningEffort": "high", "approvalPolicy": "on-request",
                    "approvalsReviewer": "auto_review"}
        if method == "thread/name/set":
            return {}
        if method == "turn/start":
            self.assertEqual((p["approvalsReviewer"], p["model"], p["effort"]), ("auto_review", worker.MODEL, "high"))
            self.assertEqual(worker.platform.read_record(self.folder / "dispatch.json")["threadId"], self.thread)
            return {"turn": {"id": "turn"}}
        self.fail(method)

    def run_job(self):
        return worker.run_worker(self.queue, self.assignment, self.root, self.rpc)

    def test_original_user_and_proposal_on_different_pages(self):
        thread = self.dispatch["authorizationThreadId"]
        turn = self.dispatch["authorizationTurnId"]
        item = self.dispatch["authorizationUserItemId"]
        proposal = str(uuid4())
        self.dispatch["authorizationProposalTurnId"] = proposal
        pages = {
            None: ([{"id": proposal, "itemsView": "full", "items": [
                {"type": "agentMessage", "phase": "commentary", "text": "草稿"},
                {"type": "agentMessage", "phase": "final_answer", "text": "关联提议"}]}], "older"),
            "older": ([{"id": turn, "itemsView": "full", "items": [
                {"type": "userMessage", "id": item, "content": [{"type": "text", "text": "仅测试"}]}]}], None),
        }
        def history(method, params):
            if method != "thread/turns/list":
                raise RuntimeError(f"{method} is not supported yet")
            self.assertEqual((params["threadId"], params["itemsView"]), (thread, "full"))
            rows, cursor = pages[params.get("cursor")]
            return {"data": rows, "nextCursor": cursor}
        self.rpc.call.side_effect = history
        result = worker.original_message(self.rpc, self.dispatch)
        self.assertIn("仅测试", result)
        self.assertIn("关联提议", result)
        self.assertNotIn("草稿", result)
        pages["older"][0][0]["items"][0]["type"] = "agentMessage"
        with self.assertRaisesRegex(ValueError, item):
            worker.original_message(self.rpc, self.dispatch)

    def test_legacy_started_round_wakes_only_proven_original_thread(self):
        self.dispatch.update(threadId=self.thread, hostId="local", workerTransport=worker.ROUTE)
        self.save()
        self.task["status"] = 3
        (self.folder / "started").touch()
        worker.platform.write_record(self.folder / "claim.json", {
            "projectId": self.project, "environment": "prod", "seed": self.seed,
            "runs": [self.seed], "claimToken": "test-token"})
        queue = worker.platform.Queue.__new__(worker.platform.Queue)
        queue.runs_dir = self.assignment.runs
        owned = False

        def read(path, **kwargs):
            if path == "/projects/" + self.project:
                return {"projectId": self.project, "repaintStatus": 3, "repaintTask": self.task}
            self.assertEqual(path, worker.platform.repaint_claim.route(self.project, self.seed))
            return {"runId": self.seed, "status": 3, "claimId": "claim", "owned": owned}

        with patch.object(queue, "request", side_effect=read):
            with self.assertRaisesRegex(ValueError, "归属待核"):
                worker.run_worker(queue, self.assignment, self.root, self.rpc)
            self.rpc.call.assert_not_called()
            owned = True
            result = worker.run_worker(queue, self.assignment, self.root, self.rpc)
        self.assertEqual(result["threadId"], self.thread)
        resumes = [c for c in self.rpc.call.call_args_list if c.args[0] == "thread/resume"]
        self.assertEqual([c.args[1]["threadId"] for c in resumes], [self.thread])
        self.assertNotIn("thread/start", [c.args[0] for c in self.rpc.call.call_args_list])

    def test_creation_and_resume_pin_reviewer_on_every_turn(self):
        for _ in range(2):
            self.assertEqual(self.run_job()["status"], "completed")
        methods = [call.args[0] for call in self.rpc.call.call_args_list]
        self.assertEqual([methods.count(s) for s in ("thread/start", "thread/resume", "turn/start")], [1, 1, 2])

    def test_pending_system_request_is_not_answered_or_replayed(self):
        self.rpc.wait.side_effect = worker.ReviewRequired("item/commandExecution/requestApproval")
        with self.assertRaises(worker.ReviewRequired):
            self.run_job()
        self.rpc.reset_mock()
        with self.assertRaisesRegex(ValueError, "待处理"):
            self.run_job()
        self.rpc.call.assert_not_called()

    def test_historical_group_block_dispatches_independent_group_for_its_own_review(self):
        fixtures = Path(__file__).parent / "fixtures" / "legacy-upload"
        old = json.loads((fixtures / "approval-block.json").read_text(encoding="utf-8"))
        copy = json.loads((fixtures / "successor.json").read_text(encoding="utf-8"))
        copy["originalRecord"] = copy["originalRecord"].replace(copy["projectId"], self.project)
        copy.update(projectId=self.project, runId=self.seed)
        old["projectId"] = self.project
        worker.platform.write_record(self.folder.parent / old["runId"] / "approval-block.json", old)
        worker.platform.write_record(self.folder / "approval-block.json", copy)
        self.dispatch.update(threadId=self.thread, hostId="local", workerTransport=worker.ROUTE)
        self.save()
        plan = worker.platform.Queue.__new__(worker.platform.Queue)
        plan.runs_dir = self.assignment.runs
        self.queue.approval_work.side_effect = plan.approval_work
        held = old["rejectedGroups"][0]
        self.task["items"] = [{**self.task["items"][0], "assetId": held["representative"], "memberIds": held["members"]},
                              {**self.task["items"][0], "assetId": "C", "memberIds": ["C"]}]
        self.task["total"] = 2
        worker.platform.write_record(self.folder / "dispatch-inputs.json", {**self.dispatch, "task": self.task})
        self.task["status"] = 3
        self.rpc.wait.side_effect = worker.ReviewRequired("item/commandExecution/requestApproval",
            {"threadId": self.thread, "turnId": "turn", "itemId": "new-command"})
        with self.assertRaises(worker.ReviewRequired):
            self.run_job()
        calls = [c.args for c in self.rpc.call.call_args_list]
        self.assertEqual([p["threadId"] for m, p in calls if m == "thread/resume"], [self.thread])
        message = next(p["input"][0]["text"] for m, p in calls if m == "turn/start")
        self.assertIn('"eligibleRepresentatives": ["C"]', message)
        self.assertIn(self.dispatch["authorizationUserItemId"], message)
        self.assertEqual(worker.platform.read_record(self.folder / "worker-turn.json")["status"], "waiting-on-runtime")
        self.assertTrue(all(call.args[0].startswith("/projects/") and len(call.args) == 1
                            for call in self.queue.request.call_args_list))

    def test_declined_native_command_then_independent_batch_wakes_original_owner(self):
        self.task["items"].append({**self.task["items"][0], "assetId": "B", "memberIds": ["B"]})
        self.task["total"] = 2
        worker.platform.write_record(self.folder / "dispatch-inputs.json", {**self.dispatch, "task": self.task})
        self.enterContext(patch.dict(worker.platform.settings["prod"], assigned_api_base="https://api.example.invalid/v1"))
        plan = worker.platform.Queue({"REPAINT_API_BASE_URL": "https://api.example.invalid/v1",
                                     "REPAINT_API_KEY": "dummy"})
        plan.runs_dir = self.assignment.runs
        self.queue.approval_work.side_effect = plan.approval_work
        ids = {"threadId": self.thread, "turnId": "turn", "itemId": "upload-call"}
        self.rpc.wait.side_effect = worker.ReviewRequired("item/commandExecution/requestApproval", ids)
        with self.assertRaises(worker.ReviewRequired):
            self.run_job()
        self.rpc.wait.side_effect = None
        self.task["status"] = 3

        def read_item(method, params):
            if method == "thread/turns/list" and params.get("itemsView") and params["threadId"] == self.thread:
                return {"data": [{"id": ids["turnId"], "itemsView": "full", "items": [{
                    "id": ids["itemId"], "type": "commandExecution", "status": "declined", "exitCode": None}]}]}
            return self.call(method, params)

        self.rpc.call.side_effect = read_item
        with self.assertRaisesRegex(ValueError, "进程未启动"):
            self.run_job()
        self.rpc.reset_mock()
        self.assertEqual(self.run_job()["status"], "local-dispatch-hold")
        self.rpc.call.assert_not_called()
        record = denial(self.project, self.seed, members=("A",))
        record["decisionSource"] = ids
        record["reviewId"] = str(uuid4())
        saved = worker.platform.repaint_approval.record_denial(self.folder, "prod", self.project, self.seed, record)
        successor = str(uuid4())
        worker.platform.write_record(self.folder.parent / successor / "approval-block.json",
            {"environment": "prod", "projectId": self.project, "runId": successor, "status": "blocked",
             "decisionSource": ids, "originRunId": self.seed})
        worker.platform.write_record(self.folder.parent / successor / "dispatch.json",
            {"environment": "prod", "projectId": self.project, "runId": successor, "status": "blocked",
             "originalRunId": self.seed, "originalReviewId": record["reviewId"], "originalTargetItemId": ids["itemId"],
             "originalRecord": Path(saved["record"]).name, "rejectedGroups": record["groups"]})
        self.assertEqual(self.run_job()["status"], "completed")
        calls = [c.args for c in self.rpc.call.call_args_list]
        self.assertEqual([p["threadId"] for method, p in calls if method == "thread/resume"], [self.thread])
        self.assertNotIn("thread/start", [m for m, _ in calls])
        prompt = next(p["input"][0]["text"] for m, p in calls if m == "turn/start")
        self.assertIn('"eligibleRepresentatives": ["B"]', prompt)
        self.assertIn(self.dispatch["authorizationUserItemId"], prompt)
        self.assertIn("原始业务授权", prompt)
        worker.platform.repaint_approval.record_denial(self.folder, "prod", self.project, self.seed,
                                                     denial(self.project, self.seed, members=("B",)))
        self.rpc.reset_mock()
        for _ in range(2):
            self.assertEqual(self.run_job()["status"], "local-dispatch-hold")
        self.rpc.call.assert_not_called()

    def test_existing_desktop_owner_and_stale_reservation_cannot_be_adopted(self):
        self.dispatch.update(threadId=self.thread)
        self.save()
        with self.assertRaisesRegex(ValueError, "原窗口"):
            self.run_job()
        self.dispatch.update(slotReserved=False)
        self.save()
        with self.assertRaisesRegex(ValueError, "预留"):
            self.run_job()
        self.rpc.call.assert_not_called()

    def test_active_managed_turn_is_not_started_again(self):
        self.run_job()
        self.rpc.reset_mock()
        self.rpc.call.side_effect = lambda m, p: ({"data": [{"status": "inProgress"}]}
                                                if m == "thread/turns/list" and not p.get("itemsView") else self.call(m, p))
        self.assertEqual(self.run_job(), {"status": "active", "threadId": self.thread})
        self.assertNotIn("turn/start", [c.args[0] for c in self.rpc.call.call_args_list])

    def test_writer_conflict_recovers_in_original_desktop_turn_and_deduplicates(self):
        after, new = str(uuid4()), str(uuid4())
        latest = {"id": after, "status": "interrupted"}
        sessions = self.root / "sessions"
        rollout = sessions / "2026/01/01" / f"rollout-local-{self.thread}.jsonl"
        rollout.parent.mkdir(parents=True)
        def log_turn(turn, text, sender):
            output = f"<codex_delegation>\n  <source_thread_id>{sender}</source_thread_id>\n  <input>{text}</input>\n</codex_delegation>"
            events = [{"type": "task_started", "turn_id": turn}, {"type": "item_completed", "thread_id": self.thread,
                       "turn_id": turn, "item": {"type": "FunctionCallOutput", "namespace": "codex_app",
                                                "name": "send_message_to_thread", "output": output}}]
            with rollout.open("a", encoding="utf-8") as stream:
                for event in events:
                    stream.write(json.dumps({"type": "event_msg", "payload": event}) + "\n")
        log_turn(after, "old", self.scheduler)
        self.dispatch.update(threadId=self.thread, hostId="local", workerTransport=worker.ROUTE)
        self.save()
        def rpc(method, params):
            if method == "thread/resume":
                self.assertEqual(params["threadId"], self.thread)
                raise worker.ActiveWriterConflict("occupied")
            if method == "thread/turns/list" and not params.get("itemsView"):
                return {"data": [dict(latest)]}
            return self.call(method, params)
        self.rpc.call.side_effect = rpc
        auto = {"reviewer": "auto_review", "approvalPolicy": "on-request"}
        self.enterContext(patch.object(worker.platform.repaint_approval, "window_review", return_value=auto))
        with patch.object(worker.time, "time", return_value=10):
            action = self.run_job()
            self.assertEqual(action["status"], "resume-in-desktop")
            self.assertEqual((action["threadId"], action["afterTurnId"]), (self.thread, after))
            self.assertIn(self.project, action["prompt"])
            self.assertEqual(self.run_job()["status"], "check-desktop-resume")
        with patch.object(worker.time, "time", return_value=10 + worker.DESKTOP_RECEIPT_GRACE):
            offered = self.run_job()
            self.assertEqual((offered["resumeKey"], offered["prompt"]), (action["resumeKey"], action["prompt"]))
        key = action["resumeKey"]
        with patch.dict(os.environ, CODEX_THREAD_ID=self.thread):
            def accept():
                return worker.accept_desktop_resume(self.assignment, key, sessions=sessions)
            with self.assertRaisesRegex(ValueError, "尚未"):
                accept()
            latest.update(id=new, status="inProgress")
            log_turn(new, action["prompt"], str(uuid4()))
            with self.assertRaisesRegex(ValueError, "消息不匹配"):
                accept()
            log_turn(new, action["prompt"] + "modified", self.scheduler)
            with self.assertRaisesRegex(ValueError, "消息不匹配"):
                accept()
            log_turn(new, action["prompt"], self.scheduler)
            self.assertTrue(accept()["accepted"])
            self.assertTrue(accept()["accepted"])  # Local acknowledgment lost in the same turn.
            latest["id"] = str(uuid4())
            log_turn(latest["id"], action["prompt"], self.scheduler)
            self.assertFalse(accept()["accepted"])  # Delayed duplicate delivered in another turn.
        state = worker.platform.read_record(self.folder / "worker-turn.json")
        self.assertEqual((state["status"], state["turnId"]), ("desktop-resumed", new))
        self.assertEqual(self.run_job()["status"], "active")
        self.assertNotIn("thread/start", [c.args[0] for c in self.rpc.call.call_args_list])

    def test_writer_conflict_requires_confirmed_reviewer_and_original_binding(self):
        record = dict(self.dispatch, threadId=self.thread, workerTransport=worker.ROUTE, hostId="local")
        args = (self.thread, [{"id": str(uuid4()), "status": "interrupted"}], self.seed, "test")
        for reviewer in ("user", "unknown"):
            with patch.object(worker.platform.repaint_approval, "window_review", return_value={"reviewer": reviewer}):
                with self.assertRaisesRegex(ValueError, "审批设置"):
                    worker.desktop_resume(self.assignment, record, *args)
        with self.assertRaisesRegex(ValueError, "绑定"):
            worker.desktop_resume(self.assignment, dict(record, hostId="elsewhere"), *args)
        self.assertFalse((self.folder / "worker-turn.json").exists())

    def test_projects_with_the_same_name_and_other_rounds_do_not_share_instructions(self):
        project_b, seed_b = str(uuid4()), str(uuid4())
        self.dispatch["projectName"] = "同名剧"
        self.save()
        other = worker.Assignment(self.assignment.runs, project_b, seed_b)
        worker.platform.write_record(other.folder / "dispatch.json",
                                     {**self.dispatch, "projectId": project_b, "runId": seed_b})
        p = self.assignment.runs / self.project / "dispatch-instructions.json"
        rule = {"instruction": "先核对本剧已验收的正脸"}
        special = {"instruction": "本轮只做场景"}
        worker.platform.write_record(p, {"environment":"prod", "projectId":self.project, "allRuns":[rule],
                                         "runs":{self.seed:[special]}})
        read = worker.platform.dispatch_context
        self.assertEqual(read(self.assignment.runs, "prod", self.project, self.seed)["projectInstructions"], [rule, special])
        self.assertEqual(read(self.assignment.runs, "prod", self.project, seed_b)["projectInstructions"], [rule])
        self.assertEqual(read(self.assignment.runs, "prod", project_b, seed_b)["projectInstructions"], [])
        self.assertEqual(read(self.root / "runs-test", "test", self.project, self.seed)["projectInstructions"], [])
        self.run_job()
        turn, = [c.args[1] for c in self.rpc.call.call_args_list if c.args[0] == "turn/start"]
        self.assertIn(special["instruction"], turn["input"][0]["text"])

    def test_cross_project_worker_binding_blocks_before_sending_message(self):
        self.run_job()
        other = worker.Assignment(self.assignment.runs, str(uuid4()), str(uuid4()))
        worker.platform.write_record(other.folder / "dispatch.json",
                                     {"projectId": other.project, "runId": other.seed, "threadId":self.thread})
        self.rpc.reset_mock()
        with self.assertRaisesRegex(ValueError, "绑定到了其他项目"):
            self.run_job()
        self.rpc.call.assert_not_called()

    def test_waiting_request_rechecks_result_of_that_operation_only(self):
        ids = {"threadId": self.thread, "turnId": "turn", "itemId": "op"}
        self.rpc.wait.side_effect = worker.ReviewRequired("item/commandExecution/requestApproval", ids)
        with self.assertRaises(worker.ReviewRequired):
            self.run_job()
        self.rpc.wait.side_effect = None
        item = {"id": "op", "type": "commandExecution", "status": "inProgress", "exitCode": None}
        def checked(method, p):
            if method == "thread/turns/list" and p.get("itemsView") and p["threadId"] == self.thread:
                return {"data": [{"id": "turn", "itemsView": "full", "items": [item]}]}
            return self.call(method, p)
        self.rpc.call.side_effect = checked
        with patch.dict(os.environ, CODEX_HOME=str(self.root)):
            with self.assertRaisesRegex(ValueError, "待处理"):
                self.run_job()
            item.update(status="completed", exitCode=1)
            with self.assertRaisesRegex(ValueError, "缺少.*终态决定"):
                self.run_job()
            self.native_submission(ids, "approved")
            self.assertEqual(self.run_job()["status"], "completed")

    def native_submission(self, ids, decision, target="codex_core::session::handlers"):
        thread, turn, item = (ids[key] for key in ("threadId", "turnId", "itemId"))
        with closing(sqlite3.connect(self.root / "logs_2.sqlite")) as db:
            db.execute("CREATE TABLE IF NOT EXISTS logs (thread_id, target, feedback_log_body)")
            body = (f'session_loop{{thread_id={thread}}}: Submission thread_id={thread} submission_id={uuid4()} '
                    f'operation="exec_approval" parent_turn_id=None root_turn_id=None op=ExecApproval '
                    f'{{ id: "{item}", turn_id: Some("{turn}"), decision: {decision} }}')
            db.execute("INSERT INTO logs VALUES (?,?,?)", (thread, target, body))
            db.commit()

    def test_native_refusal_with_no_command_item_cannot_be_replaced_by_chat_text(self):
        ids = dict(threadId=self.thread, turnId=str(uuid4()), itemId="exec-" + str(uuid4()))
        previous = dict(reviewRequest="item/commandExecution/requestApproval", reviewIds=ids)
        self.rpc.call.return_value = {"data": [{"id": ids["turnId"], "itemsView": "full", "items": [
            {"type": "agentMessage", "id": "other", "text": "approved"}]}]}
        self.rpc.call.side_effect = None
        self.enterContext(patch.dict(os.environ, CODEX_HOME=str(self.root)))
        self.native_submission(ids, "approved", target="unrelated")
        for key in ids:
            self.native_submission({**ids, key: str(uuid4())}, "approved")
        with self.assertRaisesRegex(ValueError, ids["itemId"]):
            worker.operation_completed(self.rpc, self.thread, previous)
        self.native_submission(ids, "denied")
        seen = []
        with self.assertRaisesRegex(ValueError, "进程未启动"):
            worker.operation_completed(self.rpc, self.thread, previous, observe_denial=seen.append)
        self.assertEqual(seen, [ids])
        self.native_submission(ids, "approved")
        with self.assertRaisesRegex(ValueError, "冲突"):
            worker.operation_completed(self.rpc, self.thread, previous)

    def test_runtime_downgrade_and_platform_drift_leave_business_unstarted(self):
        def downgrade(method, p):
            result = self.call(method, p)
            if method == "thread/start":
                result["approvalsReviewer"] = "user"
            return result
        self.rpc.call.side_effect = downgrade
        with self.assertRaisesRegex(ValueError, "实际返回"):
            self.run_job()
        reserved = worker.platform.read_record(self.folder / "dispatch.json")
        self.assertEqual((reserved["threadId"], reserved["status"]), (self.thread, "provisioning"))
        changed = copy.deepcopy(self.task)
        changed["items"][0]["memberIds"].append("unexpected")
        self.queue.detail.return_value = changed
        with self.assertRaisesRegex(ValueError, "快照"):
            self.run_job()
        self.assertNotIn("turn/start", [c.args[0] for c in self.rpc.call.call_args_list])

    @unittest.skipUnless(shutil.which("codex"), "requires installed Codex app-server")
    def test_installed_protocol_create_and_resume_in_isolated_codex_home(self):
        env = {**os.environ, "CODEX_HOME": str(self.root)}
        with worker.connect(self.root, env=env) as rpc:
            rpc.call("project/create", {"name": "Local regression test", "idempotencyKey": str(uuid4()),
                                        "roots": [{"path": str(self.root)}]})
            project = worker.project_at(rpc, self.root)
            owner = worker.open_worker(rpc, self.root, project, None)
            rpc.call("thread/name/set", {"threadId": owner, "name": "Local regression test"})
        with worker.connect(self.root, env=env) as rpc:
            self.assertEqual(worker.open_worker(rpc, self.root, project, owner), owner)
            with worker.connect(self.root, env=env) as other:
                with self.assertRaises(worker.ActiveWriterConflict):
                    worker.open_worker(other, self.root, project, owner)
