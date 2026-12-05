"""Opt-in desktop test: real durable chats and turns, in-memory platform, no platform I/O."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from scripts import repaint_worker as worker
import test_repaint_worker as fixture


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
        print(f"native declined={owner}/{turn}/{seen[0]['itemId']}")

    def test_first_dispatch_paginated_source_and_interrupted_owner_resume(self):
        job = fixture.WorkerTests()
        job.setUp()
        self.addCleanup(job.doCleanups)
        source_text = "仅授权此临时项目核验模拟派工和恢复。请只回复收到，不运行工具。"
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
        job.dispatch.update(authorizationThreadId=source, authorizationTurnId=turn,
                            authorizationUserItemId=user["id"], authorizationProposalTurnId=proposal,
                            projectName="QA 模拟派工")
        job.save()
        messages = []
        def synthetic_message(_assignment, _record, _task, _rules, text, _plan):
            self.assertIn(source_text, text)
            self.assertIn(proposed, text)
            messages.append(text)
            if len(messages) == 1:
                return "本机中断测试。请等待 30 秒，再回复收到。只允许等待，不读写文件或访问网络。"
            return "仅用于本机回归测试。请只回复收到，不使用工具。"
        with patch.object(worker, "HISTORY_PAGE_SIZE", 1), patch.object(worker, "dispatch_message", synthetic_message):
            with worker.connect(job.root) as rpc:
                wait = rpc.wait
                def interrupt(owner, active_turn):
                    deadline = time.monotonic() + 30
                    while True:
                        try:
                            rpc.call("turn/interrupt", {"threadId": owner, "turnId": active_turn})
                            break
                        except RuntimeError as exc:
                            if "no active turn" not in str(exc) or time.monotonic() >= deadline:
                                raise
                            time.sleep(.2)
                    return wait(owner, active_turn)
                with patch.object(rpc, "wait", interrupt):
                    first = worker.run_worker(job.queue, job.assignment, job.root, rpc)
                self.assertEqual(first["status"], "interrupted")
            with worker.connect(job.root) as rpc:
                resumed = worker.run_worker(job.queue, job.assignment, job.root, rpc)
                self.assertEqual((resumed["threadId"], resumed["status"]), (first["threadId"], "completed"))
                self.assertNotEqual(first["turnId"], resumed["turnId"])
        self.assertEqual(len(messages), 2)
        print(f"native source={source} authorization={turn}/{user['id']} "
              f"owner={first['threadId']} interrupted={first['turnId']} resumed={resumed['turnId']}")
