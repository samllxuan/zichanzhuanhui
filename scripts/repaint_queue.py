"""Read the live repaint queue and deliver locally generated images to a specific run."""
import argparse
from contextlib import ExitStack, contextmanager
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import quote, urlsplit

import requests

if __package__:
    from .repaint_delivery import PlatformError, reconcile, resume_uploads, verify_uploads
    from .repaint_cleanup import clean_cache, awaiting_upload_check
    from .repaint_lock import acquire
    from .repaint_video import review
    from .repaint_inputs import select_source
else:
    from repaint_delivery import PlatformError, reconcile, resume_uploads, verify_uploads
    from repaint_cleanup import clean_cache, awaiting_upload_check
    from repaint_lock import acquire
    from repaint_video import review
    from repaint_inputs import select_source

ROOT = Path(__file__).resolve().parents[1]
MAX_ACTIVE_PROJECTS = 5


def notify_review(ticket, project, asset, variant):
    """A notification failure never changes the outcome of an asset upload."""
    try:
        response = requests.post("https://re.divinlove.com/api/rework/receipt",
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
    directory = ROOT / "runs" / ".repaint-slots"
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
    files = {"prod": ".env", "test": ".env.test"}
    config_file = ROOT / files[environment]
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
        self.runs_dir = ROOT / ("runs-test" if config.get("REPAINT_ENVIRONMENT") == "test" else "runs")

    def request(self, path, method="GET", *, content_type="image/png", **kwargs):
        headers = {"Authorization": f"Bearer {self.org}"}
        if method in {"PATCH", "POST"}:
            headers["X-Operator"] = "partner-studio"
        if method == "POST":
            headers["Content-Type"] = content_type
        response = requests.request(method, self.base + path, headers=headers,
                                    allow_redirects=False, timeout=(12, 120), **kwargs)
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
        pending, resume = [], []
        for row in self.pages("/projects"):
            project = row["projectId"]
            entry = {"projectId": project, "name": row.get("name")}
            if row["repaintStatus"] == 1:
                pending.append(entry)
            elif row["repaintStatus"] in (2, 3):
                # Only resume runs this installation actually started.
                folder = self.workdir(project)
                marked = [p.parent for p in folder.glob("*/started")]
                if row["repaintStatus"] == 2:
                    marked = [p for p in marked if awaiting_upload_check(p)]
                if marked:
                    task = self.detail(project)
                    run = task.get("runId")
                    if run and self.workdir(project, run) in marked:
                        if task.get("status") == 3:
                            resume.append({**entry, "runId": run})
                        elif task.get("status") == 2 and awaiting_upload_check(self.workdir(project, run)):
                            resume.append({**entry, "runId": run, "readbackOnly": True})
        return {"scope": "platform", "pending": pending, "resume": resume}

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

    def task_inputs(self, project, run):
        task = self.detail(project)
        if task.get("runId") != run:
            raise ValueError("本轮任务已变更，请重新取单")
        items, skipped = [], []
        for item in task["items"]:
            if item["done"] is not False:
                continue
            if not (item.get("inputUrl") or "").strip():
                skipped.append({"assetId": item["assetId"], "reason": "缺少任务原图"})
                continue
            items.append(item)
        return {"projectId": project, "runId": run, "status": task["status"],
                "total": len(items), "items": items, "skipped": skipped}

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
            if task["status"] == 3 and not marker.exists():
                yield {"working": False, "reason": "started-elsewhere"}
                return
            if task["status"] == 1:
                # Persist intent before PATCH so a lost response can be reconciled.
                marker.touch()
                result = self.request("/projects/" + quote(project, safe=""), "PATCH",
                                      json={"repaintStatus": 3, "runId": run})
                if result.get("status") != 3 or result.get("runId") != run:
                    raise RuntimeError("开工回执未匹配当前轮次，请回读项目详情")
            yield {"working": True, "runId": run, "status": 3}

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
    cleanup = commands.add_parser("clean-cache", help="核验已完成轮次并预览可清理的下载素材")
    cleanup.add_argument("--apply", action="store_true", help="实际删除核验通过的本地原图与视频缓存")
    commands.add_parser("task").add_argument("project")
    inputs = commands.add_parser("task-inputs", help="读取本轮未完成项及平台提供的原图")
    inputs.add_argument("project")
    inputs.add_argument("run")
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
    elif args.cmd == "review-video":
        result = review(queue, args.project, args.run, args.asset, args.whole_episode)
    elif args.cmd == "resume-uploads":
        result = resume_uploads(queue, args.project, args.run)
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
