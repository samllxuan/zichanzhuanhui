"""Apply a project's visually reviewed groups before the platform creates its dispatch."""
from urllib.parse import quote
from typing import NamedTuple, Optional

if __package__:
    from . import repaint_costume as costume
    from .repaint_cleanup import read_record
    from .repaint_delivery import member_ids, source_version, write_record
    from .repaint_lock import acquire
else:
    import repaint_costume as costume
    from repaint_cleanup import read_record
    from repaint_delivery import member_ids, source_version, write_record
    from repaint_lock import acquire


def plan_groups(plan, project, environment):
    if plan.get("projectId") != project or plan.get("environment") != environment:
        raise ValueError("关联方案与项目或环境不符")
    if plan.get("afterRunId") is not None and not isinstance(plan["afterRunId"], str):
        raise ValueError("afterRunId 应为已结束轮次的编号")
    groups = plan.get("groups")
    if not isinstance(groups, list) or not groups:
        raise ValueError("缺少已确认的本地分组")
    result, seen = [], set()
    for group in groups:
        ids = member_ids(group["assetIds"])
        if not 1 <= len(ids) <= 200 or seen.intersection(ids):
            raise ValueError("每组需要 1–200 个成员，每项只能归入一组")
        seen.update(ids)
        result.append(ids)
    return result


def intake_sources(inventory):
    return {row["assetId"]: source_version(row["sourceImage"]) for row in inventory["items"]}


def check_inventory(queue, project, scope):
    current = intake_sources(queue.assets(project, repaint_inputs=True))
    if set(current) != set(scope["assetIds"]) or ("sourceVersions" in scope and current != scope["sourceVersions"]):
        raise ValueError("盘点后可转绘资产或原图已变，请重新盘点并复核分组")


def queued_plan(queue, project, status):
    folder = queue.workdir(project).parent / "pre-dispatch"
    path = folder / "plan.json"
    if not path.is_file():
        return None
    try:
        plan = read_record(path)
        if plan.get("runId"):
            return None  # This plan belongs only to a specific pending run.
        groups = plan_groups(plan, project, queue.environment)
        last = folder / "latest.json"
        if last.exists():
            receipt = read_record(last)
            scope_path = folder / "intake-scope.json"
            scope = read_record(scope_path) if scope_path.is_file() else {}
            if (receipt.get("verified") and receipt.get("afterRunId") == plan.get("afterRunId")
                    and receipt.get("preparationId") == scope.get("preparationId")
                    and plan_groups(receipt, project, queue.environment) == groups):
                return None
        after_run = plan.get("afterRunId")
        if status == 0 and after_run is None:
            return {"planPath": str(path)}
        if status == 2 and after_run and queue.detail(project).get("runId") == after_run:
            return {"planPath": str(path)}
    except (ValueError, OSError, KeyError, TypeError) as exc:
        return {"planPath": str(path), "error": str(exc)}
    return None


def check_phase(queue, route, project, after_run):
    detail = queue.request(route)
    task = detail["repaintTask"]
    status = detail["repaintStatus"]
    if detail["projectId"] == project:
        if status == 0 and task is None and after_run is None:
            return
        if (status == 2 and after_run and task and task.get("status") == 2
                and task.get("runId") == after_run):
            return
    raise ValueError("项目或轮次状态已变化，已派单的清单无法在此步骤改组")


class AssetLinks(NamedTuple):
    group: Optional[str]
    members: set
    kind: str
    primary: Optional[str]
    time_of_day: Optional[str]


def current_links(queue, route, asset):
    info = queue.request(route + "/assets/" + quote(asset, safe=""))
    members = set(member_ids(info["linkGroupMembers"])) | {asset}
    group = info["linkGroupId"]
    if info.get("assetId") != asset or (len(members) > 1 and not group):
        raise ValueError(f"{asset} 的平台成员记录不一致")
    return AssetLinks(group, members, info["type"], (info["primaryImage"] or {}).get("variantId"),
                      (info.get("scene") or {}).get("timeOfDay"))


def post_groups(queue, route, groups, dry_run):
    response = queue.request(route + "/asset-links", "POST", content_type="application/json",
                             json={"groups": [{"assetIds": ids} for ids in groups], "dryRun": dry_run})
    actual = sorted(member_ids(row["assetIds"]) for row in response["linked"])
    if response["skipped"] or actual != sorted(groups) or any(row["propagatedAssetIds"] for row in response["linked"]):
        raise ValueError(f"平台未按方案处理关联，请核对回读结果。跳过项 {response['skipped']}")


def split_members(before, groups):
    """Keep the largest part of each old group together; detach members moving to other parts."""
    target = {asset: index for index, ids in enumerate(groups) for asset in ids}
    old_groups = {}
    for asset, state in before.items():
        if state.group:
            old_groups.setdefault(state.group, set()).add(asset)
    detach = []
    for members in old_groups.values():
        if any(before[asset].members != members for asset in members):
            raise ValueError("同一旧关联组各成员的回读不一致，请刷新分组")
        parts = {}
        for asset in sorted(members):
            parts.setdefault(target[asset], []).append(asset)
        keep = max(parts, key=lambda index: len(parts[index]))
        detach.extend(asset for index, assets in parts.items() if index != keep for asset in assets)
    return detach


def prepare_links(queue, project, plan):
    groups = plan_groups(plan, project, queue.environment)
    after_run = plan.get("afterRunId")
    problem = queue.assignment_problem(project, after_run or "pre-dispatch")
    if problem:
        raise ValueError(f"项目执行窗口不匹配 {problem}")
    folder = queue.workdir(project).parent / "pre-dispatch"
    folder.mkdir(parents=True, exist_ok=True)
    route = "/projects/" + quote(project, safe="")
    with (folder / "links.lock").open("a+") as lock:
        acquire(lock)
        check_phase(queue, route, project, after_run)
        scope_path = folder / "intake-scope.json"
        scope = {}
        if scope_path.is_file():
            scope = read_record(scope_path)
            if scope.get("afterRunId") == after_run:
                if scope.get("projectId") != project or scope.get("environment") != queue.environment:
                    raise ValueError("本次盘点范围与项目或环境不符")
                required = set(member_ids(scope.get("assetIds")))
                if not required or required.difference(a for group in groups for a in group):
                    raise ValueError("分组方案尚未覆盖全部待转绘资产")
                if any(required.intersection(ids) and not required.issuperset(ids) for ids in groups):
                    raise ValueError("定妆图交付组包含本次盘点范围外的成员")
                check_inventory(queue, project, scope)
        before = {asset: current_links(queue, route, asset) for ids in groups for asset in ids}
        reviewed_groups = []
        for row, ids in zip(plan["groups"], groups):
            reviewed = {"assetIds": ids}
            if len({before[asset].kind for asset in ids}) != 1:
                raise ValueError("不同类型的资产不能使用同一关联组")
            if queue.environment == "test" and "costumeRequirement" in row:
                if before[ids[0]].kind != "character":
                    raise ValueError("服饰约束仅用于人物造型组")
                reviewed["costumeRequirement"] = costume.requirement_for(row, ids)
            if before[ids[0]].kind == "scene":
                reported = (before[asset].time_of_day for asset in ids)
                times = {value.strip() for value in reported if isinstance(value, str) and value.strip()}
                if len(times) > 1:
                    evidence = row.get("sharedLightingEvidence")
                    if not isinstance(evidence, str) or not evidence.strip():
                        raise ValueError(f"场景组的时段不同（{'、'.join(sorted(times))}），请拆组或记录原片可共用光照的依据 {ids}")
                    reviewed["sharedLightingEvidence"] = evidence.strip()
            reviewed_groups.append(reviewed)
            for asset in ids:
                if before[asset].members.difference(before):
                    raise ValueError(f"请补全 {asset} 原组成员的归属后再拆组")
        additions = [ids for ids in groups if len(ids) > 1 and
                     any(before[asset].members != set(ids) for asset in ids)]
        detach = split_members(before, groups)
        batches = [additions[i:i + 50] for i in range(0, len(additions), 50)]
        # Persist the intended groups before the first write. A retry reads live
        # membership again, including changes committed before a lost response.
        intent = {"projectId": project, "environment": queue.environment, "afterRunId": after_run,
                  "groups": reviewed_groups, "verified": False}
        if scope.get("preparationId") and scope.get("afterRunId") == after_run:
            intent["preparationId"] = scope["preparationId"]
        path = folder / "latest.json"
        previous = read_record(path) if path.exists() else {}
        if (queue.environment == "test" and previous.get("afterRunId") == after_run
                and previous.get("preparationId") == intent.get("preparationId")):
            known = dict((tuple(ids), rule) for ids, rule in costume.requirements(previous))
            for row in reviewed_groups:
                if tuple(row["assetIds"]) in known and "costumeRequirement" not in row:
                    raise ValueError("续跑的造型方案遗漏了已登记的服饰约束")
        if scope.get("preparationId") and scope.get("afterRunId") == after_run:
            intent["artworkVersion"] = scope.get("artworkVersion", 1)
        elif previous and previous.get("afterRunId") == after_run:
            intent["artworkVersion"] = previous.get("artworkVersion", 1)
        else:
            intent["artworkVersion"] = 2 if queue.environment == "test" else 1
        if queue.environment == "test" and intent["artworkVersion"] == 2:
            # Existing scope/receipt records without the flag belong to older rounds.
            if scope.get("preparationId") and scope.get("afterRunId") == after_run:
                policy = scope
            elif previous and previous.get("afterRunId") == after_run:
                policy = previous
            else:
                policy = {"automaticCostume": True, "lookReviewVersion": 2}
            if policy.get("lookReviewVersion") == 2:
                intent["lookReviewVersion"] = 2
            if policy.get("automaticCostume"):
                intent["automaticCostume"] = True
        opening = {a: {"linkGroupId": state.group, "memberIds": sorted(state.members), "primaryVariantId": state.primary}
                   for a, state in before.items()}
        if (previous.get("opening") and previous.get("verified") is False and previous.get("groups") == intent["groups"]
                and previous.get("afterRunId") == after_run and previous.get("preparationId") == intent.get("preparationId")):
            opening = previous["opening"]
            if any(opening[a]["primaryVariantId"] != state.primary for a, state in before.items()):
                raise ValueError("已有操作的资产主图已变化，请核对")
        intent["opening"] = opening
        costume.project_palette(queue, project, initialize=True)
        write_record(path, intent)
        for batch in batches:
            post_groups(queue, route, batch, True)
        touched = set()
        for asset in detach:
            state = current_links(queue, route, asset)
            if state.primary != before[asset].primary or not state.members.issubset(before[asset].members):
                raise ValueError(f"{asset} 的旧组或主图在拆组期间发生变化")
            if len(state.members) > 1:
                check_phase(queue, route, project, after_run)
                queue.request(route + "/asset-links/" + quote(asset, safe=""), "DELETE")
            touched.update(before[asset].members)
        if touched:
            current = dict(before)
            current.update({asset: current_links(queue, route, asset) for asset in sorted(touched)})
            if any(current[asset].members.difference(before) for asset in touched):
                raise ValueError("拆组后出现方案外的成员，请刷新分组")
            additions = [ids for ids in additions if any(current[asset].members != set(ids) for asset in ids)]
        for offset in range(0, len(additions), 50):
            check_phase(queue, route, project, after_run)
            post_groups(queue, route, additions[offset:offset + 50], False)
        closed_changes = {}
        verified_group_ids = {}
        for ids in groups:
            group_ids = set()
            for asset in ids:
                state = current_links(queue, route, asset)
                if state.members != set(ids) or state.primary != before[asset].primary:
                    raise ValueError(f"{asset} 的成员或主图回读不符")
                group_ids.add(state.group)
                if after_run:
                    closed_changes[asset] = {"before": opening[asset], "after": {
                        "linkGroupId": state.group, "memberIds": ids, "primaryVariantId": state.primary}}
            if len(group_ids) != 1:
                raise ValueError(f"{ids} 的平台组号不一致")
            verified_group_ids[ids[0]] = group_ids.pop() if len(ids) > 1 else None
        if "preparationId" in intent:
            check_inventory(queue, project, scope)
        # A dispatch may have been created while we were reading back members.
        check_phase(queue, route, project, after_run)
        if after_run:
            history = queue.workdir(project, after_run) / "post-run-links.json"
            changes = read_record(history) if history.exists() else {}
            for asset, change in closed_changes.items():
                prior = changes.get(asset)
                if prior:
                    if change["before"] not in (prior["before"], prior["after"]):
                        raise ValueError(f"{asset} 的关联调整与上次回读记录不一致")
                    change["before"] = prior["before"]
                changes[asset] = change
            write_record(history, changes)
        receipt = {**intent, "verified": True, "verifiedGroupIds": verified_group_ids}
        write_record(path, receipt)
        result = {"projectId": project, "verified": True, "groups": len(groups), "assets": len(before)}
        if "preparationId" in intent:
            result.update(readyForDispatch=True, preparationId=intent["preparationId"])
        return result


def dispatch_groups(plan, project, environment, task):
    groups = plan_groups(plan, project, environment)
    if task.get("runId") == plan.get("afterRunId"):
        raise ValueError("该轮次早于本次派单前归组")
    owners = {asset: index for index, ids in enumerate(groups) for asset in ids}
    matched, separate, conflicting, seen = [], [], [], set()
    for item in task["items"]:
        rep = item["assetId"]
        members = member_ids(item["memberIds"])
        if rep not in members or seen.intersection(members):
            raise ValueError("平台派单成员重复或缺少代表资产")
        seen.update(members)
        selected = [asset for asset in members if asset in owners]
        if not selected:
            continue
        expected = groups[owners[selected[0]]]
        if members == expected:
            matched.append(rep)
        elif set(members).issubset(expected):
            separate.append(rep)
        else:
            conflicting.append(rep)
    return {"matched": matched, "separatelyDispatched": separate,
            "conflicting": conflicting, "outsideDispatch": sorted(owners.keys() - seen)}


def prepared_dispatch(queue, project, task, *, validate=None):
    run = task["runId"]
    archive = queue.workdir(project, run) / "pre-dispatch-links.json"
    folder = getattr(queue, "batch_preparation", None) or queue.workdir(project).parent / "pre-dispatch"
    latest = folder / "latest.json"
    registered = folder / "plan.json"
    if not archive.exists() and not latest.exists() and not registered.exists():
        if validate:
            validate(queue, project, task)
        return None
    with (folder / "links.lock").open("a+") as lock:
        acquire(lock)
        if validate:
            validate(queue, project, task)
        if archive.exists():
            plan = read_record(archive)
        else:
            plan = read_record(latest) if latest.exists() else {}
            if registered.exists():
                staged = read_record(registered)
                if not plan or (plan.get("boundRunId") and staged.get("afterRunId") == plan["boundRunId"]):
                    plan = {**staged, "verified": False, "boundRunId": None}
            if plan.get("afterRunId") == run or plan.get("boundRunId") not in (None, run):
                return None
            plan_groups(plan, project, queue.environment)
            plan["boundRunId"] = run
            write_record(latest, plan)
            if plan.get("verified"):
                plan["dispatchedItems"] = {i["assetId"]: member_ids(i["memberIds"]) for i in task["items"]}
            write_record(archive, plan)
        return dispatch_groups(plan, project, queue.environment, task)
