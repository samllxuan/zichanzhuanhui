"""Read the live repaint queue and deliver locally generated images to a specific run."""
import argparse
from contextlib import ExitStack, contextmanager
import io
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import quote, urlsplit

import requests

if __package__:
    from . import repaint_artwork as artwork
    from . import repaint_dispatch, repaint_pending
    from .repaint_settings import review_receipt_url, settings
    from .repaint_delivery import PlatformError, check_scope, reconcile, resume_uploads, verify_uploads
    from .repaint_cleanup import clean_cache, awaiting_upload_check, read_record
    from .repaint_lock import acquire
    from .repaint_video import review
    from .repaint_inputs import project_brief, render_prompt, select_source
    from .repaint_links import prepare_links, prepared_dispatch, queued_plan
else:
    import repaint_artwork as artwork
    import repaint_dispatch
    import repaint_pending
    from repaint_settings import review_receipt_url, settings
    from repaint_delivery import PlatformError, check_scope, reconcile, resume_uploads, verify_uploads
    from repaint_cleanup import clean_cache, awaiting_upload_check, read_record
    from repaint_lock import acquire
    from repaint_video import review
    from repaint_inputs import project_brief, render_prompt, select_source
    from repaint_links import prepare_links, prepared_dispatch, queued_plan

ROOT = Path(__file__).resolve().parents[1]
MAX_ACTIVE_PROJECTS = settings.getint("worker", "max_active_projects")


def notify_review(ticket, project, asset, variant):
    """A notification failure never changes the outcome of an asset upload."""
    try:
        response = requests.post(review_receipt_url(),
                                 headers={"Authorization":"Bearer "+ticket},
                                 json={"projectId":project,"assetId":asset,"variantId":variant},
                                 timeout=(3,8),allow_redirects=False)
        if response.status_code == 200 and response.json().get("verified") is True:
            return "verified"
    except (requests.RequestException,ValueError):
        pass
    return "pending-reconciliation"


@contextmanager
def project_slot():
    directory = ROOT / settings["worker"]["slot_directory"]
    directory.mkdir(parents=True, exist_ok=True)
    with ExitStack() as lease:
        # Serialize admission only. Existing workers can release their slots at any time.
        with (directory / "admission.lock").open("a") as gate:
            acquire(gate)
            occupied = set()
            for path in directory.glob("*.lock"):
                if path.stem.isdecimal():
                    with path.open("a+") as probe:
                        try:
                            acquire(probe, wait=False)
                        except BlockingIOError:
                            occupied.add(int(path.stem))
            # Slots outside the new limit still count until their original workers finish.
            available = len(occupied) < MAX_ACTIVE_PROJECTS
            if available:
                index = next(i for i in range(MAX_ACTIVE_PROJECTS) if i not in occupied)
                slot = lease.enter_context((directory / f"{index}.lock").open("a"))
                try:
                    acquire(slot, wait=False)
                except BlockingIOError:
                    available = False
        yield available


def configuration(environment="prod"):
    config_file = ROOT / settings[environment]["credentials_file"]
    values = {}
    for line in config_file.read_text(encoding="utf-8-sig").splitlines():
        if line.strip() and not line.lstrip().startswith("#") and "=" in line:
            name, value = line.split("=", 1)
            values[name.strip()] = value.strip().strip("\"'")
    if environment == "prod":
        values.update(os.environ)
    for name in ("REPAINT_API_BASE_URL", "REPAINT_API_KEY"):
        if not values.get(name, "").strip():
            raise ValueError(f"{config_file.name} 缺少 {name}")
    values["REPAINT_ENVIRONMENT"] = environment
    return values


class Queue:
    review_ticket = None

    def __init__(self, config):
        self.base = config["REPAINT_API_BASE_URL"].rstrip("/")
        if urlsplit(self.base).scheme != "https":
            raise ValueError("需要 HTTPS 平台地址")
        self.org = config["REPAINT_API_KEY"]
        self.environment = config.get("REPAINT_ENVIRONMENT", "prod")
        self.runs_dir = ROOT / settings[self.environment]["runs_directory"]
        self.operator = settings[self.environment]["operator"]

    def request(self, path, method="GET", *, content_type="image/png", **kwargs):
        headers = {"Authorization": f"Bearer {self.org}"}
        if method in {"PATCH", "POST", "DELETE"}:
            headers["X-Operator"] = quote(self.operator)
        if method == "POST":
            headers["Content-Type"] = content_type
        timeout = (12, 120)
        if method == "POST" and path.endswith("/candidates") and isinstance(kwargs.get("data"), bytes):
            payload = kwargs["data"]
            # urllib3 streams file bodies in blocks, using the connect timeout for socket writes.
            headers["Content-Length"] = str(len(payload))
            kwargs["data"] = io.BytesIO(payload)
            timeout = (120, 120)
        response = requests.request(method, self.base + path, headers=headers,
                                    allow_redirects=False, timeout=timeout, **kwargs)
        if not 200 <= response.status_code < 300:
            saved = False
            try:
                error = response.json()["error"]
                code = str(error.get("code", ""))
                if (error.get("details") or {}).get("candidateSaved"):
                    saved = True
                    code += " candidateSaved=true"
            except (ValueError, TypeError, KeyError, AttributeError):
                code = ""
            if response.status_code == 429:
                code += " Retry-After=" + response.headers.get("Retry-After", "unknown")
            raise PlatformError(f"HTTP {response.status_code} {code} {path}", response.status_code,
                                response.headers.get("Retry-After"), saved)
        return response.json()

    def pages(self, path, **filters):
        params = {"limit": 200, **filters}
        seen = set()
        while True:
            page = self.request(path, params=dict(params))
            yield from page["items"]
            cursor = page.get("nextCursor")
            if cursor is None:
                return
            if not cursor or cursor in seen:
                raise ValueError("无效或重复的分页游标")
            seen.add(cursor)
            params["cursor"] = cursor

    def assets(self, project, categories=("character", "scene", "prop"), *, primary_only=False, repaint_inputs=False):
        if not categories or not set(categories) <= {"character", "scene", "prop"}:
            raise ValueError("资产类型必须为 character、scene 或 prop")
        path = "/projects/" + quote(project, safe="") + "/assets"
        rows = {}
        for row in self.pages(path, types=",".join(categories)):
            if row["type"] not in categories:
                continue
            asset = row["assetId"]
            if asset in rows and rows[asset] != row:
                raise ValueError("分页期间资产资料发生变化，请重新读取")
            rows[asset] = row
        if repaint_inputs:
            selected, skipped = [], []
            for row in rows.values():
                url, reason = select_source(row)
                if reason:
                    skipped.append({"assetId": row["assetId"], "type": row["type"], "reason": reason})
                else:
                    selected.append({**row, "repaintInputUrl": url})
            return {"projectId": project, "total": len(selected), "items": selected, "skipped": skipped}
        if primary_only:
            rows = {key: row for key, row in rows.items()
                    if ((row.get("primaryImage") or {}).get("url") or "").strip()}
        return {"projectId": project, "total": len(rows), "items": list(rows.values())}

    def pending(self):
        pending, resume, prepare, drawing = [], [], [], []
        waiting, inventory, ready = [], [], []
        for row in self.pages("/projects"):
            project = row["projectId"]
            entry = {"projectId": project, "name": row.get("name")}
            task = None
            pending_links = artwork.unfinished_regroup(self, project)
            if pending_links and row["repaintStatus"] == 1:
                prepare.append({**entry, "planPath": pending_links["planPath"], "runId": pending_links["seed"],
                                "repaint": pending_links["repaint"]})
                continue
            if row["repaintStatus"] in (1, 3) and artwork.preparing_dispatch(self, project):
                task = self.detail(project)
                if task.get("status") != row["repaintStatus"]:
                    continue  # Project changed between list and detail. Recheck next poll.
                problem = artwork.dispatch_problem(self, project, task)
                if problem:
                    waiting.append({**entry, "runId": task["runId"], **problem})
                    continue
            if row["repaintStatus"] in (0, 2):
                plan = queued_plan(self, project, row["repaintStatus"])
                if plan:
                    prepare.append({**entry, **plan})
                elif (row["repaintStatus"] == 0 and artwork.preparing_dispatch(self, project)
                      and not artwork.drawing_paused(self, project)):
                    folder = artwork.artwork_folder(self, project).parent
                    if not (folder / "plan.json").is_file() and not (folder / "latest.json").is_file():
                        inventory.append(entry)
                    elif repaint_dispatch.requested(self, project):
                        ready.append(entry)
                work = artwork.pending_artwork(self, project)
                if work:
                    drawing.append({**entry, **work})
            if row["repaintStatus"] == 1:
                pending.append(entry)
            elif row["repaintStatus"] in (2, 3):
                # Only resume runs this installation actually started.
                folder = self.workdir(project)
                marked = [p.parent for p in folder.glob("*/started")]
                if row["repaintStatus"] == 2:
                    marked = [p for p in marked if awaiting_upload_check(p)]
                if marked:
                    task = task or self.detail(project)
                    run = task.get("runId")
                    if run and self.workdir(project, run) in marked:
                        if task.get("status") == 3:
                            resume.append({**entry, "runId": run})
                        elif task.get("status") == 2 and awaiting_upload_check(self.workdir(project, run)):
                            resume.append({**entry, "runId": run, "readbackOnly": True})
        result = {"scope": "platform", "pending": pending, "resume": resume}
        if inventory:
            result["prepareInventory"] = inventory
        if ready:
            result["prepareDispatch"] = ready
        if prepare:
            result["prepareLinks"] = prepare
        if drawing:
            result["prepareArtwork"] = drawing
        if waiting:
            result["waitingForLinks"] = waiting
        return result

    def workdir(self, project, run=None):
        for part in (project,) if run is None else (project, run):
            if not part or part in (".", "..") or Path(part).name != part:
                raise ValueError("无效的项目或轮次编号")
        folder = self.runs_dir / project / "auto"
        return folder if run is None else folder / run

    def assignment_problem(self, project, run):
        """Use the dispatch records for this environment, including earlier rounds."""
        current = self.workdir(project, run) / "dispatch.json"
        caller = os.environ.get("CODEX_THREAD_ID")
        owners = set()
        pending = False
        for path in self.runs_dir.glob("*/auto/*/dispatch.json"):
            record_project = path.parents[2].name
            try:
                record = json.loads(path.read_text(encoding="utf-8-sig"))
                if not isinstance(record, dict):
                    raise ValueError("invalid dispatch record")
            except (OSError, ValueError):
                if record_project == project:
                    return {"reason": "invalid-dispatch", "projectId": project}
                continue
            owner = record.get("threadId")
            if record_project == project:
                if (record.get("projectId", project) != project
                        or record.get("runId", path.parent.name) != path.parent.name
                        or (owner is not None and not isinstance(owner, str))):
                    return {"reason": "invalid-dispatch", "projectId": project}
                if owner:
                    owners.add(owner)
                elif path == current:
                    return {"reason": "dispatch-pending", "projectId": project}
                else:
                    pending = True
            elif caller and caller == owner:
                return {"reason": "thread-assigned-elsewhere", "assignedProjectId": record_project}
        if len(owners) > 1:
            return {"reason": "conflicting-dispatch", "projectId": project}
        if pending and not owners:
            return {"reason": "dispatch-pending", "projectId": project}
        if owners and caller not in owners:
            return {"reason": "wrong-thread", "projectId": project, "assignedThreadId": next(iter(owners))}
        return None

    def detail(self, project):
        detail = self.request("/projects/" + quote(project, safe=""))
        return detail["repaintTask"] or {}

    def dispatch_link_check(self, project, task):
        return prepared_dispatch(self, project, task, validate=artwork.require_dispatch)

    def check_artwork_upload(self, project, task, item, file, digest):
        artwork.check_artwork_upload(self, project, task, item, file, digest)

    def task_inputs(self, project, run):
        detail = self.request("/projects/" + quote(project, safe=""))
        task = detail.get("repaintTask") or {}
        if task.get("runId") != run:
            raise ValueError("本轮任务已变更，请重新取单")
        links = self.dispatch_link_check(project, task)
        conflicting = set(links["conflicting"]) if links else set()
        items, skipped = [], []
        has_artwork = (artwork.artwork_folder(self, project) / "approvals").is_dir()
        for item in task["items"]:
            if item["done"] is not False:
                continue
            if item["assetId"] in conflicting:
                skipped.append({"assetId": item["assetId"], "reason": "平台交付项覆盖了需要不同成图的资产"})
                continue
            if not (item.get("inputUrl") or "").strip():
                skipped.append({"assetId": item["assetId"], "reason": "缺少任务原图"})
                continue
            if has_artwork:
                item = {**item, **artwork.dispatch_artwork(self, project, detail, item)}
            items.append(item)
        result = {"projectId": project, "runId": run, "status": task["status"], "projectBrief": project_brief(detail),
                  "total": len(items), "items": items, "skipped": skipped}
        if links:
            result["linkCheck"] = links
        return result

    def group_prompt(self, project, run, asset, design):
        if artwork.drawing_paused(self, project):
            raise ValueError("该项目的按组转绘已暂停")
        if artwork.preparing_dispatch(self, project):
            task = self.detail(project)
            if task.get("runId") != run or task.get("status") not in (1, 3):
                raise ValueError("本轮任务已变更，请重新取单")
            artwork.require_dispatch(self, project, task)
        path = self.workdir(project, run) / "task-inputs.json"
        inputs = read_record(path) if path.is_file() else {}
        if inputs and (inputs.get("projectId"), inputs.get("runId")) != (project, run):
            raise ValueError("本地取材清单与项目或轮次不符")
        if "projectBrief" not in inputs:
            # Older opening snapshots are also upload evidence. Enrich in memory.
            if inputs and not any(i["assetId"] == asset and i["done"] is False for i in inputs["items"]):
                raise ValueError("该资产不在本轮取材快照的待转绘范围内")
            inputs = self.task_inputs(project, run)
        item = next((i for i in inputs["items"] if i["assetId"] == asset and i["done"] is False), None)
        if item is None:
            raise ValueError("未找到该代表资产的待转绘输入")
        check_scope(path.parent, project, run, item)
        return render_prompt(inputs["projectBrief"], item, design)

    @contextmanager
    def start(self, project, run):
        folder = self.workdir(project, run)
        problem = self.assignment_problem(project, run)
        if problem:
            yield {"working": False, **problem}
            return
        folder.mkdir(parents=True, exist_ok=True)
        with ExitStack() as stack:
            lock = stack.enter_context((folder / "worker.lock").open("a"))
            try:
                acquire(lock, wait=False)
            except BlockingIOError:
                yield {"working": False, "reason": "already-running"}
                return
            if not stack.enter_context(project_slot()):
                yield {"working": False, "reason": "capacity-full"}
                return
            task = self.detail(project)
            marker = folder / "started"
            if (task.get("runId") == run and task.get("status") == 2 and marker.exists()
                    and awaiting_upload_check(folder)):
                yield {"working": True, "runId": run, "status": 2, "readbackOnly": True}
                return
            if task.get("runId") != run or task.get("status") not in (1, 3):
                yield {"working": False, "reason": "stale-run"}
                return
            scope_path = folder / "scope.json"
            scope = read_record(scope_path) if scope_path.is_file() else {}
            if (artwork.drawing_paused(self, project) or scope.get("hold")
                    or (scope.get("projectId", project), scope.get("runId", run)) != (project, run)):
                yield {"working": False, "reason": "project-paused-or-out-of-scope"}
                return
            if task["status"] == 3 and not marker.exists():
                yield {"working": False, "reason": "started-elsewhere"}
                return
            if artwork.preparing_dispatch(self, project):
                problem = artwork.dispatch_problem(self, project, task)
                if problem:
                    yield {"working": False, "runId": run, **problem}
                    return
                if repaint_dispatch.requested(self, project):
                    receipt, _ = artwork.verified_plan(self, project)
                    if receipt.get("boundRunId") in (None, run):
                        repaint_dispatch.dispatch_prepared(self, project, existing_run=run)
                self.dispatch_link_check(project, task)  # Bind the verified plan to this run before starting.
            if task["status"] == 1:
                # Persist intent before PATCH so a lost response can be reconciled.
                marker.touch()
                result = self.request("/projects/" + quote(project, safe=""), "PATCH",
                                      json={"repaintStatus": 3, "runId": run})
                if result.get("status") != 3 or result.get("runId") != run:
                    raise RuntimeError("开工回执未匹配当前轮次，请回读项目详情")
            lease = {"working": True, "runId": run, "status": 3}
            delivery = artwork.auto_deliver(self, project, run)
            if delivery is not None:
                lease["delivery"] = delivery
                if delivery.get("delivered"):
                    try:
                        current = self.detail(project)
                    except (requests.RequestException, PlatformError) as exc:
                        delivery["deferred"] = f"回传已记录，待回读最新轮次状态 ({type(exc).__name__})"
                        yield lease
                        return
                    if current.get("runId") != run:
                        yield {"working": False, "reason": "stale-run", "delivery": delivery}
                        return
                    if current.get("status") == 2:
                        lease.update(status=2, readbackOnly=True)
            yield lease

    def deliver(self, project, run, asset, file):
        problem = self.assignment_problem(project, run)
        if problem:
            raise ValueError(json.dumps(problem, ensure_ascii=False))
        receipt = reconcile(self, project, run, asset, Path(file))
        if self.review_ticket and receipt.get("done") is True and receipt.get("variantId"):
            receipt = dict(receipt,reviewNotice=notify_review(self.review_ticket,project,asset,receipt["variantId"]))
        return receipt


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--env", choices=("prod", "test"), default="prod",
                        help="选择平台环境，默认 prod（正式服）")
    commands = parser.add_subparsers(dest="cmd", required=True)
    commands.add_parser("poll")
    commands.add_parser("begin-preparation", help="登记待转绘范围并盘点原图，先于平台派单").add_argument("project")
    links = commands.add_parser("prepare-links", help="派单前写回已确认的本地分组，并回读每个成员")
    links.add_argument("project")
    links.add_argument("plan", type=Path)
    links.add_argument("--repaint", action="store_true", help="登记关联后的按组转绘任务，供项目窗口续跑")
    commands.add_parser("dispatch-prepared", help="核对清单并续接当前环境中本项目的自动派单").add_argument("project")
    commands.add_parser("group-inputs", help="回读已确认的关联组并取材，无需轮次").add_argument("project")
    staged_prompt = commands.add_parser("group-prompt", help="按已归组的项目资料生成本地出图提示词")
    staged_prompt.add_argument("project")
    staged_prompt.add_argument("input_id")
    staged_prompt.add_argument("design", type=Path)
    staged_prompt.add_argument("--reference-asset", help="选用同组中已核实的参考成员")
    accept = commands.add_parser("accept-group", help="登记并保存已验收的分组成图")
    accept.add_argument("project")
    accept.add_argument("input_id")
    accept.add_argument("file", type=Path)
    accept.add_argument("--face-review", type=Path, help="本组人物与项目定脸的目视验收 JSON")
    send_groups = commands.add_parser("deliver-groups", help="匹配当前派单并回传已验收的分组成图")
    send_groups.add_argument("project")
    send_groups.add_argument("run")
    cleanup = commands.add_parser("clean-cache", help="核验已完成轮次并预览可清理的下载素材")
    cleanup.add_argument("--apply", action="store_true", help="实际删除核验通过的本地原图与视频缓存")
    commands.add_parser("task").add_argument("project")
    inputs = commands.add_parser("task-inputs", help="读取本轮未完成项及平台提供的原图")
    inputs.add_argument("project")
    inputs.add_argument("run")
    prompt = commands.add_parser("render-prompt", help="将项目、分集、资产资料和看图后的设计合成出图提示词")
    for field in ("project", "run", "asset"):
        prompt.add_argument(field)
    prompt.add_argument("design", type=Path, help="本组具体设计的 UTF-8 文本")
    assets = commands.add_parser("assets", help="按类型分页读取全集资产")
    assets.add_argument("project")
    assets.add_argument("--types", default="character,scene,prop", help="用逗号分隔资产类型")
    selection = assets.add_mutually_exclusive_group()
    selection.add_argument("--primary-only", action="store_true", help="只返回有定妆图 URL 的待选素材")
    selection.add_argument("--repaint-inputs", action="store_true", help="选择已定妆资产的 sourceImage 原图，列出跳过原因")
    video = commands.add_parser("review-video", help="从接口获取分集原视频并按原图时间取核对帧")
    for field in ("project", "run", "asset"):
        video.add_argument(field)
    video.add_argument("--whole-episode", action="store_true", help="均匀抽取全片画面")
    start = commands.add_parser("start", help="持有本轮独占锁至输入换行或关闭会话")
    start.add_argument("project")
    start.add_argument("run")
    for name in ("resume-uploads", "verify-uploads"):
        command = commands.add_parser(name)
        command.add_argument("project")
        command.add_argument("run")
        if name == "resume-uploads":
            command.add_argument("--review-ticket")
    send = commands.add_parser("deliver")
    for field in ("project", "run", "asset"):
        send.add_argument(field)
    send.add_argument("file", type=Path)
    send.add_argument("--review-ticket")
    notice = commands.add_parser("notify-review",help="仅通知审核站核对已回传的正式服主图")
    for field in ("project","asset","variant"):
        notice.add_argument(field)
    notice.add_argument("--review-ticket",required=True)
    args = parser.parse_args()
    queue = Queue(configuration(args.env))
    ticket = getattr(args,"review_ticket",None)
    if ticket is not None:
        if args.env!="prod" or not re.fullmatch(r"[0-9a-f]{32}\.[0-9a-f]{64}",ticket):
            parser.error("需要正式服重绘清单中的有效通知凭证")
        queue.review_ticket = ticket
    if args.cmd == "poll":
        result = queue.pending()
    elif args.cmd == "begin-preparation":
        result = artwork.begin_preparation(queue, args.project)
    elif args.cmd == "prepare-links":
        plan = read_record(args.plan)
        if plan.get("runId"):
            result = repaint_pending.regroup(queue, args.project, plan, args.repaint)
            print(json.dumps(result, ensure_ascii=False))
            return
        auto = args.repaint and settings.getboolean(queue.environment, "auto_dispatch") and not plan.get("afterRunId")
        if auto and repaint_dispatch.requested(queue, args.project, plan):
            receipt, groups = artwork.verified_plan(queue, args.project)
            result = {"projectId": args.project, "verified": True, "readyForDispatch": True,
                      "preparationId": receipt["preparationId"], "groups": len(groups),
                      "assets": sum(map(len, groups))}
        else:
            if args.repaint:
                artwork.request_repaint(queue, args.project, plan, auto_dispatch=auto)
            result = prepare_links(queue, args.project, plan)
        if auto:
            result["dispatch"] = repaint_dispatch.dispatch_prepared(queue, args.project, plan)
    elif args.cmd == "dispatch-prepared":
        result = repaint_dispatch.dispatch_prepared(queue, args.project)
    elif args.cmd == "group-inputs":
        result = artwork.group_inputs(queue, args.project)
    elif args.cmd == "group-prompt":
        print(artwork.artwork_prompt(queue, args.project, args.input_id,
                                     args.design.read_text(encoding="utf-8-sig"), args.reference_asset))
        return
    elif args.cmd == "accept-group":
        result = artwork.accept_artwork(queue, args.project, args.input_id, args.file, args.face_review)
    elif args.cmd == "deliver-groups":
        result = artwork.deliver_groups(queue, args.project, args.run)
    elif args.cmd == "clean-cache":
        result = clean_cache(queue, args.apply)
    elif args.cmd == "start":
        if not sys.stdin.isatty():
            parser.error("start 需要持续打开的交互终端")
        with queue.start(args.project, args.run) as lease:
            print(json.dumps(lease), flush=True)
            if lease["working"]:
                sys.stdin.readline()
        return
    elif args.cmd == "task":
        result = queue.detail(args.project)
    elif args.cmd == "task-inputs":
        result = queue.task_inputs(args.project, args.run)
    elif args.cmd == "render-prompt":
        print(queue.group_prompt(args.project, args.run, args.asset, args.design.read_text(encoding="utf-8-sig")))
        return
    elif args.cmd == "review-video":
        result = review(queue, args.project, args.run, args.asset, args.whole_episode)
    elif args.cmd == "resume-uploads":
        result = resume_uploads(queue, args.project, args.run)
        if "deferred" not in result:
            delivery = artwork.auto_deliver(queue, args.project, args.run, skip_pending=True)
            if delivery is not None:
                result["delivery"] = delivery
    elif args.cmd == "verify-uploads":
        result = verify_uploads(queue, args.project, args.run)
    elif args.cmd == "notify-review":
        result = {"reviewNotice":notify_review(ticket,args.project,args.asset,args.variant)}
    elif args.cmd == "assets":
        result = queue.assets(args.project, args.types.split(","), primary_only=args.primary_only,
                              repaint_inputs=args.repaint_inputs)
    else:
        result = queue.deliver(args.project, args.run, args.asset, args.file)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
