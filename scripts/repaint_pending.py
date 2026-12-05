"""Refresh a zero-delivery dispatch using the run-bound asset-links contract."""
from urllib.parse import quote

if __package__:
    from . import repaint_claim
    from . import repaint_artwork as artwork
    from .repaint_cleanup import read_record
    from .repaint_delivery import check_scope_items, member_ids, source_version, write_record
    from .repaint_links import current_links, plan_groups
    from .repaint_lock import acquire
else:
    import repaint_claim
    import repaint_artwork as artwork
    from repaint_cleanup import read_record
    from repaint_delivery import check_scope_items, member_ids, source_version, write_record
    from repaint_links import current_links, plan_groups
    from repaint_lock import acquire


def dispatch_items(task):
    items, seen = {}, set()
    for item in task["items"]:
        ids = tuple(member_ids(item["memberIds"]))
        rep = item["assetId"]
        if rep not in ids or seen.intersection(ids) or item.get("done") is not False:
            raise ValueError("当前派单成员重复、缺少代表或已有交付")
        items[ids] = rep
        seen.update(ids)
    if task.get("status") not in (1, 4) or task.get("done") != 0 or not items or task.get("total") != len(items):
        raise ValueError("仅可刷新待接单且零交付的完整清单")
    return items


def batch_result(reply, batch, previous, total, *, preview, expected_status=1):
    represented = {tuple(member_ids(row["assetIds"])): row for row in reply["linked"]}
    if (reply.get("dryRun") is not preview or reply.get("skipped") != [] or
            reply.get("previousRunId") != previous or not reply.get("runId") or
            (preview and reply["runId"] != previous) or reply.get("status") != expected_status or
            reply.get("done") != 0 or reply.get("total") != total or
            len(represented) != len(reply["linked"]) or set(represented) != set(batch)):
        raise ValueError("改组回执的轮次、成员、跳过项或预计交付数量不符")
    for ids, row in represented.items():
        if row["assetId"] not in ids or not row.get("linkGroupId") or row.get("propagatedAssetIds") != []:
            raise ValueError("改组回执的代表项、组号或主图联动结果异常")
    return {ids: row["assetId"] for ids, row in represented.items()}


def check_pending_successor(task, state, groups):
    """A changed run may be observed for reconciliation, never adopted from a GET."""
    pending = state.get("batch") or {}
    body = pending.get("body") or {}
    requested = [tuple(member_ids(row["assetIds"])) for row in body.get("groups", [])]
    actual = dispatch_items(task)
    expected = {rep: list(ids) for ids, rep in actual.items()}
    if (body.get("runId") != state["runId"] or not 1 <= len(requested) <= 50
            or len(set(requested)) != len(requested) or not set(requested).issubset(groups)
            or not set(requested).issubset(actual) or expected != pending.get("expected")
            or task["total"] != pending.get("total")):
        raise ValueError("平台轮次已变化，当前代表项或成员与未决改组批次不符")


def check_versions(snapshots, rows):
    for asset, snap in snapshots.items():
        row = rows.get(asset)
        if (row is None or (row.get("primaryImage") or {}).get("variantId") != snap["primary"] or
                source_version(row.get("sourceImage")) != snap["source"]):
            raise ValueError(f"{asset} 的原图或主图已变化或不可用")


def check_detached_successor(task, step):
    asset = step["assetId"]
    before = {tuple(ids): rep for rep, ids in step["before"].items()}
    origin = next(ids for ids in before if asset in ids)
    unaffected = {ids: rep for ids, rep in before.items() if ids != origin}
    expected = set(unaffected) | {(asset,), tuple(a for a in origin if a != asset)}
    current = dispatch_items(task)
    if set(current) != expected or any(current[ids] != rep for ids, rep in unaffected.items()):
        raise ValueError("拆组后平台清单与本次移出成员的预期范围不符")


def detach_member(queue, project, route, state, journal):
    step = state["detach"]
    previous, asset = state["runId"], step["assetId"]
    task = queue.detail(project)
    if task.get("status") != 4 or task.get("done") != 0:
        raise ValueError("拆组需要本机持证的零交付轮次")
    current = dispatch_items(task)
    before = {tuple(ids): rep for rep, ids in step["before"].items()}
    origin = next(ids for ids in before if asset in ids)
    rows = {r["assetId"]: r for r in queue.assets(project, repaint_inputs=True)["items"]}
    check_versions(state["snapshots"], rows)
    for run in {state["seed"], previous, task["runId"]}:
        queue.check_write_hold(project, run)
        check_scope_items(queue.workdir(project, run), project, run,
                          ({"memberIds": [a], "type": rows[a]["type"]} for a in origin))
    if task["runId"] == previous:
        if current != before:
            raise ValueError("拆组前清单已发生变化")
        repaint_claim.owned(queue, project, previous)
        _, record = repaint_claim.saved(queue, project, previous)
        reply = queue.request(route + "/asset-links/" + quote(asset, safe=""), "DELETE",
                              protocol_headers={**repaint_claim.proof(record), "X-Repaint-Run-Id": previous})
        task = queue.detail(project)
        if (reply.get("runId", task.get("runId")) != task.get("runId")
                or reply.get("previousRunId", previous) != previous or reply.get("assetId", asset) != asset):
            raise ValueError("拆组回执与平台轮次或成员不符")
    if task["runId"] == previous:
        raise ValueError("拆组后平台清单与本次移出成员的预期范围不符")
    check_detached_successor(task, step)
    repaint_claim.successor(queue, project, previous, task["runId"])
    state["runId"] = task["runId"]
    del state["detach"]
    write_record(journal, state)


def regroup(queue, project, plan, repaint):
    seed = plan.get("runId")
    if queue.environment == "prod":
        plan = dict(plan)
        plan.pop("lookReviewVersion", None)
        if getattr(queue, "assigned_look_review_version", 1) == 2:
            plan["lookReviewVersion"] = 2
    groups = [tuple(ids) for ids in plan_groups(plan, project, queue.environment)]
    if not isinstance(seed, str) or not seed or plan.get("afterRunId"):
        raise ValueError("已派单归组需要当前方案的原始 runId")
    artwork.check_access(queue, project)
    claimed = queue.claim_protocol
    if claimed and queue.environment == "prod":
        task = queue.detail(project)
        if task.get("status") in (1, 4):
            repaint_claim.claimed_for_grouping(queue, project, seed, task)
    elif claimed:
        repaint_claim.claim(queue, project, seed)
    run_folder = queue.workdir(project, seed)
    folder = artwork.artwork_folder(queue, project).parent
    folder.mkdir(parents=True, exist_ok=True)
    route = "/projects/" + quote(project, safe="")
    journal = folder / "pending-links.json"
    with (folder / "links.lock").open("a+") as lock:
        acquire(lock)
        artwork.check_access(queue, project)
        identity = [queue.environment, project, seed, sorted(groups)]
        rules = artwork.costume.requirements(plan)
        key = artwork.digest_record(identity + [rules] if rules else identity)
        state = read_record(journal) if journal.is_file() else {}
        if state and state["key"] != key:
            if not state.get("complete") or state["seed"] == seed:
                raise ValueError("已有另一份归组方案，请先核对本项目的改组回执")
            state = {}
        task = queue.detail(project)
        if claimed and not state.get("complete") and task.get("status") != 4:
            raise ValueError("领取后的零交付轮次才可核验和改组")
        if state.get("complete"):
            if task.get("runId") != state["runId"]:
                raise ValueError("该方案已完成，平台当前轮次已经变化")
            if repaint and not state["repaint"]:
                verified, _ = artwork.verified_plan(queue, project)
                if verified.get("preparationId") != key:
                    raise ValueError("当前转绘授权与已核验的方案不匹配")
                write_record(folder / "artwork" / "request.json", {"preparationId": key, "autoDispatch": False,
                             "planKey": artwork.plan_key(plan, project, queue.environment)})
                state["repaint"] = True
                write_record(journal, state)
            return {**state["result"], "dispatch": {k: task[k] for k in ("runId", "status", "done", "total")}}
        if not state and task.get("runId") != seed:
            raise ValueError("原轮次已变化，需核对来源后再归组")
        members = {a for ids in groups for a in ids}
        scope_path = run_folder / "scope.json"
        scope = read_record(scope_path) if scope_path.is_file() else {}
        if scope.get("hold") or scope.get("runId", seed) != seed or scope.get("projectId", project) != project:
            raise ValueError("原轮次已暂停或授权范围不匹配")
        if scope.get("excludedAssetIds") and members.intersection(scope["excludedAssetIds"]):
            raise ValueError("归组方案含有本轮被排除的成员")
        if not state:
            actual = dispatch_items(task)
            version = getattr(queue, "assigned_artwork_version", 2 if queue.environment == "test" else 1)
            if {a for ids in actual for a in ids} != members:
                raise ValueError("归组方案必须与本轮全部待交付成员逐项一致")
            if not claimed and any(not any(set(ids) <= set(target) for target in groups) for ids in actual):
                raise ValueError("当前派单需要拆开已有组，请先取得平台对待接单拆组的清单预览")
            automatic = artwork.costume.uses_look_review(queue) and version == 2
            look_version = 2 if automatic else 1
            if claimed:
                _, owner = repaint_claim.saved(queue, project, seed)
                automatic = owner.get("automaticCostume") is True
                look_version = owner.get("lookReviewVersion", 1)
            previous = folder / "intake-scope.json"
            if previous.exists():
                intake = read_record(previous)
                latest = folder / "latest.json"
                previous_run = read_record(latest).get("boundRunId") if latest.is_file() else None
                if previous_run and previous_run != seed:
                    report = queue.workdir(project, previous_run) / "upload-verification.json"
                    closed = read_record(report) if report.is_file() else {}
                    if (closed.get("complete") is not True or closed.get("projectId") != project
                            or closed.get("runId") != previous_run):
                        raise ValueError("上轮准备仍待核销，请先核对轮次归属")
                elif not intake.get("afterRunId") and "assetIds" in intake and set(intake["assetIds"]) != members:
                    raise ValueError("准备阶段的授权范围与当前派单不符")
                elif queue.environment == "test" and intake.get("preparationId"):
                    version = artwork.artwork_version(intake)
                    automatic = intake.get("automaticCostume", False)
                    look_version = intake.get("lookReviewVersion", 1)
            original = {r["assetId"]: r for r in queue.assets(project, repaint_inputs=True)["items"]}
            if not members.issubset(original):
                raise ValueError("当前派单中有缺少可用原图或主图的成员")
            snapshots = {a: {"primary": (original[a]["primaryImage"] or {}).get("variantId"),
                             "source": source_version(original[a]["sourceImage"])} for a in members}
            for ids, rep in actual.items():
                if len(ids) > 1 or any(original[a].get("linkGroupId") for a in ids):
                    if current_links(queue, route, rep).members != set(ids):
                        raise ValueError("现有关联范围与本轮派单成员不一致，请核对轮次外成员")
            for row, ids in zip(plan["groups"], groups):
                kinds = {original[a]["type"] for a in ids}
                if len(kinds) != 1 or (scope.get("allowedTypes") is not None and not kinds.issubset(scope["allowedTypes"])):
                    raise ValueError("关联成员跨类型或超出本轮授权类型")
                if rules and "costumeRequirement" in row and kinds != {"character"}:
                    raise ValueError("服饰约束仅用于人物造型组")
                times = {(original[a].get("scene") or {}).get("timeOfDay") for a in ids} - {None, ""}
                if len(times) > 1 and not str(row.get("sharedLightingEvidence") or "").strip():
                    raise ValueError("时段不同的场景需要共用光照的原片依据")
            for a, saved in plan.get("members", {}).items():
                if a not in members or ("inputCurrentVariantId" in saved and snapshots[a]["primary"] != saved["inputCurrentVariantId"]):
                    raise ValueError("分组复核后资产的主图版本发生变化")
                if "sourceVariantId" in saved and snapshots[a]["source"] != saved["sourceVariantId"]:
                    raise ValueError("分组复核后资产的原图版本发生变化")
            path = run_folder / "pending-link-plan.json"
            artwork.costume.project_palette(queue, project, initialize=True)
            write_record(path, plan)
            state = {"key": key, "seed": seed, "projectId": project, "environment": queue.environment,
                     "artworkVersion": version,
                     "runId": seed, "planPath": str(path), "repaint": repaint, "snapshots": snapshots}
            if automatic and look_version == 2:
                state["lookReviewVersion"] = 2
            if automatic:
                state["automaticCostume"] = True
            write_record(journal, state)
        if state.get("detach"):
            detach_member(queue, project, route, state, journal)
            task = queue.detail(project)
        if state.get("batch") or task.get("runId") != state["runId"]:
            if (state.get("environment"), state.get("projectId"), state.get("seed"),
                    set(state["snapshots"])) != (queue.environment, project, seed, members):
                raise ValueError("未决改组批次与原始派单不一致")
            if task.get("runId") != state["runId"]:
                check_pending_successor(task, state, groups)
            else:
                before = {rep: list(ids) for ids, rep in dispatch_items(task).items()}
                if ({a for ids in before.values() for a in ids} != members
                        or before != state["batch"].get("before", before)
                        or state["batch"]["body"].get("runId") != state["runId"]):
                    raise ValueError("平台待领取清单与发送改组前不一致")
            live = {r["assetId"]: r for r in queue.assets(project, repaint_inputs=True)["items"]}
            check_versions(state["snapshots"], live)
            for run in {seed, state["runId"], task["runId"]}:
                queue.check_write_hold(project, run)
                directory = queue.workdir(project, run)
                binding = directory / "dispatch.json"
                if binding.is_file() and read_record(binding).get("hold"):
                    raise ValueError("该轮已暂停")
                check_scope_items(directory, project, run,
                                  ({"memberIds": [a], "type": live[a]["type"]} for a in members))
        while True:
            pending = state.get("batch")
            if not pending:
                task = queue.detail(project)
                if task.get("runId") != state["runId"]:
                    raise ValueError("平台轮次已由其他操作替换")
                actual = dispatch_items(task)
                if {a for ids in actual for a in ids} != members:
                    raise ValueError("清单成员已发生变化")
                if set(actual) == set(groups):
                    break
                if claimed:
                    split = next((ids for ids in actual if not any(set(ids) <= set(g) for g in groups)), None)
                    if split:
                        keep = max((set(split).intersection(g) for g in groups), key=len)
                        asset = next(a for a in split if a not in keep)
                        state["detach"] = {"assetId": asset, "before": {rep: list(ids) for ids, rep in actual.items()}}
                        write_record(journal, state)
                        detach_member(queue, project, route, state, journal)
                        continue
                batch = [ids for ids in groups if len(ids) > 1 and ids not in actual][:50]
                touched = {a for ids in batch for a in ids}
                covered = [ids for ids in actual if touched.intersection(ids)]
                if not batch or any(not any(set(ids) <= set(target) for target in batch) for ids in covered):
                    raise ValueError("本批需要拆开既有组，请先核对平台拆组能力")
                total = len(actual) - len(covered) + len(batch)
                body = {"runId": state["runId"], "groups": [{"assetIds": list(ids)} for ids in batch]}
                preview = queue.request(route + "/asset-links", "POST", json={**body, "dryRun": True})
                representatives = batch_result(preview, batch, state["runId"], total, preview=True,
                                               expected_status=4 if claimed else 1)
                untouched = {rep: list(ids) for ids, rep in actual.items() if ids not in covered}
                pending = {"body": body, "before": {rep: list(ids) for ids, rep in actual.items()},
                           "expected": {**untouched, **{r: list(ids) for ids, r in representatives.items()}}, "total": total}
                state["batch"] = pending
                write_record(journal, state)  # Send the identical body if the response is lost.
            artwork.check_access(queue, project)
            body = pending["body"]
            batch = [tuple(member_ids(row["assetIds"])) for row in body["groups"]]
            reply = queue.request(route + "/asset-links", "POST", json={**body, "dryRun": False})
            applied = batch_result(reply, batch, body["runId"], pending["total"], preview=False,
                                   expected_status=4 if claimed else 1)
            if any(pending["expected"].get(rep) != list(ids) for ids, rep in applied.items()):
                raise ValueError("提交结果与预检代表项不一致")
            task = queue.detail(project)
            if (task.get("runId") != reply["runId"] or
                    {rep: list(ids) for ids, rep in dispatch_items(task).items()} != pending["expected"]):
                raise ValueError("实际轮次或清单与本批提交回执不一致")
            if claimed:
                repaint_claim.successor(queue, project, body["runId"], reply["runId"])
            state["runId"] = reply["runId"]
            del state["batch"]
            write_record(journal, state)

        checked = {r["assetId"]: r for r in queue.assets(project, repaint_inputs=True)["items"]}
        check_versions(state["snapshots"], checked)
        group_ids = {}
        for ids in groups:
            links = set()
            for asset in ids:
                row = checked[asset]
                links.add(row.get("linkGroupId"))
            if len(links) != 1 or (len(ids) > 1 and None in links):
                raise ValueError("成员当前关联组号不一致")
            if len(ids) > 1 or next(iter(links)):
                live = current_links(queue, route, actual[ids])
                if live.members != set(ids) or live.group not in links:
                    raise ValueError("代表项的实际关联成员与派单不符")
            group_ids[ids[0]] = links.pop()
        task = queue.detail(project)
        if task.get("runId") != state["runId"] or dispatch_items(task) != actual:
            raise ValueError("核验期间平台轮次或清单发生变化")
        if scope and seed != state["runId"]:
            dest = queue.workdir(project, state["runId"]) / "scope.json"
            replacement = {**scope, "runId": state["runId"]}
            if dest.is_file() and read_record(dest) != replacement:
                raise ValueError("替换轮次已存在不同的执行范围")
            write_record(dest, replacement)
        receipt = {**plan, "preparationId": key, "boundRunId": state["runId"], "verified": True,
                   "artworkVersion": state.get("artworkVersion", 1),
                   "verifiedGroupIds": group_ids, "dispatchedItems": {rep: list(ids) for ids, rep in actual.items()}}
        # The client's journal, rather than user-supplied plan metadata, pins rollout.
        receipt.pop("automaticCostume", None)
        mode = {"automaticCostume": True} if state.get("automaticCostume") is True else {}
        receipt.pop("lookReviewVersion", None)
        if state.get("lookReviewVersion") == 2:
            mode["lookReviewVersion"] = 2
        receipt.update(mode)
        write_record(folder / "intake-scope.json", {**mode, "projectId": project, "environment": queue.environment,
                     "preparationId": key, "artworkVersion": receipt["artworkVersion"], "assetIds": sorted(members),
                     "sourceVersions": {a: s["source"] for a, s in state["snapshots"].items()}})
        write_record(folder / "plan.json", plan)
        write_record(folder / "latest.json", receipt)
        if repaint or state["repaint"]:
            write_record(folder / "artwork" / "request.json", {"preparationId": key, "autoDispatch": False,
                         "planKey": artwork.plan_key(plan, project, queue.environment)})
        result = {"projectId": project, "verified": True, "groups": len(groups), "assets": len(members),
                  "dispatch": {k: task[k] for k in ("runId", "status", "done", "total")}}
        write_record(journal, {**state, "repaint": bool(repaint or state["repaint"]), "complete": True, "result": result})
        return result
