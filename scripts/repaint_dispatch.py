"""Create a run from the verified preview when enabled for this deployment."""
import re
from urllib.parse import quote

if __package__:
    from . import repaint_artwork as artwork
    from .repaint_cleanup import read_record
    from .repaint_delivery import PlatformError, member_ids, write_record
    from .repaint_links import check_inventory, current_links
    from .repaint_lock import acquire
    from .repaint_settings import settings
else:
    import repaint_artwork as artwork
    from repaint_cleanup import read_record
    from repaint_delivery import PlatformError, member_ids, write_record
    from repaint_links import check_inventory, current_links
    from repaint_lock import acquire
    from repaint_settings import settings


def requested(queue, project, plan=None):
    folder = artwork.artwork_folder(queue, project)
    path = folder / "request.json"
    if not path.is_file() or not settings.getboolean(queue.environment, "auto_dispatch"):
        return False
    request = read_record(path)
    if request.get("autoDispatch") is not True or not request.get("preparationId"):
        return False
    if plan is not None and request["planKey"] != artwork.plan_key(plan, project, queue.environment):
        return False
    try:
        receipt, _ = artwork.verified_plan(queue, project)
    except (FileNotFoundError, ValueError):
        return False
    return (not receipt.get("afterRunId") and receipt.get("preparationId") == request["preparationId"]
            and artwork.plan_key(receipt, project, queue.environment) == request["planKey"])


def validate_preview(preview, expected):
    if not preview.get("items"):
        raise ValueError(f"平台待派单清单为空：{preview.get('emptyReason') or '未说明原因'}")
    token = preview.get("token")
    if not isinstance(token, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", token):
        raise ValueError("派单预览缺少有效 token")
    actual, items = {}, {}
    for row in preview["items"]:
        members = tuple(member_ids(row["memberIds"]))
        rep = row["assetId"]
        if rep not in members or rep in items or members in actual:
            raise ValueError("派单预览中代表项或成员重复、缺失")
        actual[members] = row["linkGroupId"]
        items[rep] = list(members)
    if actual != expected:
        raise ValueError("派单预览的组号、成员或单项与关联回读不符")
    return token, items


def dispatch_prepared(queue, project, plan=None, *, existing_run=None):
    artwork.check_access(queue, project)
    folder = artwork.artwork_folder(queue, project).parent
    route = "/projects/" + quote(project, safe="")
    runs = "/repaint" + route + "/runs"
    if not requested(queue, project, plan):
        raise ValueError("当前环境或项目缺少已启用且核验通过的自动派单请求")
    with (folder / "links.lock").open("a+") as lock:
        acquire(lock)
        if not requested(queue, project, plan):
            raise ValueError("本次转绘授权或分组已经变化")
        receipt, groups = artwork.verified_plan(queue, project)
        scope = read_record(folder / "intake-scope.json")
        required = set(member_ids(scope["assetIds"]))
        group_ids = receipt.get("verifiedGroupIds", {})
        expected = {tuple(ids): group_ids[ids[0]] for ids in groups if required.intersection(ids)}
        if not required or {asset for ids in expected for asset in ids} != required:
            raise ValueError("本次待交资产与分组覆盖范围不符")
        identity = {"projectId": project, "environment": queue.environment, "preparationId": scope["preparationId"],
                    "planKey": artwork.plan_key(receipt, project, queue.environment)}
        path = folder / "dispatch-request.json"
        state = read_record(path) if path.is_file() else {}
        if any(state.get(key) != value for key, value in identity.items()):
            state = {}
        known_run = state.get("runId") or receipt.get("boundRunId") or existing_run
        if existing_run and known_run != existing_run:
            raise ValueError("原派单已被替换，请核对本次轮次")
        # A conflict is reconciled with project detail before fetching a new preview.
        # Keep the token on transport failure so the scheduler can retry idempotently.
        for attempt in range(2):
            detail = queue.request(route)
            if detail.get("projectId") != project:
                raise ValueError("派单返回了其他项目")
            task = detail.get("repaintTask")
            if task:
                break
            if known_run or detail.get("repaintStatus") != 0:
                raise ValueError("原轮次已撤回或项目已变更，停止派单")
            check_inventory(queue, project, scope)
            try:
                if not state or attempt:
                    token, items = validate_preview(queue.request(runs), expected)
                    state = {**identity, "token": token, "items": items}
                    write_record(path, state)
                artwork.check_access(queue, project)
                reply = queue.request(runs, "POST", content_type="application/json", json={"token": state["token"]})
            except PlatformError as exc:
                if exc.status != 409:
                    raise
                if attempt == 0:
                    continue
                detail = queue.request(route)
                task = detail.get("repaintTask")
                if not task:
                    raise
                break
            known_run = reply.get("runId")
            if not isinstance(known_run, str) or not known_run or reply.get("status") not in (1, 2, 3, 4):
                raise ValueError("派单回执缺少有效轮次，保留原 token 待核")
            state["runId"] = known_run
            write_record(path, state)
            detail = queue.request(route)
            task = detail.get("repaintTask")
            break
        if (detail.get("projectId") != project or not task or not task.get("runId")
                or detail.get("repaintStatus") != task.get("status")
                or (known_run and known_run != task["runId"])):
            raise ValueError("创建回执与当前轮次不一致")
        if task.get("status") not in (1, 3, 4) and not (known_run and task.get("status") == 2):
            raise ValueError("当前轮次不属于这次派单请求")
        real = {i["assetId"]: member_ids(i["memberIds"]) for i in task["items"]}
        if (len(real) != len(expected) or len(task["items"]) != len(real)
                or task.get("total", len(real)) != len(real)
                or any(rep not in ids for rep, ids in real.items())
                or set(map(tuple, real.values())) != set(expected)
                or (state and state["items"] != real)):
            raise ValueError("实际派单清单与本次核验分组或预览不符")
        if not state:
            # Another client created the run before our preview became available.
            for rep, ids in real.items():
                live = current_links(queue, route, rep)
                if live.members != set(ids) or (len(ids) > 1 and live.group != expected[tuple(ids)]):
                    raise ValueError("已存在轮次的实际关联组与本次回读不符")
        artwork.require_dispatch(queue, project, task)
        write_record(path, {**identity, **state, "items": real, "runId": task["runId"]})
        return {"runId": task["runId"], "status": task["status"], "total": len(real)}
