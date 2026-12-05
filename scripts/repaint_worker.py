"""Run a reserved production assignment through Codex's reviewed app-server protocol."""
import argparse
import json
import os
from pathlib import Path
import queue as queues
import re
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing, contextmanager

if __package__:
    from . import repaint_pending, repaint_queue as platform
    from .repaint_assignment import Assignment, authorization_ids, checked_id
    from .repaint_delivery import check_scope_items
else:
    import repaint_pending
    import repaint_queue as platform
    from repaint_assignment import Assignment, authorization_ids, checked_id
    from repaint_delivery import check_scope_items


MODEL = "gpt-6.2-astra"
REVIEWER = "auto_review"
ROUTE = "codex-app-server"
DESKTOP_RECEIPT_GRACE = 120
HISTORY_PAGE_SIZE = 10


class ActiveWriterConflict(RuntimeError):
    pass


class AppServer:
    """A single stdio connection owns the turn. Never answer approval requests here."""

    def __init__(self, process):
        self.process = process
        self.messages = queues.Queue()
        self.seq = 0
        self.completed = {}
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        try:
            for line in self.process.stdout:
                message = json.loads(line)
                # Generated output and tool deltas can be large and are already archived by Codex.
                if "id" in message or message.get("method") in (
                        "turn/completed", "item/autoApprovalReview/started", "item/autoApprovalReview/completed"):
                    self.messages.put(message)
        finally:
            self.messages.put(None)

    def next(self, timeout):
        message = self.messages.get(timeout=timeout)
        if message is None:
            raise RuntimeError("Codex 连接已结束")
        if "method" in message and "id" in message:
            method = message["method"]
            if method in {"execCommandApproval", "applyPatchApproval", "item/commandExecution/requestApproval",
                          "item/permissions/requestApproval", "item/fileChange/requestApproval",
                          "mcpServer/elicitation/request"}:
                raise ReviewRequired(method, message.get("params") or {})
            self.write({"id": message["id"], "error": {"code": -32601,
                        "message": f"The unattended client does not implement {method}."}})
            return {}  # No answer or consent is attributed to the user.
        if message.get("method") == "turn/completed":
            turn = message["params"]["turn"]
            self.completed[(message["params"]["threadId"], turn["id"])] = turn["status"]
        return message

    def write(self, message):
        self.process.stdin.write(json.dumps(message, ensure_ascii=True) + "\n")
        self.process.stdin.flush()

    def call(self, method, params):
        self.seq += 1
        self.write({"id": self.seq, "method": method, "params": params})
        while True:
            event = self.next(60)
            if event.get("id") == self.seq:
                if "error" in event:
                    reason = event["error"].get("message")
                    if method == "thread/resume" and reason == f"thread {params['threadId']} already has an active writer":
                        raise ActiveWriterConflict(reason)
                    raise RuntimeError(f"{method}: {reason}")
                return event["result"]

    def wait(self, thread_id, turn_id):
        while (thread_id, turn_id) not in self.completed:
            try:
                self.next(60)
            except queues.Empty:
                continue  # A render or a model turn may be quiet for several minutes.
        return self.completed.pop((thread_id, turn_id))


class ReviewRequired(RuntimeError):
    def __init__(self, method, params=None):
        super().__init__(method)
        self.ids = {k: v for k, v in (params or {}).items()
                    if k in ("threadId", "turnId", "itemId", "approvalId", "kind") and isinstance(v, str)}


def history_items(rpc, thread, turn_ids):
    """Read full, server-attributed items for the requested turns in a single pass."""
    found, seen = {}, set()
    cursor = None
    while True:
        page = rpc.call("thread/turns/list", {"threadId": thread, "itemsView": "full",
                        "cursor": cursor, "limit": HISTORY_PAGE_SIZE, "sortDirection": "desc"})
        for turn in page["data"]:
            key = turn["id"]
            if key in turn_ids:
                if key in found or turn.get("itemsView") != "full" or not isinstance(turn.get("items"), list):
                    raise ValueError(f"对话 {thread} 的 turn {key} 缺少唯一完整的原生消息记录")
                found[key] = turn["items"]
        if found.keys() == turn_ids:
            return found
        cursor = page.get("nextCursor")
        if not cursor:
            raise ValueError(f"对话 {thread} 缺少 turn {', '.join(sorted(turn_ids - found.keys()))}")
        if cursor in seen:
            raise ValueError(f"对话 {thread} 的历史分页游标重复，未核实所引用的 turn")
        seen.add(cursor)


def history_item(items, thread, turn, item_id, types):
    matches = [i for i in items if i.get("id") == item_id]
    if len(matches) != 1 or matches[0].get("type") not in types:
        raise ValueError(f"对话 {thread} 的 turn {turn} 缺少指定作者或类型的唯一 {','.join(types)} item {item_id}")
    return matches[0]


def native_decision(ids, item_type):
    """Read Codex's own approval submissions. Never use stdout, model text or a business journal."""
    thread, turn, target = (ids[k] for k in ("threadId", "turnId", "itemId"))
    operation, event = ("exec_approval", "ExecApproval") if item_type == "commandExecution" else ("patch_approval", "PatchApproval")
    pattern = re.compile(
        rf"session_loop\{{thread_id={re.escape(thread)}\}}: Submission thread_id={re.escape(thread)}"
        rf' submission_id=[\w-]+ operation="{operation}"'
        r'(?: (?:parent_turn_id|root_turn_id)=(?:None|Some\("[\w-]+"\)))*'
        rf' op={event} \{{ id: "{re.escape(target)}", turn_id: Some\("{re.escape(turn)}"\), decision: ([a-z_]+) \}}')
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    outcomes = set()
    for path in home.glob("logs_*.sqlite"):
        if not re.fullmatch(r"logs_\d+\.sqlite", path.name):
            continue
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                rows = db.execute("SELECT feedback_log_body FROM logs WHERE thread_id=? AND target=? "
                                  "AND feedback_log_body LIKE ?", (thread, "codex_core::session::handlers",
                                                                 f'%operation="{operation}"%'))
                for (body,) in rows:
                    match = pattern.fullmatch(body or "")
                    if match:
                        outcomes.add(match[1])
        except sqlite3.Error as exc:
            raise ValueError(f"无法核对 Codex 原生审批日志 {path.name}，对话 {thread}，turn {turn}，"
                             f"item {target}：{exc}") from exc
    if len(outcomes) > 1:
        raise ValueError(f"Codex 原生审批决定冲突，对话 {thread}，turn {turn}，item {target}")
    return next(iter(outcomes), None)


def operation_completed(rpc, owner, previous, decisions=(), *, observe_denial=None):
    ids = previous.get("reviewIds") or {}
    missing = [field for field in ("threadId", "turnId", "itemId") if not ids.get(field)]
    if missing or not owner or ids["threadId"] != owner:
        raise ValueError("原生审批待处理，缺少或不符：" + ", ".join(missing or ["绑定窗口 threadId"]))
    turn = ids["turnId"]
    request = previous.get("reviewRequest")
    types = {"item/commandExecution/requestApproval": "commandExecution", "execCommandApproval": "commandExecution",
             "item/fileChange/requestApproval": "fileChange", "applyPatchApproval": "fileChange"}
    if request not in types or ids.get("approvalId") or ids.get("kind") not in (None, "command", "humanCommand"):
        raise ValueError(f"原生审批待处理，缺少 {request} 的独立决定 {ids.get('approvalId') or ids['itemId']}，"
                         f"对话 {owner}，turn {turn}")
    records = history_items(rpc, owner, {turn})
    item_id = ids["itemId"]
    item = (history_item(records[turn], owner, turn, item_id, (types[request],))
            if any(i.get("id") == item_id for i in records[turn]) else {})
    decision = native_decision(ids, types[request])
    declined = item.get("status") == "declined"
    if ((declined and decision and decision != "denied")
            or (decision == "denied" or declined) and type(item.get("exitCode")) is int):
        raise ValueError(f"原生审批和命令执行记录冲突，对话 {owner}，turn {turn}，item {item_id}")
    if types[request] == "commandExecution" and (declined or decision == "denied"):
        if any(platform.repaint_approval.source_id(d) == (owner, ids["turnId"], ids["itemId"])
               for d in decisions):
            return True  # Only the runtime request is terminal. The refusal still applies.
        if observe_denial:
            observe_denial({k: ids[k] for k in ("threadId", "turnId", "itemId")})
        raise ValueError("Codex 命令审批拒绝，进程未启动，缺少对应原决定的范围记录")
    if decision in ("approved", "approved_for_session"):
        return True  # Only the referenced callback is resolved. Subsequent operations require their own review.
    if declined or decision == "denied":
        raise ValueError(f"原生审批已拒绝 {request}，对话 {owner}，turn {turn}，item {item_id}")
    raise ValueError(f"原生审批待处理，缺少可核实的 {request} 终态决定，对话 {owner}，turn {turn}，item {item_id}"
                     f"（决定 {decision or '未找到'}，操作 {item.get('status', '未找到')}）")


@contextmanager
def connect(cwd, *, env=None):
    executable = os.environ.get("CODEX_APP_RUNTIME_CLI_PATH") or "codex"
    child_env = dict(os.environ if env is None else env)
    for key in ("CODEX_THREAD_ID", "CODEX_SESSION_ID", "CODEX_TOOL_CALL_ID"):
        child_env.pop(key, None)
    proc = subprocess.Popen([executable, "app-server", "--stdio", "--strict-config"], cwd=cwd, env=child_env,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            encoding="utf-8", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        rpc = AppServer(proc)
        rpc.call("initialize", {"clientInfo": {"name": "repaint-dispatch", "version": "1"},
                                "capabilities": {"experimentalApi": True}})
        rpc.write({"method": "initialized"})
        yield rpc
    finally:
        try:
            proc.stdin.close()
        except BrokenPipeError:
            pass
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.terminate()
            proc.wait(timeout=10)
        proc.stdout.close()


def project_at(rpc, root):
    cursor = None
    matches = []
    while True:
        page = rpc.call("project/list", {"cursor": cursor})
        matches.extend(p["id"] for p in page["data"] if any(
            Path(r["path"]).exists() and root.samefile(r["path"]) for r in p["roots"]))
        cursor = page.get("nextCursor")
        if not cursor:
            break
    if len(matches) != 1:
        raise ValueError("无法唯一定位 Codex 中已登记的转绘工作区")
    return matches[0]


def original_message(rpc, record):
    ids = authorization_ids(record)
    thread, turn = ids["authorizationThreadId"], ids["authorizationTurnId"]
    item, proposal = ids["authorizationUserItemId"], ids.get("authorizationProposalTurnId")
    turns = history_items(rpc, thread, {turn, proposal} if proposal else {turn})
    value = history_item(turns[turn], thread, turn, item, ("userMessage",))
    source = "\n".join(c["text"] for c in value["content"] if c["type"] == "text").strip()
    if not source:
        raise ValueError(f"对话 {thread} 的 turn {turn} 用户消息 {item} 缺少原始文本")
    if not proposal:
        return source
    text = [msg["text"] for msg in turns[proposal] if msg.get("type") == "agentMessage"
            and msg.get("phase") in (None, "final_answer") and (msg.get("text") or "").strip()]
    if not text:
        raise ValueError(f"对话 {thread} 的提议 turn {proposal} 缺少执行窗口的最终回复原文")
    return source + "\n\n上述用户回复所引用的提议原文：\n" + "\n".join(text)


def transferred_authorization(rpc, batch):
    pointer = {"authorizationThreadId": batch["threadId"], "authorizationTurnId": batch["turnId"],
               "authorizationUserItemId": batch["userMessageId"]}
    result = {"projectId": batch["projectId"], "seedRunId": batch["runId"], "batchReviewSource": batch}
    try:
        result["sourceText"] = original_message(rpc, pointer)
    except RuntimeError as exc:
        if "thread/items/read" not in str(exc) or "not supported" not in str(exc):
            raise
        # Desktop-managed stores can expose this item only through the native read_thread tool.
        result["desktopReadRequired"] = True
        result["instruction"] = "用桌面 read_thread 按 batchReviewSource 核对指定的用户消息原文。"
    return result


def open_worker(rpc, root, project_id, owner, *, bind_new=None):
    options = {"cwd": str(root), "model": MODEL, "approvalsReviewer": REVIEWER,
               "config": {"model_reasoning_effort": "high"}}
    if owner:
        settings = rpc.call("thread/resume", {**options, "threadId": owner, "excludeTurns": True})
    else:
        settings = rpc.call("thread/start", {**options, "projectId": project_id, "ephemeral": False})
    thread = settings["thread"]
    thread_id = checked_id(thread["id"])
    if (not root.samefile(settings["cwd"]) or thread.get("projectId") != project_id
            or (owner and thread_id != owner)):
        raise ValueError("执行窗口归属与当前工作区不符")
    if not owner and bind_new:
        bind_new(thread_id)
    if (settings.get("approvalsReviewer") != REVIEWER or settings.get("reasoningEffort") != "high"
            or settings.get("model") != MODEL or settings.get("approvalPolicy") in (None, "never")):
        raise ValueError("执行窗口实际返回的审批或模型与派工不符")
    return thread_id


def owners_for(assignment):
    owners = set()
    for path in assignment.folder.parent.glob("*/dispatch.json"):
        r = platform.read_record(path)
        if ((r.get("environment"), r.get("projectId"), r.get("runId")) !=
                ("prod", assignment.project, path.parent.name) or r.get("clientThreadId") and not r.get("threadId")):
            raise ValueError("已有派单记录需要核对归属")
        if r.get("threadId"):
            if r.get("workerTransport") != ROUTE:
                raise ValueError("该剧已有桌面执行窗口，继续使用原窗口")
            owners.add(checked_id(r["threadId"]))
    if len(owners) > 1:
        raise ValueError("同一项目存在多个执行窗口")
    owner = next(iter(owners), None)
    if owner:
        test_runs = assignment.runs.parent / platform.settings["test"]["runs_directory"]
        for directory in (assignment.runs, test_runs):
            for path in directory.glob("*/auto/*/dispatch.json"):
                if path.parent.parent == assignment.folder.parent:
                    continue
                try:
                    other = platform.read_record(path)
                except (OSError, ValueError):
                    continue
                if other.get("threadId") == owner:
                    raise ValueError("执行窗口也绑定到了其他项目或环境，请核对原始绑定")
    return owner


def dispatch_message(assignment, record, task, rules, source, pending_plan=None, *, claim_protocol=False, look_version=1,
                     group_market_review=False, individual_market_review=False, scene_scoped_costume=False,
                     readable_text_review=False):
    project, seed = assignment.project, assignment.seed
    run = task["runId"]
    name = record.get("projectName") or project
    cli = r".\.venv\Scripts\python.exe -X utf8 -B scripts\repaint_queue.py --env prod"
    provenance = (f"对话 {record['authorizationThreadId']}，turn {record['authorizationTurnId']}，"
                  f"用户消息 {record['authorizationUserItemId']}")
    if record.get("authorizationProposalTurnId"):
        provenance += f"，所引用的提议 {record['authorizationProposalTurnId']}"
    parts = [
        f"本窗口负责正式服《{name}》。项目 {project}，原始派单 {seed}，平台当前返回的轮次 {run}。",
        f"本次业务授权出处为{provenance}。队列长期授权与同一消息中点名的单项目事项各按原文范围核对。"
        "后续暂停、撤销、范围限制及系统审批决定以原始记录为准。",
        "读取当前工作区 SKILL.md、references/schedule.md 和 references/platform.md。"
        f"第一条队列命令为 {cli} assigned-task {project} {seed}。"
        f"后续队列命令统一以 {cli} --assigned-run {seed} 开头，用平台回读的生效轮次核对成员、范围、原图及主图版本。",
        "按 assigned-task 返回的 artworkVersion 续跑。版本 2 的人形组由本窗口完成选角和服饰预检，"
        "用 group-prompt --json 取得本次提示词，出图后立即 record-generation，按本张 PNG 记录服饰观察再验收。",
        f"本次派单记录位于 {assignment.folder}。核对原始及生效轮次已登记的范围与排除项。"
        "先看原图、描述和需要的分集邻镜，完成本地归组、关联写回与逐成员回读，取得生效轮次后再开工。"
        "在原窗口持锁，按已核验的组转绘。验收通过即归档，按本组真实代表和 PNG 摘要申请回传，"
        "核对回执和生效主图后再计为完成。续跑时接着已有验收、待发送清单和未决回执处理。",
        "对资料冲突自行复查候选帧、邻镜和同人定脸，记下时间点和判断依据。"
        "续跑先用 resume-uploads 核对已交回执和成员主图，再交缺项。命令审批被拒且进程未启动时，"
        "按 schedule.md 的 record-denial 登记实际决定出处、范围和摘要。独立组按原授权发起自己的正常审批。",
    ]
    if readable_text_review:
        parts.append("本轮启用 readableTextReview。道具与场景的初稿和重绘按原始 textTargetLanguage 翻译所有剧情文字，"
                     "按 schedule.md「道具与场景的可读文字」用 --text-review 出提示词并登记生成编号。"
                     "放大最终 PNG，逐处抄录核对后用 --text-review 验收，文字不符则重绘。")
    if individual_market_review:
        parts.append("本轮启用 individualMarketReview。按 schedule.md「单人角色的目标市场造型」，首次选脸、每套的初稿和重绘、"
                     "实际 PNG 验收均核对派单目标国家和本场年代。核对服饰品类、必留衣件与剧情用途，同人换装沿用已验收正脸。")
    if scene_scoped_costume:
        parts.append("按原始派单的 sceneScopedCostume，仅用本场 outfit 描述要画的衣件、配饰与结构。"
                     "从原帧改款时，visibleDifference 摘录本次 outfit 中可见的改款细节。"
                     "原帧对照、其他场次与退回记录仅供核查。换装参考图只用于定脸，逐视图检查衣件。")
    if group_market_review:
        parts.append("本轮启用 groupMarketReview。按 schedule.md「群像的目标市场造型」处理标记的 auto 群像。"
                     "初稿与重绘按目标市场同年代设计选角、妆发和穿搭，逐项说明必留依据；"
                     "附已定脸参考，验收实际 PNG 的选角、妆发、服装及同人连续性。")
    if look_version == 2:
        parts.append("核实全剧单人角色与跨集别名后，先用 group-inputs 查看 confirmedFaceSources。"
                     "先用本剧平台已确认的同人主图定脸，按 group-prompt 返回的实际参考图制作。"
                     "验收时打开参考图与新 PNG 对照并填写 sourceSha256、personId 和可见的一致点。")
        parts.append("按本轮 lookReviewVersion=2 制图并验收。初稿和重绘都按组核对剧情限定的服饰品类、"
                     "衣件必留色和可调整配色。群像从原帧、邻镜或剧情核对同框人数，能确定时在服饰预检登记 "
                     "expectedPeopleCount 与 peopleCountEvidence。打开本稿 PNG 数人，每人只出现一次，"
                     "以 groupVisual.peopleCount 记录实数。不符自行重绘，验收后按派单回传并核对各成员主图。")
    if pending_plan:
        parts.insert(3, f'继续本窗口未完成的改组。核对原始授权与 assigned-task 后执行 '
                     f'{cli} --assigned-run {seed} prepare-links {project} "{pending_plan}" --repaint。'
                     '用已存方案对账，平台当前返回的轮次仅供比对。收到 verified=true 后，'
                     '按返回的 dispatch.runId 继续开工、制图、回传及回读。')
    if claim_protocol and task["status"] in (1, 4):
        if run == seed:
            parts.insert(3, f"核对授权后，首个正式服操作是 {cli} --assigned-run {seed} claim {project} {seed}。"
                            "凭原请求号恢复断线领取，确认 owned=true、status=4 后才取原帧并开始归组。")
        else:
            parts.insert(3, "本轮已经领取并发生改组。用原始派单及本机领取凭证核对生效轮次；"
                            "未决改组先按已有方案对账。确认关联清单后持证开工。")
    if rules:
        parts.append("本项目适用的专项要求\n" + "\n".join(rule["instruction"] for rule in rules))
    if task["status"] == 3:
        parts.append(f"恢复原窗口。先用本轮 start {project} {run} --no-deliver 回读归属，再用 resume-uploads 核对在途回执。"
                     "按平台 done、上传回执及主图核对已交代表，仅对剩余项按摘要交付。")
    if task["status"] == 2:
        parts.append("平台已结轮。本次仅核对未决回执、成员及生效主图，完成本地收尾。")
    parts.extend([f"独立回读原文可运行 .\\.venv\\Scripts\\python.exe -X utf8 -B scripts\\repaint_worker.py "
                  f"{project} {seed} --read-authorization", "派工引用的原文\n" + source])
    return "\n\n".join(parts)


def checked_resume_plan(queue, assignment, task, original, confirmed, bound_owner):
    pending = platform.artwork.unfinished_regroup(queue, assignment.project)
    if pending is None:
        assignment.check_task(task, original, claim_protocol=queue.claim_protocol)
        return None

    project, seed = assignment.project, assignment.seed
    provenance = (pending.get("environment"), pending.get("projectId"), pending.get("seed"), pending.get("runId"))
    if not bound_owner or provenance != ("prod", project, seed, confirmed) or pending.get("repaint") is not True:
        raise ValueError("未决改组与原执行窗口或派单不符")
    path = assignment.folder / "pending-link-plan.json"
    if Path(pending["planPath"]).resolve() != path.resolve():
        raise ValueError("未决改组的方案路径与原始派单不符")
    plan = platform.read_record(path)
    groups = [tuple(ids) for ids in repaint_pending.plan_groups(plan, project, "prod")]
    if (plan.get("runId") != seed or plan.get("afterRunId") or
            pending.get("key") != platform.artwork.digest_record(["prod", project, seed, sorted(groups)])
            or set(pending.get("snapshots", {})) != original.keys()
            or {a for ids in groups for a in ids} != original.keys()):
        raise ValueError("未决改组方案与派单快照不一致")
    if task["runId"] != confirmed:
        # Only the original prepare-links command can reconcile the POST receipt.
        if pending.get("detach") and queue.claim_protocol:
            repaint_pending.check_detached_successor(task, pending["detach"])
        else:
            repaint_pending.check_pending_successor(task, pending, groups)
    else:
        repaint_pending.dispatch_items(task)
    assignment.check_members(task, original)
    for run in {seed, confirmed, task["runId"]}:
        check_scope_items(assignment.folder.parent / run, project, run, task["items"])
    return path


def desktop_resume(assignment, record, owner, last, effective, text):
    """Offer the validated dispatch to the existing writer. The scheduler owns the desktop tool."""
    if (not owner or (record.get("threadId"), record.get("hostId")) != (owner, "local")
            or not (record.get("workerTransport") == ROUTE or platform.repaint_handoff.transfer_info(record))
            or len(last) != 1
            or last[0].get("status") not in ("interrupted", "failed", "completed")):
        raise ValueError("原窗口绑定或上一轮状态不足以接续")
    review = platform.repaint_approval.window_review(owner)
    if review.get("reviewer") != REVIEWER or review.get("approvalPolicy") in (None, "never"):
        raise ValueError("原窗口的实际审批设置不满足本次桌面续跑要求")
    after = checked_id(last[0]["id"])
    key = platform.artwork.digest_record([assignment.project, assignment.seed, effective, owner, after,
                                          record["reservationId"], text])
    path = assignment.folder / "worker-turn.json"
    prior = platform.read_record(path) if path.is_file() else {}
    now = time.time()
    if prior.get("resumeKey") == key and (prior.get("status") == "desktop-resumed"
            or now < prior["offeredAt"] + DESKTOP_RECEIPT_GRACE):
        return {"status": "check-desktop-resume", "threadId": owner, "afterTurnId": after, "resumeKey": key}
    marker = f"转绘续跑编号 {key}"
    command = rf".\.venv\Scripts\python.exe -X utf8 -B scripts\repaint_worker.py {assignment.project} {assignment.seed} --accept-desktop-resume {key}"
    prompt = f"{marker}\n先执行 {command}。仅在返回 accepted=true 时继续下列原派工。\n\n{text}"
    state = {"status": "resume-in-desktop", "projectId": assignment.project, "runId": assignment.seed,
             "effectiveRunId": effective, "threadId": owner, "afterTurnId": after, "resumeKey": key,
             "reservationId": record["reservationId"], "promptSha256": platform.artwork.digest_record(prompt),
             "offeredAt": now, "approvalsReviewer": REVIEWER}
    platform.write_record(path, state)
    return {**state, "hostId": "local", "model": MODEL, "thinking": "high", "prompt": prompt}


def desktop_turn_message(owner, scheduler, sessions=None):
    """Read the native delegation delivered to the latest turn, including its actual sender."""
    if sessions is None:
        sessions = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
    paths = list(sessions.glob(f"*/*/*/rollout-*-{checked_id(owner)}.jsonl"))
    if len(paths) != 1:
        raise ValueError("无法唯一定位原窗口的执行记录")
    turn, message = None, None
    with paths[0].open("rb") as stream:
        for line in stream:
            if b'"event_msg"' not in line[:190]:
                continue
            start = b'"task_started"' in line[:240]
            if not start and b'"FunctionCallOutput"' not in line[:600]:
                continue
            try:
                event = json.loads(line)["payload"]
            except (ValueError, KeyError):
                continue  # A live writer may have only appended part of the last line.
            if event["type"] == "task_started":
                turn, message = event["turn_id"], None
                continue
            item = event.get("item") or {}
            if ((event.get("type"), event.get("thread_id"), event.get("turn_id"), item.get("type"),
                 item.get("namespace"), item.get("name")) !=
                    ("item_completed", owner, turn, "FunctionCallOutput", "codex_app", "send_message_to_thread")):
                continue
            envelope = item.get("output")
            if not isinstance(envelope, str):
                continue
            # The desktop currently includes literal prompt text inside the envelope.
            prefix = f"<codex_delegation>\n  <source_thread_id>{scheduler}</source_thread_id>\n  <input>"
            suffix = "</input>\n</codex_delegation>"
            if envelope.startswith(prefix) and envelope.endswith(suffix):
                message = envelope[len(prefix):-len(suffix)]
    return turn, message


def accept_desktop_resume(assignment, key, *, sessions=None, queue=None):
    record = assignment.check_owner()
    path = assignment.folder / "worker-turn.json"
    state = platform.read_record(path)
    owner = record["threadId"]
    if (not (record.get("workerTransport") == ROUTE or platform.repaint_handoff.transfer_info(record))
            or record.get("slotReserved") is not True
            or record.get("hostId") != "local" or not record.get("reservationId")
            or record.get("hold")
            or (state.get("threadId"), state.get("projectId"), state.get("runId"), state.get("resumeKey"),
                state.get("reservationId")) != (owner, assignment.project, assignment.seed, key, record["reservationId"])):
        raise ValueError("桌面续跑请求与当前预留及原窗口不符")
    if state["status"] not in ("resume-in-desktop", "desktop-resumed"):
        raise ValueError("本次派单没有待接收的桌面续跑请求")
    for run in {assignment.seed, assignment.current_run(), checked_id(state["effectiveRunId"])}:
        directory = assignment.folder.parent / run
        if any(
                p.is_file() and platform.read_record(p).get("hold")
                for p in (directory / "scope.json", directory / "dispatch.json")):
            raise ValueError("本次派单已暂停")
    records = platform.repaint_approval.decisions(assignment.folder.parent, "prod", assignment.project)
    if records:
        if queue is None:
            queue = platform.Queue(platform.configuration("prod"))
        task = queue.detail(assignment.project)
        if task.get("runId") != state["effectiveRunId"]:
            raise ValueError("桌面续跑预留的生效轮次已变")
        hold = queue.approval_work(assignment.project, task, records).get("hold")
        if hold:
            raise platform.repaint_approval.LocalHold(hold)
    review = platform.repaint_approval.window_review(owner)
    if review.get("reviewer") != REVIEWER or review.get("approvalPolicy") in (None, "never"):
        raise ValueError("当前桌面执行轮次的审批设置未核实")
    turn, message = desktop_turn_message(owner, checked_id(record["schedulerThreadId"]), sessions)
    if not turn or turn == state["afterTurnId"]:
        raise ValueError("原窗口尚未读到新的续跑消息")
    checked_id(turn)
    if state["status"] == "desktop-resumed":
        replay = turn == state["turnId"]
        return {"accepted": replay, "reason": "already-accepted", "turnId": state["turnId"]}
    if not message or platform.artwork.digest_record(message) != state["promptSha256"]:
        raise ValueError("当前执行轮次与续跑消息不匹配")
    platform.write_record(path, {**state, "status": "desktop-resumed", "turnId": turn})
    return {"accepted": True, "threadId": owner, "turnId": turn}


def run_worker(queue, assignment, root, rpc):
    project, seed, folder = assignment.project, assignment.seed, assignment.folder
    path = folder / "dispatch.json"
    record = platform.read_record(path)
    transfer = platform.repaint_handoff.transfer_info(record)
    if transfer:
        if os.environ.get("CODEX_THREAD_ID") != record["schedulerThreadId"]:
            raise ValueError("仅本轮登记调度窗口可路由交接批次")
        batch = platform.repaint_handoff.load_batch(folder, record)
        task = queue.detail(project)
        platform.repaint_handoff.validate_groups(batch, task, folder)
        route = {"threadId": transfer["to"], "hostId": "local", "batchId": transfer["batchId"],
                 "projectId": project, "runId": seed}
        hold = platform.repaint_approval.admin_hold(folder, "prod", project, seed)
        if hold:
            return {**route, "status": hold["reason"]}
        refusal = platform.repaint_handoff.command_refusal(folder, record)
        if refusal and task.get("status") != 2:
            return {**route, "status": "awaiting-admin-review", "batchReview": refusal}
        if (record.get("hold") or platform.artwork.drawing_paused(queue, project)
                or (folder / "scope.json").exists() and platform.read_record(folder / "scope.json").get("hold")):
            return {**route, "status": "project-paused"}
        if record.get("slotReserved") is not True or not record.get("reservationId"):
            raise ValueError("需要当前调度窗口对本轮的有效预留")
        cli = rf".\.venv\Scripts\python.exe -X utf8 -B scripts\repaint_queue.py --env prod --assigned-run {seed}"
        images = " ".join(f"--image {g['assetId']}={g['sha256']}" for g in batch["groups"])
        last = rpc.call("thread/turns/list", {"threadId": transfer["to"], "limit": 1, "sortDirection": "desc"})["data"]
        if any(turn["status"] == "inProgress" for turn in last):
            return {**route, "status": "active"}
        prompt = (f"接续本轮复审批次 {transfer['batchId']}。先用 assigned-task {project} {seed} "
                  "读取本轮 projectInstructions，包括交付后的收尾要求。核验正式复审决定和范围。"
                  f"核实本轮独立验收归档，状态 1 时执行 {cli} start {project} {seed} --no-deliver。"
                  f"通过系统审批执行 {cli} deliver-groups {project} {seed} {images}。"
                  f"回读 {cli} verify-uploads {project} {seed}，逐成员核对实际主图与回执。")
        return {**route, **desktop_resume(assignment, record, transfer["to"], last, seed, prompt)}
    if (not os.environ.get("CODEX_THREAD_ID") or record.get("schedulerThreadId") != os.environ["CODEX_THREAD_ID"]
            or record.get("slotReserved") is not True or not record.get("reservationId")
            or record.get("hold")):
        raise ValueError("需要当前调度窗口对本轮的有效预留")
    owner = owners_for(assignment)
    captured = platform.read_record(folder / "dispatch-inputs.json")
    queue.claim_protocol = captured.get("claimBeforeGrouping") is True
    confirmed = assignment.current_run()
    detail = queue.request("/projects/" + project)
    task = detail.get("repaintTask") or {}
    if detail.get("projectId") != project or detail.get("repaintStatus") != task.get("status"):
        raise ValueError("平台项目详情与派单不符")
    work = folder.parent / checked_id(task.get("runId"))
    queue.check_start_owner(project, work.name)
    directories = {folder, folder.parent / confirmed, work}
    for directory in directories:
        for file in (directory / "scope.json", directory / "dispatch.json"):
            if file.exists() and platform.read_record(file).get("hold"):
                raise ValueError("该轮已暂停")
    if platform.artwork.drawing_paused(queue, project):
        raise ValueError("该项目已暂停")
    journal = folder / "worker-turn.json"
    previous = platform.read_record(journal) if journal.exists() else {}
    decisions = platform.repaint_approval.decisions(folder.parent, "prod", project)
    work_plan = queue.approval_work(project, task, decisions) if decisions or (work / "upload-pending").is_dir() else {}
    if work_plan.get("hold"):
        return {"status": "local-dispatch-hold", "threadId": owner, **work_plan}
    def observe_denial(source):
        # The native status confirms a refusal, but gives no authority to infer its scope.
        origin = checked_id(previous.get("effectiveRunId") or previous["runId"])
        platform.repaint_approval.record_denial(folder.parent / origin, "prod", project, origin, {
            "environment": "prod", "projectId": project, "runId": origin, "decisionScope": "unknown",
            "stage": "command-approval-denied", "processStarted": False, "decisionSource": source,
            "denialReason": platform.repaint_approval.UNKNOWN_DENIAL_REASON})

    if previous.get("reviewRequest"):
        operation_completed(rpc, owner, previous, decisions, observe_denial=observe_denial)
    if owner and platform.repaint_approval.window_review(owner).get("reviewer") == "user":
        raise ValueError("该窗口已有人工审核设置，保留该设置")
    seed_task = captured.get("task") or {}
    if ((captured.get("environment"), captured.get("projectId"), captured.get("runId")) != ("prod", project, seed)
            or (seed_task.get("runId"), seed_task.get("status"), seed_task.get("done")) != (seed, 1, 0)):
        raise ValueError("派单快照归属不符")
    original = platform.assigned_members(seed_task)
    bound_owner = owner is not None and record.get("threadId") == owner and record.get("hostId") in (None, "local")
    pending_plan = checked_resume_plan(queue, assignment, task, original, confirmed, bound_owner)
    readback_only = task["status"] == 2
    if readback_only and (not owner or not platform.awaiting_upload_check(work)):
        return {"status": "platform-complete", "threadId": owner}
    if not owner and (task["status"] != 1 or task.get("done") != 0 or task["runId"] != seed):
        raise ValueError("新执行窗口仅用于首次派发且零交付的正式轮次")
    if not readback_only and not any(eligible_item(directory=work, project=project, run=task["runId"], item=i)
               and eligible_item(directory=folder, project=project, run=seed, item=i) for i in task["items"]):
        return {"status": "no-eligible-items", "threadId": owner}
    source = original_message(rpc, record)
    context = platform.dispatch_context(assignment.runs, "prod", project, seed, task["runId"])
    text = dispatch_message(assignment, record, task, context["projectInstructions"], source, pending_plan,
                            claim_protocol=queue.claim_protocol, look_version=captured.get("lookReviewVersion", 1),
                            group_market_review=captured.get("groupMarketReview") is True,
                            individual_market_review=captured.get("individualMarketReview") is True,
                            scene_scoped_costume=captured.get("sceneScopedCostume") is True,
                            readable_text_review=captured.get("readableTextReview") is True)
    if record.get("continuityReviewPending"):
        held = {item["assetId"] for item in work_plan.get("heldUploads", [])}
        continuity = queue.continuity_work(project, task, record, held)
        if continuity:
            text += ("\n跨集定脸复核清单 " + json.dumps(continuity, ensure_ascii=False) +
                     "。continuityRedraw 是本轮可继续修正的未交项，原窗口自行对照已确认主图、重绘、验收并回传。"
                     "continuityAfterDelivery 已交付，留作结轮修图。身份错标项按各自证据复查。")
    if work_plan.get("heldUploads"):
        text += ("\n按逐项记录处理本轮暂缓原因，独立代表项按原授权申请正常命令审批。"
                 "保留原拒绝决定，上传结果不明先核对回执和全部成员主图。\n" +
                 json.dumps(work_plan, ensure_ascii=False))
    if owner:
        last = rpc.call("thread/turns/list", {"threadId": owner, "limit": 1, "sortDirection": "desc"})
        if any(t["status"] == "inProgress" for t in last["data"]):
            return {"status": "active", "threadId": owner}
    workspace = project_at(rpc, root)
    def bind_new(thread_id):
        record.update(threadId=thread_id, hostId="local", workerTransport=ROUTE)
        if record.get("status") not in ("blocked", "awaiting-admin-review"):
            record["status"] = "provisioning"
        platform.write_record(path, record)

    try:
        thread = open_worker(rpc, root, workspace, owner, bind_new=bind_new)
    except ActiveWriterConflict:
        return desktop_resume(assignment, record, owner, last["data"], task["runId"], text)
    record.update(threadId=thread, hostId="local", workerTransport=ROUTE)
    if record.get("status") not in ("blocked", "awaiting-admin-review"):
        record["status"] = "dispatched"
    platform.write_record(path, record)  # No model turn can begin before its owner is durably bound.
    if not owner:
        rpc.call("thread/name/set", {"threadId": thread, "name": "正式服｜" + (record.get("projectName") or project)})
    params = {"threadId": thread, "model": MODEL, "effort": "high", "approvalsReviewer": REVIEWER,
              "input": [{"type": "text", "text": text}]}
    state = {"threadId": thread, "runId": seed, "effectiveRunId": task["runId"], "approvalsReviewer": REVIEWER}
    try:
        turn = rpc.call("turn/start", params)["turn"]["id"]
        state.update(turnId=turn, status="running")
        platform.write_record(journal, state)
        state["status"] = rpc.wait(thread, turn)
    except ReviewRequired as exc:
        state.update(status="waiting-on-runtime", reviewRequest=str(exc), reviewIds=exc.ids)
        raise
    finally:
        platform.write_record(journal, state)
    return state


def eligible_item(directory, project, run, item):
    if item["done"] is not False:
        return False
    try:
        platform.check_scope(directory, project, run, item)
    except ValueError:
        return False
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project")
    parser.add_argument("seed")
    parser.add_argument("--read-authorization", action="store_true", help="原窗口只读核对派单引用的原始授权与提议")
    parser.add_argument("--accept-desktop-resume", metavar="KEY", help="原窗口登记本次桌面续跑消息")
    args = parser.parse_args()
    assignment = Assignment(platform.ROOT / platform.settings["prod"]["runs_directory"], args.project, args.seed)
    if not (assignment.folder / "dispatch.json").is_file():
        raise ValueError("缺少本轮调度预留")
    if args.read_authorization:
        record = assignment.check_owner()
        batch = platform.repaint_handoff.batch_review_source(assignment.folder, record)
        with connect(platform.ROOT) as rpc:
            if batch:
                return transferred_authorization(rpc, batch)
            return {"projectId": args.project, "seedRunId": args.seed, "sourceText": original_message(rpc, record)}
    with (assignment.folder.parent / "worker-turn.lock").open("a+b") as lease:
        try:
            platform.acquire(lease, wait=False)
        except BlockingIOError:
            return {"accepted": False, "reason": "active"} if args.accept_desktop_resume else {"status": "active"}
        if args.accept_desktop_resume:
            return accept_desktop_resume(assignment, args.accept_desktop_resume)
        with connect(platform.ROOT) as rpc:
            queue = platform.Queue(platform.configuration("prod"))
            if queue.base != platform.settings["prod"]["assigned_api_base"]:
                raise ValueError("调度读取的地址与正式服派单入口不符")
            return run_worker(queue, assignment, platform.ROOT, rpc)


if __name__ == "__main__":
    try:
        print(json.dumps(main(), ensure_ascii=False))
    except (ValueError, OSError, KeyError, RuntimeError, queues.Empty) as exc:
        sys.exit(str(exc) or type(exc).__name__)
