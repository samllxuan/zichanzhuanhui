"""Scope scheduled production work to its original dispatch and verified successors."""
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
from urllib.parse import quote
from uuid import UUID

if __package__:
    from . import repaint_handoff
    from .repaint_settings import artwork_version, look_review_version
    from .repaint_artwork import digest_record
    from .repaint_cleanup import read_record
    from .repaint_delivery import check_scope, member_ids, write_record
    from .repaint_lock import acquire
else:
    import repaint_handoff
    from repaint_settings import artwork_version, look_review_version
    from repaint_artwork import digest_record
    from repaint_cleanup import read_record
    from repaint_delivery import check_scope, member_ids, write_record
    from repaint_lock import acquire


def checked_id(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError("正式派单需要完整的小写 UUID")
    return value


def authorization_ids(source):
    ids = {}
    for key in ("authorizationThreadId", "authorizationTurnId", "authorizationUserItemId",
                "authorizationProposalTurnId"):
        value = source.get(key)
        if key == "authorizationProposalTurnId" and not value:
            continue
        try:
            checked_id(value)
        except ValueError as exc:
            raise ValueError(f"授权出处缺少有效的 {key}") from exc
        ids[key] = value
    return ids


def dispatch_settings(runs, environment):
    deployment = runs / ".dispatch" / "scheduler.json"
    config = read_record(deployment) if deployment.exists() else {}
    if config and config.get("environment") != environment:
        raise ValueError("调度配置归属与当前环境不符")
    source = config.get("standingAuthorization")
    if source:
        authorization_ids(source)
    return {"environment": environment, "standingAuthorization": source, "handoff": config.get("handoff"),
            "artworkVersion": artwork_version(config), "lookReviewVersion": look_review_version(config),
            "readableTextReview": (environment == "prod" and artwork_version(config) == 2
                                   and config.get("readableTextReview") is True),
            "groupMarketReview": (environment == "prod" and look_review_version(config) == 2
                                  and config.get("groupMarketReview") is True),
            "individualMarketReview": (environment == "prod" and artwork_version(config) == 2
                                       and look_review_version(config) == 2 and config.get("individualMarketReview") is True),
            "claimBeforeGrouping": config.get("claimBeforeGrouping") is True}


def dispatch_context(runs, environment, project, run, effective=None):
    """Read deployment provenance and only this project's applicable instructions."""
    checked_id(project)
    checked_id(run)
    rounds = [run]
    if effective and effective != run:
        rounds.append(checked_id(effective))
    source = dispatch_settings(runs, environment)["standingAuthorization"]
    path = runs / project / "dispatch-instructions.json"
    rules = []
    if path.exists():
        local = read_record(path)
        if (local.get("environment"), local.get("projectId")) != (environment, project):
            raise ValueError("项目专项要求的环境或项目 ID 不符")
        rules.extend(local.get("allRuns", []))
        for rid in rounds:
            rules.extend(local.get("runs", {}).get(rid, []))
        if any(not isinstance(r, dict) or not isinstance(r.get("instruction"), str)
               or not r["instruction"].strip() for r in rules):
            raise ValueError("项目专项要求格式不完整")
    return {"environment": environment, "projectId": project, "runId": run,
            "standingAuthorization": source, "projectInstructions": rules}


def members(task):
    rows = {}
    for item in task["items"]:
        ids = member_ids(item["memberIds"])
        if item["assetId"] not in ids or any(i in rows for i in ids):
            raise ValueError("派单成员重复或缺少代表项")
        rows.update((i, item) for i in ids)
    if not rows or task["total"] != len(task["items"]):
        raise ValueError("派单清单不完整")
    return rows


@dataclass(frozen=True)
class Assignment:
    runs: Path
    project: str
    seed: str

    def __post_init__(self):
        checked_id(self.project)
        checked_id(self.seed)

    @property
    def folder(self):
        return self.runs / self.project / "auto" / self.seed

    def capture(self, detail):
        task = detail.get("repaintTask") or {}
        if ((detail.get("projectId"), detail.get("repaintStatus"), task.get("runId"), task.get("status"),
             task.get("done")) != (self.project, 1, self.seed, 1, 0)
                or any(i.get("done") is not False for i in task.get("items", []))):
            raise ValueError("只登记正式服当前待领取且零交付的原始派单")
        ids = members(task)
        record = {"environment": "prod", "projectId": self.project, "runId": self.seed, "task": task}
        path = self.folder / "dispatch-inputs.json"
        self.folder.mkdir(parents=True, exist_ok=True)
        with (self.folder / "dispatch-inputs.lock").open("a+") as lock:
            acquire(lock)
            if path.exists():
                previous = read_record(path)
                original = members(previous["task"])
                if (previous.get("environment"), previous.get("projectId"), previous.get("runId")) != (
                        "prod", self.project, self.seed) or set(original) != set(ids) or any(
                            (original[a]["assetId"], original[a].get("type"), original[a].get("currentVariantId"))
                            != (ids[a]["assetId"], ids[a].get("type"), ids[a].get("currentVariantId")) for a in ids):
                    raise ValueError("本轮已登记的成员、代表、类型或主图发生变化")
            else:
                deployment = dispatch_settings(self.runs, "prod")
                record["artworkVersion"] = deployment["artworkVersion"]
                record["lookReviewVersion"] = deployment["lookReviewVersion"]
                if deployment["readableTextReview"]:
                    record["readableTextReview"] = True
                    record["textTargetLanguage"] = task.get("targetLanguage") or detail.get("targetLanguage")
                if deployment["groupMarketReview"]:
                    record["groupMarketReview"] = True
                if deployment["individualMarketReview"]:
                    record["individualMarketReview"] = True
                    record["sceneScopedCostume"] = True
                    record["individualMarketBrief"] = {k: task.get(k) or detail.get(k) for k in
                                                       ("targetCountry", "targetEra", "sourceEra", "costumeLocalization")
                                                       if task.get(k) or detail.get(k)}
                record["claimBeforeGrouping"] = deployment["claimBeforeGrouping"]
                write_record(path, record)
        return {"projectId": self.project, "runId": self.seed, "members": len(ids), "path": str(path)}

    def check_owner(self, environment="prod"):
        dispatch = read_record(self.folder / "dispatch.json")
        caller = os.environ.get("CODEX_THREAD_ID")
        if not caller or (dispatch.get("environment"), dispatch.get("projectId"), dispatch.get("runId"),
                          dispatch.get("threadId")) != (environment, self.project, self.seed, caller):
            raise ValueError("派单尚未绑定到本执行窗口")
        scope_path = self.folder / "scope.json"
        if scope_path.exists():
            scope = read_record(scope_path)
            if (scope.get("hold") or scope.get("projectId", self.project) != self.project
                    or scope.get("runId", self.seed) != self.seed):
                raise ValueError("原始派单已暂停或范围不符")
        return dispatch

    def snapshot(self):
        dispatch = self.check_owner()
        record = read_record(self.folder / "dispatch-inputs.json")
        if (record.get("environment"), record.get("projectId"), record.get("runId"),
                record["task"].get("runId")) != ("prod", self.project, self.seed, self.seed):
            raise ValueError("取材快照与原始派单不符")
        task = record["task"]
        # These are pointers to the human message for independent review.
        # They do not authorize an operation or clear a previous denial.
        try:
            ids = authorization_ids(dispatch)
            source = {"threadId": ids["authorizationThreadId"], "turnId": ids["authorizationTurnId"],
                      "userMessageId": ids["authorizationUserItemId"]}
            if "authorizationProposalTurnId" in ids:
                source["proposalTurnId"] = ids["authorizationProposalTurnId"]
        except (KeyError, ValueError):
            source = None
        return {**task, "authorizationSource": source, "artworkVersion": artwork_version(record),
                "lookReviewVersion": look_review_version(record),
                "readableTextReview": record.get("readableTextReview") is True,
                "textTargetLanguage": record.get("textTargetLanguage"),
                "groupMarketReview": record.get("groupMarketReview") is True,
                "individualMarketReview": record.get("individualMarketReview") is True,
                "sceneScopedCostume": record.get("sceneScopedCostume") is True,
                "individualMarketBrief": record.get("individualMarketBrief", {}),
                "claimBeforeGrouping": record.get("claimBeforeGrouping") is True}

    def current_run(self, environment="prod"):
        dispatch = self.folder / "dispatch.json"
        if environment == "prod" and dispatch.is_file() and read_record(dispatch).get("runTransfer"):
            return self.seed  # A round-only transfer never delegates a successor.
        journal = self.folder.parents[1] / "pre-dispatch" / "pending-links.json"
        if journal.exists():
            record = read_record(journal)
            if (record.get("environment"), record.get("projectId"), record.get("seed")) == (
                    environment, self.project, self.seed):
                return checked_id(record["runId"])
        return self.seed

    def check_task(self, task, original, *, claim_protocol=False):
        states = (1, 2, 3, 4) if claim_protocol else (1, 2, 3)
        if task.get("runId") != self.current_run() or task.get("status") not in states:
            raise ValueError("正式服当前轮次与派单或改组回执不一致")
        self.check_members(task, original)

    def reconciled_withdrawals(self, original):
        path = self.folder / "withdrawn-items.json"
        if not path.is_file():
            return set()
        note = read_record(path)
        removed = set(member_ids(note["withdrawn"]))
        if ((note.get("environment"), note.get("projectId"), note.get("runId")) != ("prod", self.project, self.seed)
                or self.current_run() != self.seed or not removed or not removed < original.keys()
                or note.get("originalDigest") != digest_record(original)
                or set(member_ids(note["retained"])) != original.keys() - removed
                or any(member_ids(original[a]["memberIds"]) != [a] for a in removed)):
            raise ValueError("撤项对账与本轮原始单项快照不一致")
        return removed

    @staticmethod
    def check_members(task, original):
        live = members(task)
        if live.keys() != original.keys() or any(live[a].get("type") != original[a].get("type") for a in live):
            raise ValueError("正式服当前成员或类型与派单快照不一致")

    def check_request(self, command, original, path, method, kwargs, *, images=None, claim_protocol=False,
                      observed_run=None):
        root = "/projects/" + quote(self.project, safe="")
        if method == "GET" and command in {"candidate-frames", "record-identity-review", "group-prompt"} and path.startswith(root + "/assets/"):
            asset, _, suffix = path[len(root + "/assets/"):].partition("/")
            if asset in original and suffix == "candidate-frames":
                return
        if method == "GET" and (path in (root, root + "/assets", root + "/episodes")
                                or path.startswith(root + "/assets/") and path[len(root + "/assets/"):] in original):
            return
        dispatch_record = self.check_owner()
        run = self.current_run()
        if command == "correct-confirmed-face" and path.startswith(root + "/assets/"):
            asset, _, suffix = path[len(root + "/assets/"):].partition("/")
            if asset in original and asset in (images or {}) and suffix == "candidates":
                if method == "GET":
                    return
                token = kwargs.get("protocol_headers", {}).get("X-Repaint-Correction-Token")
                data = kwargs.get("data")
                if (method == "POST" and isinstance(token, str) and token and isinstance(data, bytes)
                        and data.startswith(b"\x89PNG\r\n\x1a\n") and hashlib.sha256(data).hexdigest() == images[asset]
                        and kwargs.get("params") == {"setAsPrimary": "true"}):
                    check_scope(self.folder, self.project, self.seed, original[asset])
                    check_scope(self.folder.parent / run, self.project, run, original[asset])
                    return
        if method == "GET" and path == f"/repaint{root}/runs/{run}/claim":
            return
        body = kwargs.get("json", {})
        if claim_protocol:
            if (method == "GET" and command == "prepare-links" and observed_run
                    and path == f"/repaint{root}/runs/{observed_run}/claim"):
                return
            if (method == "POST" and command == "claim" and run == self.seed
                    and path == f"/repaint{root}/runs/{self.seed}/claim" and body == {}):
                request_id = read_record(self.folder / "claim.json")["requestId"]
                if kwargs.get("protocol_headers") == {"Idempotency-Key": request_id} and UUID(request_id).version == 4:
                    return
            if (method == "DELETE" and command == "prepare-links" and path.startswith(root + "/asset-links/")
                    and kwargs.get("protocol_headers", {}).get("X-Repaint-Run-Id") == run):
                for asset in original:
                    if path == root + "/asset-links/" + quote(asset, safe=""):
                        check_scope(self.folder, self.project, self.seed, original[asset])
                        return
        if method == "PATCH" and command == "start" and path == root:
            expected = {"repaintStatus": 3, "runId": run}
            if claim_protocol:
                token = body.get("manifestToken")
                if not isinstance(token, str) or not token:
                    raise ValueError("持证开工需要本轮清单核验值")
                expected["manifestToken"] = token
            if body == expected:
                return
        if (method == "POST" and command == "prepare-links" and path == root + "/asset-links"
                and set(body) == {"groups", "dryRun", "runId"} and type(body["dryRun"]) is bool
                and body["runId"] == run):
            for group in body["groups"]:
                for asset in member_ids(group["assetIds"]):
                    if asset not in original:
                        raise ValueError("关联包含原始派单以外的成员")
                    check_scope(self.folder, self.project, self.seed, original[asset])
            return
        prefix = f"/repaint{root}/runs/{run}/assets/"
        if (method == "POST" and command in {"deliver-groups", "resume-uploads"}
                and path.startswith(prefix) and path.endswith("/candidates")
                and kwargs.get("params") == {"setAsPrimary": "true"}):
            asset = path[len(prefix):-len("/candidates")]
            data = kwargs.get("data")
            if asset in original and isinstance(data, bytes) and data.startswith(b"\x89PNG\r\n\x1a\n"):
                digest = hashlib.sha256(data).hexdigest()
                if command == "deliver-groups" and (images or {}).get(asset) != digest:
                    raise ValueError("回传资产或 PNG 摘要不在命令指定的范围内")
                check_scope(self.folder, self.project, self.seed, original[asset])
                work = self.runs / self.project / "auto" / run
                bound = read_record(work / "pre-dispatch-links.json")
                if (bound.get("environment"), bound.get("projectId"), bound.get("boundRunId"),
                        bound.get("verified")) != ("prod", self.project, run, True):
                    raise ValueError("缺少本轮已核验的分组回执")
                ids = member_ids(bound["dispatchedItems"].get(asset))
                if asset not in ids or not set(ids).issubset(original):
                    raise ValueError("回传目标的成员超出原始派单")
                for i in ids:
                    check_scope(self.folder, self.project, self.seed, original[i])
                check_scope(work, self.project, run, {"type": original[asset]["type"], "memberIds": ids})
                approvals = self.folder.parents[1] / "pre-dispatch" / "artwork" / "approvals"
                transfer = repaint_handoff.transfer_info(dispatch_record)
                if transfer:
                    batch = repaint_handoff.load_batch(self.folder, dispatch_record)
                    target = next((row for row in batch["groups"] if row["assetId"] == asset), None)
                    if not target or target["sha256"] != digest or member_ids(target["memberIds"]) != ids:
                        raise ValueError("正式派单回传须匹配本轮独立批次的代表、成员与 PNG 摘要")
                    approvals = repaint_handoff.batch_preparation_path(self.folder, transfer["batchId"]) / "artwork" / "approvals"
                approval = read_record(approvals / (digest_record(ids) + ".json"))
                if approval.get("memberIds") != ids or approval.get("sha256") != digest:
                    raise ValueError("发往正式服的 PNG 与本组验收摘要不符")
                return
        raise ValueError("操作或目标超出本次正式派单范围")
