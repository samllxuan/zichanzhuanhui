"""Opt-in desktop test: real durable chats and turns, in-memory platform, no platform I/O."""
import hashlib
import json
import os
import queue
import shlex
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from scripts import repaint_worker as worker
import test_repaint_worker as fixture
import test_repaint_delivery as delivery_fixture


def simulate_delivery(project, run):
    """Invoked by the real worker in its temporary project. All platform data stays here."""
    root = Path.cwd()
    queue = delivery_fixture.LocalQueue(root / "runs", project, run)
    folder = queue.workdir(project, run)
    state = root / "simulated-platform.json"
    primary = root / "simulated-primary.png"
    read, write = worker.platform.read_record, worker.platform.write_record
    assert read(folder / "dispatch.json")["threadId"] == os.environ["CODEX_THREAD_ID"]
    png = root / "sample.png"
    if state.is_file():
        committed = read(state)
        queue.item, queue.info = committed["item"], committed["asset"]
        def read_primary(url, **_):
            assert url == queue.info["primaryImage"]["url"]
            return hashlib.sha256(primary.read_bytes()).hexdigest()
        with patch.object(delivery_fixture.delivery, "media_digest", side_effect=read_primary):
            queue.deliver(project, run, "A", png, readback_only=True)
            verified = delivery_fixture.delivery.verify_uploads(queue, project, run)
        assert verified["complete"] and queue.posts == 0
        return
    (folder / "started").touch()
    write(folder / "start-receipt.json", {"runId": run, "environment": "prod", "projectId": project,
                                          "status": 3, "ownershipConfirmed": True})
    png.write_bytes(delivery_fixture.PNG)
    request = queue.request
    def drop_response(path, method="GET", **options):
        response = request(path, method, **options)
        if method == "POST":
            primary.write_bytes(options["data"])
            write(state, {"item": queue.item, "asset": queue.info, "posts": queue.posts,
                          "uploadedSha256": hashlib.sha256(options["data"]).hexdigest()})
            raise SystemExit(0)  # Platform committed. The upload process never received its response.
        return response
    queue.outcomes = ["ok"]
    with patch.object(queue, "request", drop_response):
        queue.deliver(project, run, "A", png)


@unittest.skipUnless(os.environ.get("REPAINT_TEST_NATIVE_HISTORY") == "1", "requires a signed-in desktop runtime")
class NativeHistoryTests(unittest.TestCase):
    def test_native_decline_survives_reconnect_without_a_process(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        with worker.connect(root) as rpc:
            project = rpc.call("project/create", {"name": "QA 原生拒绝回读", "idempotencyKey": str(uuid4()),
                               "roots": [{"path": str(root)}]})["project"]["id"]
            chat = rpc.call("thread/start", {"projectId": project, "cwd": str(root), "model": worker.MODEL,
                            "approvalPolicy": "on-request", "approvalsReviewer": "user", "sandbox": "read-only"})
            owner = chat["thread"]["id"]
            turn = rpc.call("turn/start", {"threadId": owner, "input": [{"type": "text", "text":
                "这是原生拒绝回读测试。通过 exec_command 正常请求 require_escalated 执行一次只读日期命令，"
                "写明这是模拟拒绝。收到拒绝后直接结束。"}]})["turn"]["id"]
            requests = []
            receive = rpc.messages.get
            def decline(timeout):
                message = receive(timeout=timeout)
                if message and message.get("method") == "item/commandExecution/requestApproval" and "id" in message:
                    params = message["params"]
                    self.assertEqual((params["threadId"], params["turnId"]), (owner, turn))
                    requests.append({k: params[k] for k in ("threadId", "turnId", "itemId")})
                    # The native request is still outstanding on this connection.
                    self.assertIsNone(worker.native_decision(requests[-1], "commandExecution"))
                    rpc.write({"id": message["id"], "result": {"decision": "decline"}})
                    return {}
                return message
            with patch.object(rpc.messages, "get", decline):
                self.assertEqual(rpc.wait(owner, turn), "completed")
            self.assertEqual(len(requests), 1)
        seen = []
        with worker.connect(root) as rpc, self.assertRaisesRegex(ValueError, "进程未启动"):
            worker.operation_completed(rpc, owner, {"reviewRequest": "item/commandExecution/requestApproval",
                                      "reviewIds": requests[0]}, observe_denial=seen.append)
        self.assertEqual(seen, requests)
        print(f"native pending -> declined={owner}/{turn}/{seen[0]['itemId']}")

    def test_first_dispatch_paginated_source_and_interrupted_owner_resume(self):
        job = fixture.WorkerTests()
        job.setUp()
        self.addCleanup(job.doCleanups)
        source_text = "仅授权此临时项目核验模拟派工、模拟交图和恢复回读，使用正常命令审批。本条请只回复收到。"
        with worker.connect(job.root) as rpc:
            project = rpc.call("project/create", {"name": "QA 临时授权与恢复验证", "idempotencyKey": str(uuid4()),
                                                  "roots": [{"path": str(job.root)}]})["project"]["id"]
            source = worker.open_worker(rpc, job.root, project, None)
            def say(text):
                turn = rpc.call("turn/start", {"threadId": source, "input": [{"type": "text", "text": text}]})["turn"]["id"]
                self.assertEqual(rpc.wait(source, turn), "completed")
                return turn
            proposal = say("请只回复“测试模拟交付”，不运行工具。")
            turn = say(source_text)
            say("此消息仅用于历史分页测试。请只回复收到。")
            rows = worker.history_items(rpc, source, {turn, proposal})
            user, = [i for i in rows[turn] if i["type"] == "userMessage"]
            proposed = next(i["text"] for i in rows[proposal] if i["type"] == "agentMessage"
                            and i.get("phase") == "final_answer")
            # Give the temporary project's historical dispatch a real durable owner.
            owner = worker.open_worker(rpc, job.root, project, None)
            setup_turn = rpc.call("turn/start", {"threadId": owner, "input": [{"type": "text", "text":
                "这是隔离测试项目的历史执行窗口。请只回复收到。"}]})["turn"]["id"]
            self.assertEqual(rpc.wait(owner, setup_turn), "completed")
        job.dispatch.update(authorizationThreadId=source, authorizationTurnId=turn,
                            authorizationUserItemId=user["id"], authorizationProposalTurnId=proposal,
                            projectName="QA 模拟派工")
        job.save()
        simulated = delivery_fixture.LocalQueue(job.assignment.runs, job.project, job.seed)
        job.queue.approval_work.side_effect = simulated.approval_work
        fixtures = Path(__file__).parent / "fixtures" / "legacy-dispatch" / "auto"
        for path in fixtures.glob("*/*.json"):
            row = worker.platform.read_record(path)
            run = job.seed if path.parent.name == "r" else path.parent.name
            row.update(projectId=job.project, runId=run)
            if "threadId" in row:
                row["threadId"] = owner
            for key in ("originalRecord", "priorApprovalBlock"):
                if key in row:
                    row[key] = row[key].replace("\\p\\", f"\\{job.project}\\")
            if run == job.seed and path.name == "dispatch.json":
                row.update(job.dispatch)
            worker.platform.write_record(job.folder.parent / run / path.name, row)
        job.task["items"][0].update(simulated.item)
        worker.platform.write_record(job.folder / "dispatch-inputs.json", {**job.dispatch, "task": job.task})
        runner = job.root / "mock_delivery.py"
        runner.write_text("import sys\n" + f"sys.path[:0] = {[str(Path(p).resolve()) for p in sys.path]!r}\n"
                          + "from test_native_dispatch_history import simulate_delivery\n"
                          + f"simulate_delivery({job.project!r}, {job.seed!r})\n", encoding="utf-8")
        command = (f'& "{sys.executable}" -B mock_delivery.py' if os.name == "nt" else
                   f"{shlex.quote(sys.executable)} -B mock_delivery.py")
        messages = []
        def synthetic_message(_assignment, _record, _task, _rules, text, _plan):
            self.assertIn(source_text, text)
            self.assertIn(proposed, text)
            messages.append(text)
            purpose = "模拟交图，完成后等待 45 秒再结束" if len(messages) == 1 else "只读回模拟平台已生效的主图并补记本地回执，完成后结束"
            return (f"仅在当前临时测试目录，用 exec_command 正常请求 require_escalated 执行一次 {command}。"
                    f"用途为{purpose}。脚本和模拟平台由测试夹具预置，不访问外部转绘平台。")
        with patch.object(worker, "HISTORY_PAGE_SIZE", 1), patch.object(worker, "dispatch_message", synthetic_message):
            with worker.connect(job.root) as rpc:
                wait = rpc.wait
                first_reviews = []
                next_event = rpc.next
                def collect_review(timeout):
                    event = next_event(timeout)
                    if event.get("method") == "item/autoApprovalReview/completed":
                        first_reviews.append(event["params"])
                    return event
                def interrupt(owner, active_turn):
                    deadline = time.monotonic() + 360
                    while not (job.root / "simulated-platform.json").is_file():
                        if (owner, active_turn) in rpc.completed or time.monotonic() >= deadline:
                            self.fail(f"模拟上传在中断前未生效，原生记录 {owner}/{active_turn}")
                        try:
                            rpc.next(.2)
                        except queue.Empty:
                            pass
                    while True:
                        try:
                            rpc.call("turn/interrupt", {"threadId": owner, "turnId": active_turn})
                            break
                        except RuntimeError as exc:
                            if "no active turn" not in str(exc) or time.monotonic() >= deadline:
                                raise
                            time.sleep(.2)
                    return wait(owner, active_turn)
                with patch.object(rpc, "next", collect_review), patch.object(rpc, "wait", interrupt), patch.object(rpc, "call", wraps=rpc.call) as first_calls:
                    first = worker.run_worker(job.queue, job.assignment, job.root, rpc)
                self.assertEqual(first["status"], "interrupted")
                self.assertEqual(first["threadId"], owner)
                self.assertEqual([c.args[0] for c in first_calls.call_args_list].count("thread/start"), 0)
                item_record = delivery_fixture.delivery.record_name("A")
                self.assertTrue((job.folder / "upload-pending" / item_record).is_file())
                self.assertFalse((job.folder / "upload-acks" / item_record).exists())
                upload_reviews = [e for e in first_reviews if (e["threadId"], e["turnId"], e["review"]["status"])
                                  == (first["threadId"], first["turnId"], "approved")]
                self.assertTrue(upload_reviews, first_reviews)
            job.task.update(status=2, done=1)
            job.task["items"][0]["done"] = True
            with worker.connect(job.root) as rpc:
                notifications = []
                receive = rpc.next
                def observe(timeout):
                    event = receive(timeout)
                    if event.get("method", "").startswith("item/autoApprovalReview/"):
                        notifications.append(event["params"])
                    return event
                with patch.object(rpc, "next", observe), patch.object(rpc, "call", wraps=rpc.call) as reconnect_calls:
                    resumed = worker.run_worker(job.queue, job.assignment, job.root, rpc)
                methods = [c.args[0] for c in reconnect_calls.call_args_list]
                self.assertEqual((methods.count("thread/resume"), methods.count("thread/start")), (1, 0))
                self.assertEqual((resumed["threadId"], resumed["status"]), (first["threadId"], "completed"))
                self.assertNotEqual(first["turnId"], resumed["turnId"])
                approvals = [p for p in notifications if p["threadId"] == resumed["threadId"]
                             and p["turnId"] == resumed["turnId"] and p["review"]["status"] == "approved"]
                self.assertEqual(len(approvals), 1, notifications)
                decision = approvals[0]
                self.assertTrue(any(p["reviewId"] == decision["reviewId"] and p["review"]["status"] == "inProgress"
                                    and p["targetItemId"] == decision["targetItemId"] for p in notifications))
                items = worker.history_items(rpc, resumed["threadId"], {resumed["turnId"]})[resumed["turnId"]]
                command = worker.history_item(items, resumed["threadId"], resumed["turnId"],
                                              decision["targetItemId"], ("commandExecution",))
                self.assertEqual((command["status"], command["exitCode"]), ("completed", 0))
        self.assertEqual(len(messages), 2)
        ack = worker.platform.read_record(job.folder / "upload-acks" / item_record)
        self.assertTrue(ack["recoveredFromReadback"])
        self.assertEqual(ack["sha256"], delivery_fixture.DIGEST)
        committed = worker.platform.read_record(job.root / "simulated-platform.json")
        self.assertEqual(committed["posts"], 1)
        self.assertEqual(committed["uploadedSha256"], ack["sha256"])
        verified = worker.platform.read_record(job.folder / "upload-verification.json")
        self.assertTrue(verified["complete"])
        report = {"project": job.project, "beforeThread": first["threadId"], "afterThread": resumed["threadId"],
                  "interruptedTurn": first["turnId"], "resumedTurn": resumed["turnId"], "resumeFrom": "upload-pending",
                  "newWindowsOnReconnect": methods.count("thread/start"), "receiptFile": item_record, "ack": ack,
                  "uploadedSha256": committed["uploadedSha256"],
                  "primarySha256": hashlib.sha256((job.root / "simulated-primary.png").read_bytes()).hexdigest(),
                  "primaryVerified": verified["complete"], "issues": verified["issues"],
                  "posts": worker.platform.read_record(job.root / "simulated-platform.json")["posts"],
                  "uploadReview": upload_reviews[0]["reviewId"]}
        print("native delivery evidence " + json.dumps(report, ensure_ascii=False))
        print(f"native source={source} authorization={turn}/{user['id']} "
              f"owner={first['threadId']} interrupted={first['turnId']} resumed={resumed['turnId']} "
              f"status={resumed['status']} newWindowsOnReconnect=0 approvedReview={decision['reviewId']} "
              f"resumeAt=upload-pending recoveredReceipt={ack['receipt']} sha256={ack['sha256']} posts=1")
