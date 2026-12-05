"""Read the live repaint queue and deliver locally generated images to a specific run."""
import argparse
from contextlib import ExitStack, contextmanager
import hashlib
import io
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import requests

if __package__:
    from . import repaint_artwork as artwork
    from . import repaint_approval, repaint_handoff
    from .repaint_assignment import Assignment, dispatch_context, dispatch_settings, members as assigned_members
    from . import repaint_claim, repaint_dispatch, repaint_pending
    from .repaint_settings import review_receipt_url, settings
    from .repaint_delivery import (PlatformError, check_scope, reconcile, reconcile_completed, resume_uploads,
                                   save_backoff, verify_uploads, write_record)
    from .repaint_cleanup import clean_cache, awaiting_upload_check, read_record
    from .repaint_lock import acquire
    from .repaint_video import review
    from .repaint_inputs import project_brief, render_prompt, select_source
    from .repaint_links import prepare_links, prepared_dispatch, queued_plan
else:
    import repaint_artwork as artwork
    import repaint_approval, repaint_handoff
    from repaint_assignment import Assignment, dispatch_context, dispatch_settings, members as assigned_members
    import repaint_claim
    import repaint_dispatch
    import repaint_pending
    from repaint_settings import review_receipt_url, settings
    from repaint_delivery import (PlatformError, check_scope, reconcile, reconcile_completed, resume_uploads,
                                  save_backoff, verify_uploads, write_record)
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
    environment = "prod"
    review_ticket = None
    claim_protocol = False

    def __init__(self, config):
        self.base = config["REPAINT_API_BASE_URL"].rstrip("/")
        self.org = config["REPAINT_API_KEY"]
        self.environment = config.get("REPAINT_ENVIRONMENT", "prod")
        if (self.environment not in ("test", "prod") or urlsplit(self.base).scheme != "https"
                or self.base != settings[self.environment]["assigned_api_base"].rstrip("/")
                or settings["test"]["assigned_api_base"].rstrip("/") == settings["prod"]["assigned_api_base"].rstrip("/")):
            raise ValueError("平台 API 地址与所选环境不匹配，请核对该部署的环境配置")
        self.runs_dir = ROOT / settings[self.environment]["runs_directory"]
        self.operator = settings[self.environment]["operator"]
        self.claim_protocol = self.environment == "test"

    def request(self, path, method="GET", *, content_type="image/png", protocol_headers=None, **kwargs):
        headers = {"Authorization": f"Bearer {self.org}"}
        if protocol_headers:
            headers.update(protocol_headers)
        if method in ("POST", "PATCH"):
            target = re.fullmatch(r"/repaint/projects/([^/]+)/runs/([^/]+)/assets/([^/]+)/candidates", path)
            project_path = re.fullmatch(r"/projects/([^/]+)(/asset-links)?", path)
            create_run = re.fullmatch(r"/repaint/projects/([^/]+)/runs", path)
            if target:
                project, run, asset = map(unquote, target.groups())
                try:
                    headers.update(self.candidate_proof(project, run, asset, kwargs.get("data")))
                except repaint_approval.LocalHold:
                    raise
                except (KeyError, TypeError, ValueError, OSError, PlatformError, requests.RequestException) as exc:
                    if isinstance(exc, PlatformError) and exc.status == 429:
                        save_backoff(self.workdir(project, run), exc.backoff())
                    raise repaint_approval.LocalHold({"stage": "local-dispatch-hold", "assetId": asset,
                        "reason": "upload-preflight-unconfirmed", "uploadSent": False,
                        "detail": type(exc).__name__ if isinstance(exc, requests.RequestException) else str(exc)}) from exc
            elif project_path or create_run:
                project = unquote((project_path or create_run)[1])
                run = (kwargs.get("json") or {}).get("runId")
                operation = "dispatch" if create_run else "asset-links" if project_path[2] else "start"
                starting = method == "PATCH" and operation == "start" and kwargs.get("json", {}).get("repaintStatus") == 3
                self.check_write_hold(project, run, operation=operation, starting=starting)
                if project_path and run and self.claim_protocol:
                    _, record = repaint_claim.saved(self, project, run)
                    if not record.get("claimToken"):
                        raise ValueError("本轮须先由项目执行窗口领取")
                    headers.update(repaint_claim.proof(record))
        if method == "DELETE":
            unlink = re.fullmatch(r"/projects/([^/]+)/asset-links/[^/]+", path)
            if unlink:
                run = headers.get("X-Repaint-Run-Id")
                self.check_write_hold(unquote(unlink[1]), run, operation="asset-links")
        if method in {"PATCH", "POST", "DELETE"}:
            headers["X-Operator"] = quote(self.operator)
        if "json" in kwargs:
            headers["Content-Type"] = "application/json"
        elif method == "POST":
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

    def candidate_proof(self, project, run, asset, data):
        records = repaint_approval.decisions(self.workdir(project), self.environment, project)
        task = self.check_write_hold(project, run, records=records)
        journal = self.workdir(project, run) / "upload-pending" / artwork.record_name(asset)
        if journal.exists():
            repaint_approval.upload_record(journal, project, run, asset)
        if any((journal.parents[1] / kind / journal.name).exists() for kind in ("upload-acks", "upload-verified")):
            raise ValueError("本项已有上传回执或核验记录，请回读平台")
        legacy = self.legacy_start(project, run)
        if legacy:
            receipt_path = self.workdir(project, run) / "start-receipt.json"
            if not self.confirmed_start(project, run):
                raise ValueError("旧轮须由原窗口先恢复开工回执并核对已交项")
            item = next((i for i in task["items"] if i["assetId"] == asset and i.get("done") is False), None)
            if task.get("status") != 3 or not item:
                raise ValueError("目标不在当前轮次的待交清单")
            receipt = read_record(receipt_path)
            if receipt.get("completedUploadsChecked") is not True:
                allowed = (receipt.get("independentUploadsChecked") or {}).get(asset)
                if allowed != artwork.member_ids(item["memberIds"]):
                    raise ValueError("旧轮须先核对已交项及本组与待核成员的范围")
        proof = {}
        if self.claim_protocol or legacy:
            _, record = repaint_claim.saved(self, project, run)
            proof = repaint_claim.proof(record)
            if self.claim_protocol and not proof:
                raise repaint_approval.LocalHold({"stage": "local-dispatch-hold", "reason": "missing-claim-token",
                                                "assetId": asset, "uploadSent": False})
        if records:
            task = task or self.detail(project)
            item = next((i for i in task["items"] if i["assetId"] == asset), None)
            if task.get("runId") != run or not item or item.get("done") is not False:
                raise ValueError("当前派单无法确认此待交代表项")
            members = artwork.member_ids(item["memberIds"])
            info = self.request(f"/projects/{quote(project, safe='')}/assets/{quote(asset, safe='')}")
            live = set(artwork.member_ids(info.get("linkGroupMembers"))) | {asset}
            if info.get("assetId") != asset or live != set(members):
                raise ValueError("上传前的实际关联成员与派单不符")
            self.check_decision(project, run, operation=repaint_approval.UPLOAD, members=members,
                                digest=hashlib.sha256(data).hexdigest() if isinstance(data, bytes) else None)
        return proof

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
        unavailable = []
        waiting_admin = []
        waiting_start = []

        def lookup(entry, read=None):
            try:
                return read() if read else self.detail(entry["projectId"])
            except PlatformError as exc:
                if exc.status != 408 and not 500 <= exc.status < 600:
                    raise
                reason = f"HTTP {exc.status}"
            except (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError) as exc:
                reason = type(exc).__name__
            unavailable.append({**entry, "reason": reason})
            return None

        for row in self.pages("/projects"):
            project = row["projectId"]
            entry = {"projectId": project, "name": row.get("name")}
            task = None
            ready_images = None
            if row["repaintStatus"] in (1, 3, 4):
                auto = self.workdir(project)
                records = repaint_approval.decisions(auto, self.environment, project)
                if records:
                    task = lookup(entry)
                    if task is None or task.get("status") != row["repaintStatus"]:
                        continue
                    run = task["runId"]
                    try:
                        ready_images = []
                        plan = self.approval_work(project, task, records, ready_images=ready_images)
                    except (KeyError, TypeError, ValueError, OSError) as exc:
                        unavailable.append({**entry, "runId": run, "stage": "local-dispatch-hold",
                                            "reason": "审批范围或本轮成员证据无法核对：" + type(exc).__name__})
                        continue
                    if plan.get("hold"):
                        if plan["hold"].get("reason") == "unreadable-upload-journal":
                            unavailable.append({**entry, "runId": run, **plan["hold"], "heldUploads": plan["heldUploads"]})
                            continue
                        try:
                            occupied = repaint_approval.lock_held(auto / run / "worker.lock")
                        except OSError:
                            occupied = None
                        blocked_entry = {**entry, "runId": run, **plan["hold"], "workerLockHeld": occupied,
                                         "platformDone": task.get("done"), "platformTotal": task.get("total")}
                        dispatch_path = auto / run / "dispatch.json"
                        try:
                            dispatch = read_record(dispatch_path) if dispatch_path.is_file() else {}
                            if dispatch.get("runTransfer"):
                                blocked_entry.update(threadId=dispatch["threadId"],
                                    batchReview=repaint_handoff.held_batch_status(auto / run, dispatch))
                        except (TypeError, ValueError, KeyError, OSError):
                            unavailable.append({**entry, "runId": run, "reason": "invalid-batch-review"})
                            continue
                        waiting_admin.append(blocked_entry)
                        continue
                    if plan.get("heldUploads"):
                        entry.update(approvalWork=plan, runId=run)
            if self.environment == "prod" and row["repaintStatus"] in (1, 2, 3):
                if any(self.workdir(project).glob("*/batch-reviews")):
                    task = task or lookup(entry)
                    if not task:
                        continue
                    run = task["runId"]
                    folder = self.workdir(project, run)
                    try:
                        if (folder / "batch-reviews").is_dir():
                            dispatch = read_record(folder / "dispatch.json")
                            if dispatch.get("runTransfer"):
                                packet = repaint_handoff.load_batch(folder, dispatch)
                                repaint_handoff.validate_groups(packet, task, folder)
                                batch_id = dispatch["runTransfer"]["batchId"]
                                refusal = repaint_handoff.command_refusal(folder, dispatch)
                                if refusal and task.get("status") != 2:
                                    waiting_admin.append({**entry, "runId": run, "threadId": dispatch["threadId"],
                                                          "reason": "awaiting-admin-review", "batchReview": refusal})
                                    continue
                                verification = folder / "batch-reviews" / (batch_id + ".verification.json")
                                if not verification.is_file() or not read_record(verification).get("complete"):
                                    resume.append({**entry, "runId": run, "threadId": dispatch["threadId"],
                                                   "batchForManagedReview": batch_id})
                                continue
                    except (TypeError, ValueError, KeyError, OSError):
                        unavailable.append({**entry, "runId": run, "reason": "invalid-batch-review"})
                        continue
            pending_links = artwork.unfinished_regroup(self, project)
            if self.claim_protocol and row["repaintStatus"] == 1:
                pending.append(entry)
                continue
            if row["repaintStatus"] == 4:
                task = task or lookup(entry)
                if not task or task.get("status") != 4:
                    continue
                run = task["runId"]
                _, record = repaint_claim.saved(self, project, run)
                seed = pending_links["seed"] if pending_links else record.get("seed")
                if not seed:
                    continue
                _, record = repaint_claim.saved(self, project, seed)
                if not record or record.get("conflict"):
                    continue
                if self.environment == "prod":
                    path = self.workdir(project, seed) / "dispatch-inputs.json"
                    if not path.is_file() or read_record(path).get("claimBeforeGrouping") is not True:
                        continue
                    entry = {**entry, "seedRunId": seed}
                if record.get("claimToken"):
                    owner = lookup(entry, lambda: repaint_claim.inspect(self, project, run, record))
                    if not owner or owner.get("owned") is not True or owner.get("status") != 4:
                        continue
                    if not artwork.dispatch_problem(self, project, task, require_verified=True):
                        resume.append({**entry, "runId": run, "claimed": True, "readyToStart": True})
                        continue
                prepare.append({**entry, "runId": seed, "effectiveRunId": run, "claimed": bool(record.get("claimToken")),
                                **({"planPath": pending_links["planPath"], "repaint": pending_links["repaint"]} if pending_links else {})})
                continue
            if pending_links and row["repaintStatus"] == 1:
                prepare.append({**entry, "planPath": pending_links["planPath"], "runId": pending_links["seed"],
                                "repaint": pending_links["repaint"]})
                continue
            if row["repaintStatus"] in (1, 3) and artwork.preparing_dispatch(self, project):
                task = task or lookup(entry)
                if task is None or task.get("status") != row["repaintStatus"]:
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
                marked = {p.parent for p in folder.glob("*/started")}
                if row["repaintStatus"] == 3:
                    marked.update(p.parent for p in folder.glob("*/start-intent.json"))
                if row["repaintStatus"] == 2:
                    marked = [p for p in marked if awaiting_upload_check(p)]
                if marked:
                    task = task or lookup(entry)
                    if task is None:
                        continue
                    run = task.get("runId")
                    if run and self.workdir(project, run) in marked:
                        stages = repaint_approval.upload_stages(self.workdir(project, run), project, run)
                        if stages:
                            entry["uploadStates"] = stages
                            if task.get("status") == 3 and not records and any(
                                    s.get("reason") == "unreadable-upload-journal" for s in stages):
                                plan = self.approval_work(project, task, [])
                                if plan.get("hold"):
                                    unavailable.append({**entry, "runId": run, **plan["hold"], "heldUploads": plan["heldUploads"]})
                                    continue
                                entry["approvalWork"] = plan
                        if task.get("status") == 3:
                            work = self.workdir(project, run)
                            intent = work / "start-intent.json"
                            try:
                                legacy = self.legacy_start(project, run)
                            except (OSError, ValueError, KeyError):
                                waiting_start.append({**entry, "runId": run, "reason": "invalid-local-start-record"})
                                continue
                            if legacy:
                                try:
                                    proof = lookup(entry, lambda: repaint_claim.legacy_owner(self, project, task))
                                except (KeyError, ValueError, OSError):
                                    proof = None
                                if proof:
                                    resume.append({**entry, "runId": run, "threadId": proof["threadId"],
                                                   "seedRunId": proof["seed"], "reconcileUploads": True})
                                else:
                                    waiting_start.append({**entry, "runId": run})
                                continue
                            if intent.is_file() and not self.confirmed_start(project, run):
                                if read_record(intent).get("outcome") != "conflict":
                                    entry = {**entry, "runId": run}
                                    if (work / "start-receipt.json").exists():
                                        waiting_start.append(entry)
                                    else:
                                        resume.append({**entry, "startReadbackOnly": True})
                                continue
                            resuming = {**entry, "runId": run}
                            blocked_ids = set()
                            if self.environment == "prod":
                                try:
                                    if ready_images is None:
                                        ready_images = artwork.ready_uploads(self, project, task)
                                except (KeyError, ValueError, OSError) as exc:
                                    ready_images = []
                                    resuming["localArchiveIssue"] = type(exc).__name__
                                blocked_ids = {i["assetId"] for i in entry.get("approvalWork", {}).get("heldUploads", [])}
                                ready_images = [i for i in ready_images if i["assetId"] not in blocked_ids]
                                if ready_images:
                                    resuming["readyUploads"] = ready_images
                            dispatch = self.workdir(project, run) / "dispatch.json"
                            if dispatch.is_file():
                                saved = read_record(dispatch)
                                if ((saved.get("environment"), saved.get("projectId"), saved.get("runId")) ==
                                        (self.environment, project, run)):
                                    resuming.update(self.continuity_work(project, task, saved, blocked_ids))
                                    resuming.update(self.pending_identity_evidence(project, task, saved))
                            resume.append(resuming)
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
        if unavailable:
            result["unavailableProjects"] = unavailable
        if waiting_admin:
            result["waitingForAdmin"] = waiting_admin
        if waiting_start:
            result["waitingForStartOwner"] = waiting_start
        return result

    def workdir(self, project, run=None):
        for part in (project,) if run is None else (project, run):
            if not part or part in (".", "..") or Path(part).name != part:
                raise ValueError("无效的项目或轮次编号")
        folder = self.runs_dir / project / "auto"
        return folder if run is None else folder / run

    def assignment_problem(self, project, run):
        """Use the dispatch records for this environment, including earlier rounds."""
        if run == "pre-dispatch" and getattr(self, "batch_preparation", None) and self.assignment.project == project:
            run = self.assignment.seed
        current = self.workdir(project, run) / "dispatch.json"
        caller = os.environ.get("CODEX_THREAD_ID")
        owners = set()
        pending = False
        transferred = None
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
                    try:
                        transfer = repaint_handoff.transfer_info(record)
                    except (ValueError, KeyError, TypeError):
                        return {"reason": "invalid-dispatch", "projectId": project}
                    owners.add(transfer["from"] if transfer else owner)
                    if transfer and path == current:
                        transferred = owner
                elif path == current:
                    return {"reason": "dispatch-pending", "projectId": project}
                else:
                    pending = True
            elif caller and caller == owner:
                return {"reason": "thread-assigned-elsewhere", "assignedProjectId": record_project}
        if len(owners) > 1:
            return {"reason": "conflicting-dispatch", "projectId": project}
        if transferred:
            owners = {transferred}
        if pending and not owners:
            return {"reason": "dispatch-pending", "projectId": project}
        if owners and caller not in owners:
            return {"reason": "wrong-thread", "projectId": project, "assignedThreadId": next(iter(owners))}
        return None

    def detail(self, project):
        detail = self.request("/projects/" + quote(project, safe=""))
        return detail["repaintTask"] or {}

    def candidate_frames(self, project, asset):
        route = "/projects/{}/assets/{}".format(quote(project, safe=""), quote(asset, safe=""))
        info = self.request(route)
        result = self.request(route + "/candidate-frames")
        source = (info.get("sourceImage") or {}).get("variantId")
        if (info.get("assetId") != asset or result.get("assetId") != asset or not source
                or result.get("sourceImageVariantId") != source or not isinstance(result.get("frames"), list)
                or not all(isinstance(f, dict) for f in result["frames"])):
            raise ValueError("候选帧与当前资产或原图版本不符")
        # Signed media URLs may change on every poll without changing the evidence.
        fields = ("frameId", "timeMs", "timeSeconds", "isDefault", "isRecommended", "multiPerson", "position", "note")
        frames = [{k: f.get(k) for k in fields} for f in result["frames"]]
        frames.sort(key=lambda f: (f["timeMs"] or 0, f["frameId"] or ""))
        evidence = [source, info.get("name"), info.get("description"), frames]
        return {**result, "evidenceSha256": artwork.digest_record(evidence)}

    def continuity_work(self, project, task, saved, held=()):
        requested = set(saved.get("continuityReviewPending") or [])
        if not requested or saved.get("hold") or task.get("status") != 3:
            return {}
        unknown = set(saved.get("identityReviewPending") or [])
        redraw, delivered = [], []
        for item in task["items"]:
            members = artwork.member_ids(item["memberIds"])
            if not requested.intersection(members) or item["assetId"] in held or unknown.intersection(members):
                continue
            try:
                check_scope(self.workdir(project, task["runId"]), project, task["runId"], item)
            except ValueError:
                continue
            if item["done"] is True:
                delivered.append(item["assetId"])
            elif item["done"] is False:
                redraw.append(item["assetId"])
        return {k: v for k, v in (("continuityRedraw", redraw), ("continuityAfterDelivery", delivered)) if v}

    def pending_identity_evidence(self, project, task, saved):
        requested = set(saved.get("identityReviewPending") or [])
        if not requested:
            return {}
        previous = saved.get("identityReviewEvidence") or {}
        changes, unavailable, due = [], [], []
        clock = time.time()
        for item in task["items"]:
            for asset in item["memberIds"]:
                if item["done"] or asset not in requested:
                    continue
                try:
                    record = self.candidate_frames(project, asset)
                except PlatformError as exc:
                    if exc.status == 429:
                        raise
                    unavailable.append({"assetId": asset, "reason": f"HTTP {exc.status}"})
                    continue
                except (ValueError, requests.RequestException) as exc:
                    unavailable.append({"assetId": asset, "reason": type(exc).__name__})
                    continue
                path = self.workdir(project, task["runId"]) / "identity-reviews" / artwork.record_name(asset)
                try:
                    check = read_record(path) if path.is_file() else {}
                except (ValueError, OSError):
                    check = {}
                if (check.get("projectId"), check.get("runId"), check.get("assetId")) != (project, task["runId"], asset):
                    check = {}
                digest = record["evidenceSha256"]
                if digest != (check.get("evidenceSha256") or previous.get(asset)):
                    changes.append({"assetId": asset, "evidenceSha256": record["evidenceSha256"]})
                elif (not isinstance(check.get("nextCheckAt"), (int, float))
                      or not clock < check["nextCheckAt"] <= clock + 14400):
                    due.append({"assetId": asset, "evidenceSha256": digest, "lastObservation": check.get("observation")})
        result = {}
        if changes:
            result["identityReviewChanges"] = changes
        if unavailable:
            result["identityReviewUnavailable"] = unavailable
        if due:
            result["identityReviewDue"] = due
        return result

    def record_identity_review(self, project, run, asset, digest, observation):
        folder = self.workdir(project, run)
        record = read_record(folder / "dispatch.json")
        if (not record.get("threadId") or record.get("threadId") != os.environ.get("CODEX_THREAD_ID")
                or (record.get("environment"), record.get("projectId"), record.get("runId")) !=
                (self.environment, project, run) or asset not in (record.get("identityReviewPending") or [])):
            raise ValueError("仅原执行窗口可登记本轮待核成员的复查")
        task = self.detail(project)
        if (task.get("runId") != run or task.get("status") != 3 or not observation.strip() or not any(
                asset in i["memberIds"] and i["done"] is False for i in task["items"])):
            raise ValueError("需要未交付成员和本次查证观察")
        if self.candidate_frames(project, asset)["evidenceSha256"] != digest:
            raise ValueError("候选帧或描述已变化，请查证最新版本")
        path = folder / "identity-reviews" / artwork.record_name(asset)
        previous = read_record(path) if path.exists() else {}
        count = previous.get("checks", 0) + 1 if previous.get("evidenceSha256") == digest else 1
        now = time.time()
        delay = (300, 900, 3600, 14400)[min(count - 1, 3)]
        result = {"projectId": project, "runId": run, "assetId": asset, "evidenceSha256": digest,
                  "observation": observation.strip(), "checks": count, "checkedAt": now, "nextCheckAt": now + delay}
        write_record(path, result)
        return result

    def check_write_hold(self, project, run, *, starting=False, **effect):
        self.check_decision(project, run, **effect)
        if run and self.environment == "prod":
            path = self.workdir(project, run) / "dispatch.json"
            record = read_record(path) if path.is_file() else {}
            refusal = repaint_handoff.command_refusal(path.parent, record)
            if refusal:
                raise ValueError("本批正式回传已被拒绝：" + refusal["reason"])
            if repaint_handoff.transfer_info(record) and (not isinstance(self, AssignedQueue)
                    or self.assignment.project != project or self.assignment.seed != run
                    or record["threadId"] != os.environ.get("CODEX_THREAD_ID")
                    or self.command not in ("start", "deliver-groups")):
                raise ValueError("移交轮次的写入须由新窗口通过本轮限定派单入口执行")
        if run and not starting:
            return self.check_start_owner(project, run)

    def legacy_start(self, project, run):
        if self.environment != "prod" or self.claim_protocol:
            return False
        work = self.workdir(project, run)
        if not ((work / "started").is_file() or (work / "start-intent.json").is_file()):
            return False
        path = work / "start-receipt.json"
        return not self.confirmed_start(project, run) or read_record(path).get("source") == "legacy-owner-readback"

    def check_start_owner(self, project, run):
        folder = self.workdir(project, run)
        if self.legacy_start(project, run):
            task = self.detail(project)
            if task.get("runId") == run and task.get("status") == 2 and self.confirmed_start(project, run):
                return task  # Closed rounds can reconcile receipts; POSTs still require status 3.
            if task.get("runId") != run or not repaint_claim.legacy_owner(self, project, task):
                raise ValueError("旧轮开工归属待核，保留原窗口")
            return task
        if (folder / "start-intent.json").exists() and not self.confirmed_start(project, run):
            if self.claim_protocol and repaint_claim.owned(self, project, run)["status"] in (3, 4):
                return  # The platform still permits this owner to reconcile the manifest.
            raise ValueError("本轮领取归属待核，请先用 start 核对平台回执")

    def confirmed_start(self, project, run):
        path = self.workdir(project, run) / "start-receipt.json"
        receipt = read_record(path) if path.is_file() else {}
        return ((receipt.get("environment"), receipt.get("projectId"), receipt.get("runId"),
                 receipt.get("status")) == (self.environment, project, run, 3)
                and receipt.get("ownershipConfirmed", True) is True)

    def check_decision(self, project, run, *, records=None, operation=None, members=None, digest=None):
        if records is None:
            records = repaint_approval.decisions(self.workdir(project), self.environment, project)
        hold = repaint_approval.restriction(records, run, getattr(self, "base", None),
                                            operation=operation, members=members, digest=digest)
        if hold:
            raise repaint_approval.LocalHold(hold)

    def approval_work(self, project, task, records, *, ready_images=None):
        run = task["runId"]
        destination = getattr(self, "base", None)
        broad = repaint_approval.restriction(records, run, destination,
                                             operation="start" if task.get("status") in (1, 4) else None)
        if broad:
            return {"hold": broad}
        if task.get("status") == 2:
            return {}
        work = self.workdir(project, run)
        if not records and not (work / "upload-pending").is_dir():
            return {}
        images = artwork.ready_uploads(self, project, task) if records else []
        if ready_images is not None:
            ready_images.extend(images)
        ready = {i["assetId"]: i["sha256"] for i in images}
        eligible, held, readback, prepare = [], [], [], []
        for item in task.get("items", []):
            asset = item["assetId"]
            pending = work / "upload-pending" / artwork.record_name(asset)
            if item.get("done") is True:
                if pending.is_file():
                    readback.append(asset)
                continue
            try:
                check_scope(work, project, run, item)
            except ValueError:
                continue
            digest = ready.get(asset)
            if pending.is_file():
                try:
                    state = repaint_approval.upload_record(pending, project, run, asset)
                except repaint_approval.UploadJournalError:
                    held.append({"assetId": asset, "record": pending.name, "stage": "local-dispatch-hold",
                                 "reason": "unreadable-upload-journal"})
                    continue
                digest = digest or state["sha256"]
            hold = repaint_approval.restriction(records, run, destination, operation=repaint_approval.UPLOAD,
                                                members=artwork.member_ids(item["memberIds"]), digest=digest)
            if hold:
                held.append({"assetId": asset, **hold})
                if (not digest and not pending.is_file() and not hold["missingEvidence"] and not hold.get("matchedOn")
                        and hold["decisionScope"] == "batch" and hold["originRunId"] != run):
                    prepare.append(asset)  # Establish this new look before comparing the actual PNG.
            else:
                eligible.append(asset)
        if not held:
            return {}
        result = {"heldUploads": held, "eligibleRepresentatives": eligible, "readbackRepresentatives": readback}
        if prepare:
            result["localPreparationRepresentatives"] = prepare
        if not eligible and not readback and not prepare:
            result["hold"] = held[0]
        return result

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

    def group_prompt(self, project, run, asset, design, *, costume_review=None, text_review=None, structured=False):
        self.check_start_owner(project, run)
        if artwork.drawing_paused(self, project):
            raise ValueError("该项目的按组转绘已暂停")
        prepared = artwork.preparing_dispatch(self, project)
        if prepared:
            task = self.detail(project)
            if task.get("runId") != run or task.get("status") not in (1, 3, 4):
                raise ValueError("本轮任务已变更，请重新取单")
            artwork.require_dispatch(self, project, task)
            plan, _ = artwork.verified_plan(self, project)
            artwork.check_production_workflow(self, plan)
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
        human = artwork.casting.human({"members": [item]})
        archive = path.parent / "pre-dispatch-links.json"
        bound = read_record(archive) if archive.is_file() else {}
        artwork.check_production_workflow(self, bound)
        localized = artwork.text_review_applies(self, item)
        if localized and not bound.get("verified"):
            raise ValueError("须先回读本轮归组并绑定道具与场景的目标语言")
        if not localized and not human and bound.get("verified"):
            ids = artwork.member_ids(item["memberIds"])
            approval = artwork.artwork_folder(self, project) / "approvals" / (artwork.digest_record(ids) + ".json")
            if approval.is_file():
                artwork.redraw_group(self, project, read_record(approval)["inputId"], "已按派单开始重绘")
        category_review = False
        if human and self.environment == "test" and not bound:
            latest = artwork.artwork_folder(self, project).parent / "latest.json"
            if latest.is_file():
                plan = read_record(latest)
                if plan.get("boundRunId") in (None, run) and plan.get("afterRunId") != run:
                    ids = artwork.member_ids(item["memberIds"])
                    category_review = plan.get("automaticCostume") is True or any(
                        group == ids for group, _ in artwork.costume.requirements(plan))
        if localized or (human and (artwork.artwork_version(bound) == 2 or (self.environment == "test" and prepared) or category_review)):
            folder = artwork.artwork_folder(self, project)
            groups = read_record(folder / "worklist.json")["items"]
            ids = artwork.member_ids(item["memberIds"])
            group = next((g for g in groups if g["memberIds"] == ids), None)
            if group is None:
                raise ValueError("请先用 group-inputs 回读本轮造型组，再编写人物提示词")
            return artwork.artwork_prompt(self, project, group["inputId"], design, asset,
                                          costume_review=costume_review, text_review=text_review, structured=structured)
        if human:
            artwork.check_claimed_look_scope(self, project, run, bound)
        collective = self.environment == "test" and human and artwork.ensemble.applies([item], costume_review)
        prompt = render_prompt(inputs["projectBrief"], item, design, group_portrait=collective)
        if human and self.environment == "test":
            direction, review = artwork.check_costume(costume_review, self, project, run, [item], inputs["projectBrief"],
                                                       {asset: item["inputUrl"]}, run)
            prompt += "\n" + direction
            if collective:
                artwork.ensemble.check_layout(prompt.partition("\n本组转绘设计\n")[2])
            record = {"runId": run, "assetId": asset, "costumeReview": review, "prompt": prompt}
            write_record(path.parent / "prompts" / (artwork.digest_record(record) + ".json"), record)
        return {"prompt": prompt, "generationId": None} if structured else prompt

    @contextmanager
    def start(self, project, run, *, deliver_ready=True):
        folder = self.workdir(project, run)
        problem = (self.assignment_problem(project, run)
                   or repaint_approval.admin_hold(folder, self.environment, project, run, getattr(self, "base", None)))
        if problem:
            yield {"working": False, **problem}
            return
        legacy = self.legacy_start(project, run)
        if legacy:
            task = self.detail(project)
            if task.get("runId") == run and task.get("status") == 3 and not repaint_claim.legacy_owner(self, project, task):
                yield {"working": False, "reason": "start-owner-unconfirmed", "runId": run}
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
            if task.get("runId") != run or task.get("status") not in (1, 3, 4):
                yield {"working": False, "reason": "stale-run"}
                return
            records = repaint_approval.decisions(folder.parent, self.environment, project)
            if records or (folder / "upload-pending").is_dir():
                plan = self.approval_work(project, task, records)
                if plan.get("hold"):
                    yield {"working": False, **plan["hold"]}
                    return
            scope_path = folder / "scope.json"
            scope = read_record(scope_path) if scope_path.is_file() else {}
            if (artwork.drawing_paused(self, project) or scope.get("hold")
                    or (scope.get("projectId", project), scope.get("runId", run)) != (project, run)):
                yield {"working": False, "reason": "project-paused-or-out-of-scope"}
                return
            intent = folder / "start-intent.json"
            receipt_path = folder / "start-receipt.json"
            identity = {"environment": self.environment, "projectId": project, "runId": run}
            manifest = None
            if self.claim_protocol and task["status"] in (1, 4):
                if self.environment == "test":
                    repaint_claim.claim(self, project, run)
                ownership = repaint_claim.owned(self, project, run)
                manifest = ownership.get("manifestToken")
                task = self.detail(project)
                if (ownership["status"] != 4 or not manifest or (task.get("runId"), task.get("status")) != (run, 4)):
                    raise ValueError("须从已领取的当前清单重新核验开工")
                repaint_pending.dispatch_items(task)
            if task["status"] == 1 and self.confirmed_start(project, run):
                yield {"working": False, "reason": "awaiting-start-readback", "runId": run}
                return
            if task["status"] == 3:
                if legacy:
                    proof = repaint_claim.legacy_owner(self, project, task)
                    if not proof:
                        yield {"working": False, "reason": "start-owner-unconfirmed", "runId": run}
                        return
                    if receipt_path.is_file():
                        previous = read_record(receipt_path)
                        if previous.get("completedUploadsChecked") or previous.get("independentUploadsChecked"):
                            write_record(receipt_path, {**previous, "completedUploadsChecked": False, "independentUploadsChecked": {}})
                    checked = reconcile_completed(self, project, run, verify_all=True)
                    if checked["issues"]:
                        yield {"working": False, "reason": "reconcile-completed-uploads", **checked}
                        return
                    receipt = {**identity, **proof, "status": 3, "source": "legacy-owner-readback",
                               "ownershipConfirmed": True, "completedUploadsChecked": not checked["journalIssues"]}
                    if checked["journalIssues"]:
                        damaged = {i["assetId"] for i in checked["journalIssues"]}
                        groups = {i["assetId"]: artwork.member_ids(i["memberIds"]) for i in task["items"]}
                        blocked = {member for rep in damaged for member in groups[rep]}
                        receipt["independentUploadsChecked"] = {
                            i["assetId"]: groups[i["assetId"]] for i in task["items"]
                            if i.get("done") is False and blocked.isdisjoint(groups[i["assetId"]])}
                        if not receipt["independentUploadsChecked"]:
                            yield {"working": False, "reason": "reconcile-completed-uploads", **checked}
                            return
                    write_record(receipt_path, receipt)
                    marker.touch(exist_ok=True)
                elif self.claim_protocol and repaint_claim.saved(self, project, run)[1].get("claimToken"):
                    ownership = repaint_claim.owned(self, project, run)
                    if ownership["status"] != 3:
                        raise ValueError("本轮开工归属或状态已变化")
                    if not self.confirmed_start(project, run):
                        write_record(receipt_path, {**identity, "status": 3, "source": "claim-readback",
                                                    "ownershipConfirmed": True, "claimId": ownership["claimId"]})
                    marker.touch(exist_ok=True)
                elif self.confirmed_start(project, run):
                    marker.touch(exist_ok=True)
                elif intent.exists() or marker.exists():
                    # A competing installation may have won the same PATCH. Status alone
                    # proves that the round started, never which installation started it.
                    if not intent.exists():
                        write_record(intent, identity)
                    write_record(receipt_path, {**identity, "status": 3, "source": "platform-readback",
                                                "ownershipConfirmed": False})
                    yield {"working": False, "reason": "start-owner-unconfirmed", "runId": run}
                    return
                else:
                    yield {"working": False, "reason": "started-elsewhere"}
                    return
            first_prod_start = self.environment == "prod" and task["status"] == 1
            if first_prod_start or manifest or artwork.preparing_dispatch(self, project):
                problem = artwork.dispatch_problem(self, project, task, require_verified=first_prod_start or bool(manifest))
                if problem:
                    yield {"working": False, "runId": run, **problem}
                    return
                if manifest:
                    folder_pre = artwork.artwork_folder(self, project).parent
                    scope = read_record(folder_pre / "intake-scope.json")
                    live_assets = {row["assetId"]: row for row in self.assets(project, repaint_inputs=True)["items"]}
                    for asset, version in scope["sourceVersions"].items():
                        if asset not in live_assets or artwork.source_version(live_assets[asset]["sourceImage"]) != version:
                            raise ValueError("领取后原图版本发生变化，请重新核验清单")
                    state = read_record(folder_pre / "pending-links.json") if (folder_pre / "pending-links.json").is_file() else {}
                    if state.get("runId") == run:
                        repaint_pending.check_versions(state["snapshots"], live_assets)
                    if any(not (row.get("inputUrl") or "").strip() for row in task["items"]):
                        raise ValueError("当前清单有代表项缺少原图，请先核实")
                if repaint_dispatch.requested(self, project):
                    receipt, _ = artwork.verified_plan(self, project)
                    if receipt.get("boundRunId") in (None, run):
                        repaint_dispatch.dispatch_prepared(self, project, existing_run=run)
                self.dispatch_link_check(project, task)  # Bind the verified plan to this run before starting.
            if task["status"] in (1, 4):
                # Persist intent before PATCH so a lost response can be reconciled.
                write_record(intent, identity)
                try:
                    result = self.request("/projects/" + quote(project, safe=""), "PATCH",
                                          json={"repaintStatus": 3, "runId": run, **({"manifestToken": manifest} if manifest else {})})
                except PlatformError as exc:
                    if exc.status != 409:
                        raise
                    if manifest:
                        yield {"working": False, "reason": "recheck-claim-and-manifest", "runId": run}
                        return
                    write_record(intent, {**identity, "outcome": "conflict"})
                    yield {"working": False, "reason": "start-conflict", "runId": run}
                    return
                if result.get("status") != 3 or result.get("runId") != run:
                    raise RuntimeError("开工回执未匹配当前轮次，请回读项目详情")
                write_record(receipt_path, {**identity, "status": 3, "source": "patch-response", "ownershipConfirmed": True})
                live = self.detail(project)
                if (live.get("runId"), live.get("status")) != (run, 3):
                    yield {"working": False, "reason": "awaiting-start-readback", "runId": run}
                    return
                marker.touch()
            lease = {"working": True, "runId": run, "status": 3}
            delivery = artwork.auto_deliver(self, project, run) if deliver_ready else None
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

    def deliver(self, project, run, asset, file, *, readback_only=False):
        self.check_write_hold(project, run)
        problem = self.assignment_problem(project, run)
        if problem:
            raise ValueError(json.dumps(problem, ensure_ascii=False))
        receipt = reconcile(self, project, run, asset, Path(file), readback_only=readback_only)
        if self.review_ticket and receipt.get("done") is True and receipt.get("variantId"):
            receipt = dict(receipt,reviewNotice=notify_review(self.review_ticket,project,asset,receipt["variantId"]))
        return receipt


class AssignedQueue(Queue):
    """Use the normal platform client with a narrower scheduled-worker interface."""
    def __init__(self, config, assignment, command, snapshot):
        super().__init__(config)
        if self.environment != "prod" or self.base != settings["prod"]["assigned_api_base"]:
            raise ValueError("派单执行端与登记的正式服 API 地址不符")
        self.assignment = assignment
        self.command = command
        self.original = assigned_members(snapshot)
        self.withdrawn_items = assignment.reconciled_withdrawals(self.original)
        if self.withdrawn_items:
            self.original = {a: row for a, row in self.original.items() if a not in self.withdrawn_items}
        self.assigned_artwork_version = artwork.artwork_version(snapshot)
        self.assigned_look_review_version = snapshot["lookReviewVersion"]
        self.readable_text_review = snapshot.get("readableTextReview") is True
        self.text_target_language = snapshot.get("textTargetLanguage")
        self.group_market_review = snapshot.get("groupMarketReview") is True
        self.individual_market_review = snapshot.get("individualMarketReview") is True
        self.scene_scoped_costume = snapshot.get("sceneScopedCostume") is True
        self.individual_market_brief = snapshot.get("individualMarketBrief", {})
        self.claim_protocol = snapshot.get("claimBeforeGrouping") is True
        self.observed_run = None
        self.delivery_images = {}
        record = read_record(assignment.folder / "dispatch.json")
        transfer = repaint_handoff.transfer_info(record)
        if transfer and command not in {"stage-review-batch", "start", "deliver-groups", "verify-uploads",
                                        "review-video", "candidate-frames"}:
            raise ValueError("本轮交接仅允许指定批次的本地归档、开工、回传与回读")
        self.batch_preparation = (repaint_handoff.batch_preparation_path(assignment.folder, transfer["batchId"])
                                  if transfer else None)

    def check_group_scope(self, snapshot):
        for member in snapshot["members"]:
            row = self.original.get(member["assetId"])
            if not row or row["type"] != member["type"]:
                raise ValueError("造型成员超出原始派单")
            check_scope(self.assignment.folder, self.assignment.project, self.assignment.seed, row)
            run = self.assignment.current_run()
            check_scope(self.workdir(self.assignment.project, run), self.assignment.project, run, row)

    def request(self, path, method="GET", **kwargs):
        self.assignment.check_request(self.command, self.original, path, method, kwargs, images=self.delivery_images,
                                      claim_protocol=self.claim_protocol, observed_run=self.observed_run)
        if method in {"PATCH", "POST", "DELETE"}:
            folder = self.assignment.folder
            dispatch = read_record(folder / "dispatch.json")
            if repaint_handoff.transfer_info(dispatch):
                self.check_write_hold(self.assignment.project, self.assignment.seed)
                batch = repaint_handoff.load_batch(folder, dispatch)
                task = self.detail(self.assignment.project)
                repaint_handoff.validate_groups(batch, task, folder)
                if method == "PATCH":
                    repaint_handoff.check_staged(self, batch)
                if method == "POST":
                    expected = {g["assetId"]: g["sha256"] for g in batch["groups"]}
                    if self.command != "deliver-groups" or self.delivery_images != expected:
                        raise ValueError("只能提交本轮复审批次中的代表项和 PNG 摘要")
        reply = super().request(path, method, **kwargs)
        if method == "GET" and path == "/projects/" + self.assignment.project:
            if reply.get("projectId") != self.assignment.project:
                raise ValueError("平台项目详情与派单项目不符")
            task = reply.get("repaintTask") or {}
            if self.withdrawn_items:
                if task.get("status") not in (2, 3):
                    raise ValueError("撤项对账仅适用于已开工的原轮次")
                self.assignment.check_task(task, self.original, claim_protocol=self.claim_protocol)
                for row in task["items"]:
                    prior = self.original[row["assetId"]]
                    if row["assetId"] != prior["assetId"] or artwork.member_ids(row["memberIds"]) != artwork.member_ids(prior["memberIds"]):
                        raise ValueError("撤项后保留的代表或成员已变化")
            if self.command != "prepare-links":
                self.assignment.check_task(task, self.original, claim_protocol=self.claim_protocol)
            elif self.claim_protocol:
                self.assignment.check_members(task, self.original)
                self.observed_run = task["runId"]
        return reply

    def check_artwork_upload(self, project, task, item, file, digest):
        folder = artwork.artwork_folder(self, project)
        ids = artwork.member_ids(item["memberIds"])
        approval = read_record(folder / "approvals" / (artwork.digest_record(ids) + ".json"))
        if (not re.fullmatch("[0-9a-f]{64}", approval.get("inputId", ""))
                or approval.get("sha256") != digest or approval.get("memberIds") != ids
                or Path(file).resolve() != (folder / "accepted" / approval["inputId"] / (digest + ".png")).resolve()):
            raise ValueError("正式派单仅交付本组已验收并按摘要归档的 PNG")
        super().check_artwork_upload(project, task, item, file, digest)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--env", choices=("prod", "test"), default="prod",
                        help="选择平台环境，默认 prod（正式服）")
    parser.add_argument("--assigned-run", help="限定正式服执行窗口的原始派单及经核验的后续轮次")
    commands = parser.add_subparsers(dest="cmd", required=True)
    commands.add_parser("poll")
    for name in ("claim", "claim-status"):
        cmd = commands.add_parser(name)
        cmd.add_argument("project")
        cmd.add_argument("run")
    denied = commands.add_parser("record-denial", help="仅登记有原始出处的命令审批拒绝")
    denied.add_argument("project")
    denied.add_argument("run")
    denied.add_argument("file", type=Path)
    move = commands.add_parser("transfer-round", help="调度窗口移交一个待领取的轮次，登记单独复审清单；保留系统审批")
    for arg in ("project", "run", "previous_thread", "new_thread"):
        move.add_argument(arg)
    move.add_argument("manifest", type=Path)
    move.add_argument("sha256")
    commands.add_parser("dispatch-settings", help="只读查询本部署的队列授权出处、交接路径和并发配置")
    stage = commands.add_parser("stage-review-batch", help="在本轮隔离目录归档已目视验收的图和定脸，平台只读")
    stage.add_argument("project")
    stage.add_argument("manifest", type=Path)
    reviewer = commands.add_parser("window-review", help="读取指定执行窗口最近实际生效的审批人")
    reviewer.add_argument("thread_id")
    for name in ("capture-dispatch", "assigned-task", "dispatch-context"):
        cmd = commands.add_parser(name)
        cmd.add_argument("project")
        cmd.add_argument("run")
    commands.add_parser("begin-preparation", help="登记待转绘范围并盘点原图，先于平台派单").add_argument("project")
    links = commands.add_parser("prepare-links", help="派单前写回已确认的本地分组，并回读每个成员")
    links.add_argument("project")
    links.add_argument("plan", type=Path)
    links.add_argument("--repaint", action="store_true", help="登记关联后的按组转绘任务，供项目窗口续跑")
    commands.add_parser("dispatch-prepared", help="核对清单并续接当前环境中本项目的自动派单").add_argument("project")
    group_inputs = commands.add_parser("group-inputs", help="回读已确认的关联组并取材，无需轮次")
    group_inputs.add_argument("project")
    group_inputs.add_argument("--retry-reads", action="store_true",
                              help="项目或成员读取遇到临时连接错误时，在当前请求处退避并最多重试三次")
    commands.add_parser("cast-inventory", help="按已核实的人物归属盘点全剧出场集数").add_argument("project")
    for name in ("face-options", "face-choice"):
        cmd = commands.add_parser(name, help="测试服按人物查素材库或登记首脸来源")
        cmd.add_argument("project")
        cmd.add_argument("input_id")
        if name == "face-options":
            cmd.add_argument("--category")
            cmd.add_argument("--page", type=int, default=1)
            cmd.add_argument("--refresh", action="store_true")
        else:
            selection = cmd.add_mutually_exclusive_group(required=True)
            selection.add_argument("--key")
            selection.add_argument("--no-match", action="store_true")
            cmd.add_argument("--category", action="append", default=[])
            cmd.add_argument("--catalog-id", required=True)
            cmd.add_argument("--reason", required=True)
            cmd.add_argument("--market-look", type=Path, help="新版单人首次选脸的目标国家、年代和选角依据 JSON")
    staged_prompt = commands.add_parser("group-prompt", help="按已归组的项目资料生成本地出图提示词")
    staged_prompt.add_argument("project")
    staged_prompt.add_argument("input_id")
    staged_prompt.add_argument("design", type=Path)
    staged_prompt.add_argument("--reference-asset", help="选用同组中已核实的参考成员")
    staged_prompt.add_argument("--preview", action="store_true", help="仅查看提示词，保留现有验收版本")
    redraw = commands.add_parser("redraw-group", help="退回本组待传图，暂停旧版发送")
    redraw.add_argument("project")
    redraw.add_argument("input_id")
    redraw.add_argument("--reason", required=True)
    generation = commands.add_parser("record-generation", help="把本次生成编号绑定到实际输出的 PNG")
    generation.add_argument("project")
    generation.add_argument("input_id")
    generation.add_argument("generation_id")
    generation.add_argument("file", type=Path)
    accept = commands.add_parser("accept-group", help="登记并保存已验收的分组成图")
    accept.add_argument("project")
    accept.add_argument("input_id")
    accept.add_argument("file", type=Path)
    accept.add_argument("--face-review", type=Path, help="本组人物与项目定脸的目视验收 JSON")
    accept.add_argument("--text-review", type=Path, help="最终 PNG 的逐处文字抄录及语言验收 JSON")
    accept.add_argument("--no-deliver", action="store_true", help="核验输入并归档 PNG，仅返回本地验收记录")
    correction = commands.add_parser("correct-confirmed-face", help="结轮后按旧主图和本稿摘要修正已确认的单人人物")
    for name in ("project", "run", "asset", "sha256"):
        correction.add_argument(name)
    correction.add_argument("file", type=Path)
    correction.add_argument("--face-review", type=Path, required=True)
    send_groups = commands.add_parser("deliver-groups", help="匹配当前派单并回传已验收的分组成图")
    send_groups.add_argument("project")
    send_groups.add_argument("run")
    send_groups.add_argument("--image", action="append", metavar="ASSET_ID=SHA256",
                             help="只交付指定代表项和验收摘要，可重复传入")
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
    for builder in (staged_prompt, prompt):
        builder.add_argument("--text-review", type=Path, help="本次道具或场景原文与目标语言文案 JSON")
        builder.add_argument("--json", action="store_true", help="返回提示词及本次生成编号")
        builder.add_argument("--costume-review", type=Path, help="本轮人形角色生成前的服饰对照 JSON")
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
    frames = commands.add_parser("candidate-frames", help="读取本轮资产的候选原帧、画面位置和备注")
    for field in ("project", "run", "asset"):
        frames.add_argument(field)
    reviewed = commands.add_parser("record-identity-review", help="登记本轮原片复查观察并安排下次复查")
    for field in ("project", "run", "asset", "digest", "observation"):
        reviewed.add_argument(field)
    start = commands.add_parser("start", help="持有本轮独占锁至输入换行或关闭会话")
    start.add_argument("project")
    start.add_argument("run")
    start.add_argument("--no-deliver", action="store_true", help="只领取和持锁；本轮记录审批阻塞后自动释放")
    for name in ("resume-uploads", "verify-uploads"):
        command = commands.add_parser(name)
        command.add_argument("project")
        command.add_argument("run")
        if name == "resume-uploads":
            command.add_argument("--review-ticket")
            command.add_argument("--pending-only", action="store_true", help="仅核对和续传已经登记的未决上传")
        else:
            command.add_argument("--asset", action="append", help="只核对指定代表项和全部关联成员，可重复")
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
    if args.cmd == "correct-confirmed-face" and not (args.env == "prod" and args.assigned_run):
        parser.error("须使用原正式服派单窗口办理结轮修图")
    casting_commands = {"cast-inventory", "face-options", "face-choice", "record-generation"}
    if args.env == "prod" and args.cmd in casting_commands and not args.assigned_run:
        parser.error("正式服须通过 --assigned-run 操作本轮选角与生成记录")
    if args.cmd == "record-denial":
        runs = ROOT / settings[args.env]["runs_directory"]
        assignment = Assignment(runs, args.project, args.assigned_run or args.run)
        assignment.check_owner(args.env)
        if args.run not in (assignment.seed, assignment.current_run(args.env)):
            parser.error("拒绝记录须对应原窗口的原始或生效轮次")
        folder = assignment.folder.parent / args.run
        decision = read_record(args.file)
        source = repaint_approval.source_id(decision)
        if not source or source[0] != os.environ.get("CODEX_THREAD_ID"):
            parser.error("决定出处必须能定位到原执行窗口中的命令审批")
        result = repaint_approval.record_denial(folder, args.env, args.project, args.run, decision)
        print(json.dumps(result, ensure_ascii=False))
        return
    if args.cmd == "dispatch-settings":
        if args.assigned_run:
            parser.error("dispatch-settings 无需派单前缀")
        result = dispatch_settings(ROOT / settings[args.env]["runs_directory"], args.env)
        print(json.dumps({**result, "maxActiveProjects": MAX_ACTIVE_PROJECTS}, ensure_ascii=False))
        return
    if args.cmd == "dispatch-context":
        if args.assigned_run:
            parser.error("dispatch-context 无需派单前缀")
        runs = ROOT / settings[args.env]["runs_directory"]
        effective = Assignment(runs, args.project, args.run).current_run()
        print(json.dumps(dispatch_context(runs, args.env, args.project, args.run, effective), ensure_ascii=False))
        return
    if args.cmd == "window-review":
        if args.assigned_run:
            parser.error("window-review 无需派单前缀")
        print(json.dumps(repaint_approval.window_review(args.thread_id), ensure_ascii=False))
        return
    if args.env == "prod":
        if args.cmd in {"start", "accept-group"}:
            args.no_deliver = True
        elif args.cmd == "resume-uploads":
            args.pending_only = True
    scoped_commands = {"claim", "claim-status", "prepare-links", "start", "task-inputs", "review-video", "candidate-frames", "record-identity-review", "group-inputs",
                       "group-prompt", "redraw-group", "accept-group", "deliver-groups", "resume-uploads", "verify-uploads", "stage-review-batch"} | casting_commands
    scoped_commands.update({"correct-confirmed-face", "render-prompt"})
    if args.assigned_run or args.cmd in {"capture-dispatch", "assigned-task"}:
        if args.env != "prod" or (args.assigned_run and args.cmd not in scoped_commands):
            parser.error("该命令不在正式服已派单执行范围内")
        if args.assigned_run and args.cmd == "deliver-groups" and not args.image:
            parser.error("已派单窗口批量回传必须逐项列出 --image ASSET_ID=SHA256")
        assignment = Assignment(ROOT / settings["prod"]["runs_directory"], args.project,
                                args.assigned_run or args.run)
        if args.cmd == "assigned-task":
            snapshot = assignment.snapshot()
            batch_source = repaint_handoff.batch_review_source(assignment.folder, assignment.check_owner())
            if batch_source:
                snapshot["batchReviewSource"] = batch_source
            snapshot["windowReview"] = repaint_approval.window_review(os.environ.get("CODEX_THREAD_ID"))
            snapshot["projectInstructions"] = dispatch_context(assignment.runs, args.env, args.project,
                                                               assignment.seed, assignment.current_run())["projectInstructions"]
            print(json.dumps(snapshot, ensure_ascii=False))
            return
        if args.cmd == "capture-dispatch":
            queue = Queue(configuration("prod"))
            if queue.base != settings["prod"]["assigned_api_base"]:
                parser.error("取材地址与登记的正式服 API 地址不符")
            detail = queue.request("/projects/" + assignment.project)
            print(json.dumps(assignment.capture(detail), ensure_ascii=False))
            return
        snapshot = assignment.snapshot()
        if args.cmd == "render-prompt" and (not snapshot.get("readableTextReview")
                or assigned_members(snapshot).get(args.asset, {}).get("type") not in {"scene", "prop"}):
            parser.error("正式派单的该资产请使用 group-prompt")
        if args.cmd in casting_commands and artwork.artwork_version(snapshot) != 2:
            parser.error("本轮绑定旧版转绘规则")
        queue = AssignedQueue(configuration("prod"), assignment, args.cmd, snapshot)
        problem = queue.assignment_problem(args.project, assignment.seed)
        if problem:
            raise ValueError(f"项目执行窗口不匹配 {problem}")
        if artwork.drawing_paused(queue, args.project):
            raise ValueError("该项目的按组转绘已暂停")
        expected_run = assignment.current_run()
        if getattr(args, "run", expected_run) != expected_run:
            raise ValueError("命令轮次与实际派单不符")
        for field in ("file", "plan", "face_review", "design", "costume_review", "text_review"):
            path = getattr(args, field, None)
            if path is not None and not any(path.resolve().is_relative_to(base.resolve()) for base in (
                    assignment.folder, queue.workdir(args.project, expected_run),
                    artwork.artwork_folder(queue, args.project).parent)):
                raise ValueError("输入文件须保存在本项目的派单或准备目录中")
        if args.cmd == "prepare-links":
            plan = read_record(args.plan)
            if plan.get("runId") != assignment.seed or not args.repaint:
                raise ValueError("正式服派单归组需绑定原始轮次并登记转绘")
            planned = {asset for group in plan["groups"] for asset in artwork.member_ids(group["assetIds"])}
            if planned != queue.original.keys():
                raise ValueError("归组方案必须覆盖原始派单的全部成员")
            # regroup reconciles a lost POST response against the persisted batch.
        else:
            task = queue.detail(args.project)
            if queue.claim_protocol and task.get("status") in (1, 4) and args.cmd not in {"claim", "claim-status", "start"}:
                repaint_claim.claimed_for_grouping(queue, args.project, assignment.seed, task)
    else:
        queue = Queue(configuration(args.env))
    ticket = getattr(args,"review_ticket",None)
    if ticket is not None:
        if args.env!="prod" or not re.fullmatch(r"[0-9a-f]{32}\.[0-9a-f]{64}",ticket):
            parser.error("需要正式服重绘清单中的有效通知凭证")
        queue.review_ticket = ticket
    if args.cmd == "poll":
        result = queue.pending()
    elif args.cmd in ("claim", "claim-status"):
        if not queue.claim_protocol:
            parser.error("该轮未启用领取协议；正式服须在绑定窗口使用 --assigned-run")
        if args.cmd == "claim":
            result = repaint_claim.claim(queue, args.project, args.run)
        else:
            _, record = repaint_claim.saved(queue, args.project, args.run)
            result = repaint_claim.public(repaint_claim.inspect(queue, args.project, args.run, record))
    elif args.cmd == "transfer-round":
        if args.env != "prod" or queue.base != settings["prod"]["assigned_api_base"]:
            parser.error("交接只适用于登记的正式服地址")
        assignment = Assignment(queue.runs_dir, args.project, args.run)
        result = repaint_handoff.transfer(queue, assignment, args.previous_thread, args.new_thread,
                                         args.manifest, args.sha256)
    elif args.cmd == "stage-review-batch":
        if not args.assigned_run or not queue.batch_preparation:
            parser.error("须由已移交本轮的窗口通过 --assigned-run 归档")
        result = repaint_handoff.stage_artwork(queue, args.manifest)
    elif args.cmd == "begin-preparation":
        result = artwork.begin_preparation(queue, args.project)
    elif args.cmd == "prepare-links":
        if not args.assigned_run:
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
        result = artwork.group_inputs(queue, args.project, retry_reads=args.retry_reads)
    elif args.cmd == "cast-inventory":
        result = artwork.casting.appearances(queue, args.project)
    elif args.cmd == "face-options":
        result = artwork.casting.options(queue, args.project, args.input_id, category=args.category,
                                         page=args.page, refresh=args.refresh)
    elif args.cmd == "face-choice":
        result = artwork.casting.choose(queue, args.project, args.input_id, key=args.key,
                                        categories=args.category, reason=args.reason, catalog_id=args.catalog_id,
                                        market=read_record(args.market_look) if args.market_look else None)
    elif args.cmd == "redraw-group":
        result = artwork.redraw_group(queue, args.project, args.input_id, args.reason)
    elif args.cmd == "group-prompt":
        result = artwork.artwork_prompt(queue, args.project, args.input_id, args.design.read_text(encoding="utf-8-sig"),
                                        args.reference_asset, costume_review=read_record(args.costume_review) if args.costume_review else None,
                                        text_review=read_record(args.text_review) if args.text_review else None,
                                        structured=args.json, preview=args.preview)
        if not args.json:
            print(result)
            return
    elif args.cmd == "record-generation":
        result = artwork.record_generation(queue, args.project, args.input_id, args.generation_id, args.file)
    elif args.cmd == "accept-group":
        result = artwork.accept_artwork(queue, args.project, args.input_id, args.file, args.face_review,
                                        text_review=args.text_review,
                                        deliver_ready=not args.no_deliver)
    elif args.cmd == "correct-confirmed-face":
        queue.delivery_images = {args.asset: args.sha256}
        result = artwork.correct_confirmed_face(queue, args.project, args.run, args.asset, args.sha256, args.file, args.face_review)
    elif args.cmd == "deliver-groups":
        images = None
        if args.image:
            images = {}
            for entry in args.image:
                asset, separator, digest = entry.partition("=")
                if not separator or not asset or asset in images or not re.fullmatch("[0-9a-f]{64}", digest):
                    parser.error("--image 需要唯一的代表资产 ID 和 64 位小写 SHA-256")
                images[asset] = digest
        if args.assigned_run:
            queue.delivery_images = images
        queue.check_write_hold(args.project, args.run)
        result = artwork.deliver_groups(queue, args.project, args.run, images=images)
        dispatch_path = queue.workdir(args.project, args.run) / "dispatch.json"
        dispatch = read_record(dispatch_path) if dispatch_path.is_file() else {}
        if repaint_handoff.transfer_info(dispatch):
            result["batchVerification"] = verify_uploads(queue, args.project, args.run,
                batch=repaint_handoff.load_batch(dispatch_path.parent, dispatch),
                batch_id=dispatch["runTransfer"]["batchId"])
    elif args.cmd == "clean-cache":
        result = clean_cache(queue, args.apply)
    elif args.cmd == "start":
        if not sys.stdin.isatty():
            parser.error("start 需要持续打开的交互终端")
        reason = None
        with queue.start(args.project, args.run, deliver_ready=not args.no_deliver) as lease:
            print(json.dumps(lease), flush=True)
            if lease["working"]:
                if args.no_deliver:
                    reason = repaint_approval.wait_for_release(queue.workdir(args.project, args.run), args.env,
                                                               args.project, args.run, sys.stdin.fileno(),
                                                               destination=getattr(queue, "base", None),
                                                               check_work=lambda records: queue.approval_work(
                                                                   args.project, queue.detail(args.project), records).get("hold"))
                else:
                    sys.stdin.readline()
        if reason == "awaiting-admin-review":
            print(json.dumps({"released": True, "projectId": args.project, "runId": args.run, "reason": reason}),
                  flush=True)
        return
    elif args.cmd == "task":
        result = queue.detail(args.project)
    elif args.cmd == "task-inputs":
        result = queue.task_inputs(args.project, args.run)
    elif args.cmd == "render-prompt":
        result = queue.group_prompt(args.project, args.run, args.asset, args.design.read_text(encoding="utf-8-sig"),
                                    text_review=read_record(args.text_review) if args.text_review else None,
                                    costume_review=read_record(args.costume_review) if args.costume_review else None,
                                    structured=args.json)
        if not args.json:
            print(result)
            return
    elif args.cmd == "review-video":
        result = review(queue, args.project, args.run, args.asset, args.whole_episode)
    elif args.cmd == "record-identity-review":
        result = queue.record_identity_review(args.project, args.run, args.asset, args.digest, args.observation)
    elif args.cmd == "candidate-frames":
        task = queue.detail(args.project)
        if task.get("runId") != args.run or not any(args.asset in i["memberIds"] for i in task["items"]):
            raise ValueError("候选帧资产不在指定轮次中")
        result = queue.candidate_frames(args.project, args.asset)
    elif args.cmd == "resume-uploads":
        queue.check_write_hold(args.project, args.run)
        result = resume_uploads(queue, args.project, args.run)
        if "deferred" not in result and not result.get("reconciliationBlocked") and not args.pending_only:
            delivery = artwork.auto_deliver(queue, args.project, args.run, skip_pending=True)
            if delivery is not None:
                result["delivery"] = delivery
    elif args.cmd == "verify-uploads":
        folder = queue.workdir(args.project, args.run)
        dispatch = read_record(folder / "dispatch.json") if (folder / "dispatch.json").is_file() else {}
        if repaint_handoff.transfer_info(dispatch):
            batch = repaint_handoff.load_batch(folder, dispatch)
            if args.asset is not None and set(args.asset) != {group["assetId"] for group in batch["groups"]}:
                parser.error("移交批次须核验整份清单")
            result = verify_uploads(queue, args.project, args.run, batch=batch, batch_id=dispatch["runTransfer"]["batchId"])
        else:
            result = verify_uploads(queue, args.project, args.run, asset_ids=args.asset)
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
