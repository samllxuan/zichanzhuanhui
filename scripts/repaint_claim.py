"""Persistent, run-bound credentials for the platform's exclusive claim API."""
from hashlib import sha256
from urllib.parse import quote
from uuid import uuid4

if __package__:
    from .repaint_costume import project_palette, uses_look_review
    from .repaint_cleanup import read_record
    from .repaint_delivery import PlatformError, write_record
    from .repaint_lock import acquire
else:
    from repaint_costume import project_palette, uses_look_review
    from repaint_cleanup import read_record
    from repaint_delivery import PlatformError, write_record
    from repaint_lock import acquire


def route(project, run):
    return "/repaint/projects/{}/runs/{}/claim".format(quote(project, safe=""), quote(run, safe=""))


def saved(queue, project, run):
    folder = queue.workdir(project, run)
    paths = [folder / "claim.json", *folder.parent.glob("*/claim.json")]
    for path in dict.fromkeys(paths):
        if path.is_file():
            record = read_record(path)
            if ((record["environment"], record["projectId"], record["seed"]) !=
                    (queue.environment, project, path.parent.name)):
                raise ValueError("本地领取记录归属不符")
            if run in record["runs"] and not record.get("released"):
                return path, record
    return folder / "claim.json", {}


def proof(record):
    return {"X-Repaint-Claim-Token": record["claimToken"]} if record.get("claimToken") else {}


def inspect(queue, project, run, record):
    reply = queue.request(route(project, run), protocol_headers=proof(record))
    if reply.get("runId") != run or reply.get("status") not in (1, 2, 3, 4):
        raise ValueError("领取归属回读的轮次或状态不符")
    return reply


def public(reply):
    return {k: reply.get(k) for k in ("runId", "status", "claimId", "operator", "owned")}


def owned(queue, project, run):
    _, record = saved(queue, project, run)
    reply = inspect(queue, project, run, record)
    if not record.get("claimToken") or reply.get("owned") is not True or not reply.get("claimId"):
        raise ValueError("本机未持有当前轮次的有效领取凭证")
    return reply


def claimed_for_grouping(queue, project, seed, task):
    # The grouping response may have been lost before the new run was saved.
    # Check the live run with the original proof, without adopting it here.
    _, record = saved(queue, project, seed)
    if task.get("status") != 4 or not record.get("claimToken"):
        raise ValueError("请先在原派单窗口 claim，确认已领取后再归组")
    reply = inspect(queue, project, task["runId"], record)
    if reply.get("owned") is not True or not reply.get("claimId") or reply.get("status") != 4:
        raise ValueError("本机未持有当前已领取轮次")


def check_access(queue, project, run):
    if not queue.claim_protocol:
        raise ValueError("当前部署未启用独占领取接口")
    problem = queue.assignment_problem(project, run)
    if problem:
        raise ValueError(f"领取须由本项目执行窗口处理 {problem}")
    folder = queue.workdir(project, run)
    for path in (folder / "scope.json", folder / "dispatch.json",
                 folder.parents[1] / "pre-dispatch" / "artwork" / "scope.json"):
        if path.is_file() and read_record(path).get("hold"):
            raise ValueError("本项目或轮次已暂停")
    queue.check_write_hold(project, run, starting=True)


def claim(queue, project, run):
    check_access(queue, project, run)
    folder = queue.workdir(project)
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "claim.lock").open("a+b") as lock:
        acquire(lock)
        path, record = saved(queue, project, run)
        task = queue.detail(project)
        current = task.get("runId")
        if record and record["operator"] != queue.operator:
            raise ValueError("恢复领取须使用原操作员和平台 Key")
        if record.get("claimToken") and current in record["runs"]:
            ownership = inspect(queue, project, current, record)
            if ownership.get("owned") is True and ownership.get("claimId"):
                return public(ownership)
            if current != run or (task.get("status"), ownership["status"]) != (1, 1):
                raise ValueError("本机未持有当前轮次的有效领取凭证")
            # A released seed can be claimed again only as a new logical request.
            write_record(path, {**record, "released": True})
            record = {}
        if not record or (record.get("conflict") and task.get("status") == 1):
            if task.get("runId") != run or task.get("status") != 1:
                raise ValueError("仅可竞争领取当前待领取轮次")
            path = queue.workdir(project, run) / "claim.json"
            record = {"environment": queue.environment, "projectId": project, "seed": run, "runs": [run],
                      "operator": queue.operator, "requestId": str(uuid4())}
            if uses_look_review(queue):
                project_palette(queue, project, initialize=True)
                record["automaticCostume"] = True
                record["lookReviewVersion"] = 2
            write_record(path, record)
        try:
            reply = queue.request(route(project, record["seed"]), "POST", json={},
                                  protocol_headers={"Idempotency-Key": record["requestId"]}, content_type="application/json")
        except PlatformError as exc:
            if exc.status == 409:
                write_record(path, {**record, "conflict": True})
            raise
        actual = reply.get("runId")
        if not actual or not reply.get("claimToken") or reply.get("status") not in (2, 3, 4):
            raise ValueError("领取响应不完整，保留原请求号供续跑")
        queue.workdir(project, actual)
        record.update(claimToken=reply["claimToken"], runs=list(dict.fromkeys([*record["runs"], actual])))
        write_record(path, record)
        return public(owned(queue, project, actual))


def successor(queue, project, previous, run):
    with (queue.workdir(project) / "claim.lock").open("a+b") as lock:
        acquire(lock)
        path, record = saved(queue, project, previous)
        reply = inspect(queue, project, run, record)
        if reply.get("owned") is not True or reply.get("status") != 4:
            raise ValueError("改组后未能确认新轮次继承原领取凭证")
        if run not in record["runs"]:
            write_record(path, {**record, "runs": [*record["runs"], run]})


def legacy_owner(queue, project, task):
    """Read-only ownership check for a production round whose start response is missing."""
    run = task["runId"]
    if task.get("status") != 3:
        return None
    work = queue.workdir(project, run)
    plan_path = work.parents[1] / "pre-dispatch" / "pending-links.json"
    dispatch_dir = work
    if plan_path.is_file():
        plan = read_record(plan_path)
        if (plan.get("environment"), plan.get("projectId"), plan.get("runId")) == ("prod", project, run):
            dispatch_dir = queue.workdir(project, plan["seed"])
    binding = dispatch_dir / "dispatch.json"
    if not binding.is_file():
        return None
    owner = read_record(binding)
    if ((owner.get("environment"), owner.get("projectId"), owner.get("runId"), owner.get("hostId")) !=
            ("prod", project, dispatch_dir.name, "local") or not owner.get("threadId")):
        return None
    _, claim = saved(queue, project, run)
    intent = work / "start-intent.json"
    if claim.get("conflict") or (intent.is_file() and read_record(intent).get("outcome") == "conflict"):
        return None
    try:
        live = inspect(queue, project, run, claim)
    except PlatformError as exc:
        if exc.status in (401, 403, 404, 405, 409):
            return None
        raise
    if live["status"] != 3:
        return None
    evidence = {"threadId": owner["threadId"], "seed": dispatch_dir.name}
    if live.get("claimId") or claim.get("claimToken"):
        if (live.get("owned") is True and live.get("claimId") and claim.get("claimToken")
                and claim.get("claimId", live["claimId"]) == live["claimId"]):
            return {**evidence, "claimId": live["claimId"]}
        return None
    # Only an explicit unclaimed response permits checking historical upload proof.
    if live.get("owned") is not False or "claimId" not in live:
        return None
    for item in task.get("items", []):
        if item.get("done") is not True:
            continue
        asset = item["assetId"]
        name = sha256(asset.encode()).hexdigest() + ".json"
        path, verified = work / "upload-acks" / name, work / "upload-verified" / name
        if not path.is_file() or not verified.is_file():
            continue
        try:
            ack, state = read_record(path), read_record(verified)
        except (ValueError, OSError):
            continue  # Another independently verified upload may still establish the original owner.
        receipt = ack.get("receipt") or {}
        if not isinstance(receipt, dict) or type(state.get("attempts")) is not int:
            continue
        variant = item.get("variantId")
        if (variant and item.get("currentVariantId") == variant == state.get("verifiedVariantId") == receipt.get("variantId")
                and ack.get("assetId") == receipt.get("assetId") == state.get("assetId") == asset
                and receipt.get("done") is True and receipt.get("runId") == state.get("runId") == run
                and state.get("projectId") == project and state.get("capturedBeforeUpload") is True
                and state.get("attempts", 0) > 0 and not ack.get("recoveredFromReadback")
                and ack.get("sha256") and state.get("sha256") == ack["sha256"]):
            return {**evidence, "ackAssetId": asset}
    return None
