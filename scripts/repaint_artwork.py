"""Prepare and approve group artwork independently of a platform delivery run."""
import hashlib
from contextlib import nullcontext
import json
import os
import re
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import quote

import requests

if __package__:
    from .repaint_settings import artwork_version
    from . import repaint_claim
    from . import repaint_casting as casting
    from . import repaint_group_portrait as ensemble
    from . import repaint_individual_market as individual_market
    from . import repaint_costume as costume
    from . import repaint_readable_text as readable_text
    from .repaint_costume import check_costume
    from .check_scene_ratio import check_scene_header
    from .repaint_cleanup import io_path, read_record
    from .repaint_delivery import (MAX_BYTES, PlatformError, check_receipt, check_scope, content_type, media_digest, member_ids, reconcile_completed, record_name,
                                   local_ratio_hold, primary_digest, source_version, upload_lock, verified_ratio_crop, write_record)
    from .repaint_inputs import project_brief, render_group_prompt, select_source
    from .repaint_links import check_phase, intake_sources, plan_groups
    from .repaint_lock import acquire
else:
    from repaint_settings import artwork_version
    import repaint_claim
    import repaint_casting as casting
    import repaint_group_portrait as ensemble
    import repaint_individual_market as individual_market
    import repaint_costume as costume
    import repaint_readable_text as readable_text
    from repaint_costume import check_costume
    from check_scene_ratio import check_scene_header
    from repaint_cleanup import io_path, read_record
    from repaint_delivery import (MAX_BYTES, PlatformError, check_receipt, check_scope, content_type, media_digest, member_ids, reconcile_completed, record_name,
                                  local_ratio_hold, primary_digest, source_version, upload_lock, verified_ratio_crop, write_record)
    from repaint_inputs import project_brief, render_group_prompt, select_source
    from repaint_links import check_phase, intake_sources, plan_groups
    from repaint_lock import acquire


def artwork_folder(queue, project):
    scoped = getattr(queue, "batch_preparation", None)
    if scoped is not None and project == queue.assignment.project:
        return scoped / "artwork"
    return queue.workdir(project).parent / "pre-dispatch" / "artwork"


def drawing_paused(queue, project):
    scope = queue.workdir(project).parent / "pre-dispatch" / "artwork" / "scope.json"
    if not scope.is_file():
        return False
    config = read_record(scope)
    return config.get("projectId", project) != project or bool(config.get("hold"))


def check_access(queue, project):
    problem = queue.assignment_problem(project, "pre-dispatch")
    if problem:
        raise ValueError(f"项目执行窗口不匹配 {problem}")
    if drawing_paused(queue, project):
        raise ValueError("该项目的按组转绘已暂停")


def digest_record(value):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def text_review_applies(queue, item):
    return (queue.environment == "prod" and getattr(queue, "readable_text_review", False)
            and item.get("type") in {"scene", "prop"})


def check_text_approval(folder, snapshot, approval, *, current):
    key, digest = approval["inputId"], approval["sha256"]
    review = approval.get("textReview")
    if not isinstance(review, dict) or (review.get("inputId"), review.get("sha256")) != (key, digest):
        raise ValueError("缺少对应本组最终 PNG 的文字验收 --text-review")
    generation = review.get("generationId")
    output, record = generation_record(folder, key, generation, current=current)
    if not output.is_file() or read_record(output) != {"inputId": key, "generationId": generation, "sha256": digest}:
        raise ValueError("文字验收 PNG 未绑定本次提示词或摘要已变化")
    plan = record.get("textPlan")
    if not isinstance(plan, dict) or readable_text.locale(plan.get("targetLanguage")) != readable_text.locale(snapshot.get("textTargetLanguage")):
        raise ValueError("本次文案与原始派单的目标语言不符")
    if rejection_path(folder, "rejected-text", key, digest).is_file():
        raise ValueError("这份 PNG 已因文字不符退回，请验收重绘后的实图")
    readable_text.check_visual(plan, review)


def check_face_review(folder, snapshot, approval, *, for_delivery=False):
    if approval.get("redrawPending"):
        raise ValueError("该组成图已退回重绘，等待新版验收")
    if snapshot.get("readableTextReview"):
        check_text_approval(folder, snapshot, approval, current=for_delivery)
        return
    if not casting.human(snapshot):
        return
    review = approval.get("faceReview")
    if (not isinstance(review, dict) or review.get("decision") != "approved"
            or review.get("inputId") != approval["inputId"] or review.get("sha256") != approval["sha256"]
            or not isinstance(review.get("observation"), str) or not review["observation"].strip()):
        raise ValueError("缺少对应最终 PNG 的人物正脸目视验收记录")
    assessed = "costumeAssessment" in snapshot
    generation = check_generation(folder, approval, current=for_delivery) if artwork_version(snapshot) == 2 else {}
    if assessed or snapshot.get("costumeRequirement"):
        expected = (read_record(folder / "prompts" / approval["inputId"] / "source-requirement.json")
                    if assessed else snapshot["costumeRequirement"])
        if generation.get("costumeRequirement") != expected:
            raise ValueError("生成记录与本套已核验服饰约束不一致")
    if snapshot.get("lookReviewVersion") == 2:
        look = read_record(folder / "prompts" / approval["inputId"] / "look-review.json")
        if generation.get("lookReview") != look:
            raise ValueError("生成记录与本组已核定的主体或剧情颜色不符")
        collective = look["subjectKind"] == "group"
        if collective != (generation.get("layout") == "groupPortrait"):
            raise ValueError("生成版式与本组主体不符")
    else:
        collective = snapshot["environment"] == "test" and ensemble.applies(snapshot["members"], generation.get("costumeReview", review))
    if collective:
        if artwork_version(snapshot) == 2 and generation.get("layout") != "groupPortrait":
            raise ValueError("这份群像沿用了旧版人物视图提示词，请按单画面群像重新生成")
        ensemble.check_image(review, expected_count=generation.get("lookReview", {}).get("expectedPeopleCount"))
        if snapshot.get("groupMarketReview"):
            plan = ensemble.market_design(snapshot["projectBrief"], generation["costumeReview"],
                                          generation.get("costumeRequirement", {}))
            portraits = casting.ensemble_portraits(folder / "faces", snapshot, plan["knownPeople"])
            recorded = generation.get("groupFaceDigests")
            if recorded != {person: ref["sha256"] for person, ref in portraits.items()}:
                raise ValueError("群像中的已定脸与本次生成使用的参考图不一致")
            ensemble.check_market_image(review, plan, portraits)
        return
    if snapshot.get("individualMarketReview"):
        individual_market.check_image(review, generation["costumeReview"]["marketLook"])
        if snapshot.get("sceneScopedCostume"):
            visual = review["costumeVisual"]
            individual_market.check_scene_fields(generation["costumeReview"]["outfit"], review["marketLook"]["wardrobe"],
                                                 review["costumeObservation"], *(visual[k] for k in ("front", "side", "back")))
    faces = folder / "faces"
    if (generation.get("castingSelection") or {}).get("source") == "platform":
        casting.check_review(faces, snapshot, review, generation=generation)
        return
    cast = read_record(faces / "cast.json")
    person = review.get("personId")
    assigned = cast.get("assetPersonIds")
    portraits = cast.get("portraits")
    if (not isinstance(person, str) or not person.strip()
            or cast.get("projectId") != snapshot["projectId"] or cast.get("environment") != snapshot["environment"]
            or not isinstance(assigned, dict) or any(assigned.get(m["assetId"]) != person for m in snapshot["members"])):
        raise ValueError("本组成图的人物与本项目已登记的 personId 不一致")
    ref = portraits.get(person) if isinstance(portraits, dict) else None
    if not isinstance(ref, str) or not ref:
        raise ValueError("本项目尚未登记该人物的正脸")
    portrait = (faces / ref).resolve()
    if (Path(ref).is_absolute() or not portrait.is_relative_to(faces.resolve()) or not portrait.is_file()
            or hashlib.sha256(portrait.read_bytes()).hexdigest() != review.get("portraitSha256")):
        raise ValueError("验收使用的正脸与该人物当前定脸不一致")
    if snapshot["environment"] == "test" or artwork_version(snapshot) == 2:
        casting.check_review(faces, snapshot, review, generation=generation if snapshot.get("individualMarketReview") else None)


def approved_image(folder, ids, key):
    path = folder / "approvals" / (digest_record(ids) + ".json")
    if not path.exists():
        return None
    approval = read_record(path)
    digest = approval.get("sha256", "")
    if (approval.get("inputId") != key or approval.get("memberIds") != ids
            or not re.fullmatch("[0-9a-f]{64}", digest)):
        return None
    try:
        snapshot = read_record(folder / "inputs" / (key + ".json"))
        check_face_review(folder, snapshot, approval, for_delivery=bool(snapshot.get("costumeRequirement") or snapshot.get("costumeAssessment")
                                                                        or snapshot.get("readableTextReview")))
    except (KeyError, OSError, ValueError):
        return None
    file = folder / "accepted" / key / (digest + ".png")
    if file.is_file() and hashlib.sha256(file.read_bytes()).hexdigest() == digest:
        return str(file)
    return None


def verified_plan(queue, project):
    folder = artwork_folder(queue, project).parent
    receipt = folder / "latest.json"
    if not receipt.is_file():
        raise ValueError("请先将本地分组写回平台并回读")
    record = read_record(receipt)
    groups = plan_groups(record, project, queue.environment)
    if record.get("verified") is not True:
        raise ValueError("平台关联尚未核验通过")
    scope_path = folder / "intake-scope.json"
    if scope_path.is_file():
        scope = read_record(scope_path)
        if (scope.get("projectId") != project or scope.get("environment") != queue.environment
                or "assetIds" not in scope or not scope.get("preparationId")
                or scope["preparationId"] != record.get("preparationId")
                or scope.get("afterRunId") != record.get("afterRunId")):
            raise ValueError("本次盘点还没有对应的关联回执")
    if (folder / "plan.json").is_file():
        staged = read_record(folder / "plan.json")
        if (sorted(plan_groups(staged, project, queue.environment)) != sorted(groups)
                or costume.requirements(staged) != costume.requirements(record)
                or staged.get("afterRunId") != record.get("afterRunId")):
            raise ValueError("当前分组方案尚未核验")
    return record, groups


def plan_key(plan, project, environment):
    groups = sorted(plan_groups(plan, project, environment))
    rules = costume.requirements(plan)
    identity = [environment, project, plan.get("afterRunId"), groups]
    return digest_record(identity + [rules] if rules else identity)


def begin_preparation(queue, project):
    """Register the intended delivery scope before reviewing any original frames."""
    check_access(queue, project)
    folder = artwork_folder(queue, project).parent
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "intake-scope.json"
    route = "/projects/" + quote(project, safe="")
    with (folder / "links.lock").open("a+") as lock:
        acquire(lock)
        prior = read_record(path) if path.is_file() else {}
        if not path.exists():
            costume.project_palette(queue, project, initialize=True)
            write_record(path, {"projectId": project, "environment": queue.environment})
        detail = queue.request(route)
        after = (detail.get("repaintTask") or {}).get("runId") if detail.get("repaintStatus") == 2 else None
        check_phase(queue, route, project, after)
        scope = {"projectId": project, "environment": queue.environment, "afterRunId": after}
        latest = folder / "latest.json"
        receipt = read_record(latest) if latest.is_file() else {}
        reusable = ("assetIds" in prior and prior.get("afterRunId") == after and prior.get("projectId") == project
                    and prior.get("environment") == queue.environment
                    and not (receipt.get("boundRunId") and receipt.get("preparationId") == prior.get("preparationId")))
        scope["preparationId"] = (prior.get("preparationId") if reusable else None) or str(uuid.uuid4())
        scope["artworkVersion"] = artwork_version(prior) if reusable else (2 if queue.environment == "test" else 1)
        if queue.environment == "test" and (prior.get("automaticCostume") if reusable else True):
            scope["automaticCostume"] = True
            if not reusable or prior.get("lookReviewVersion") == 2:
                scope["lookReviewVersion"] = 2
        # Even a failure in the subsequent paginated read must leave the project
        # registered. A partial inventory must never authorize a dispatch.
        if scope["preparationId"] != prior.get("preparationId"):
            (folder / "artwork" / "request.json").unlink(missing_ok=True)
        write_record(path, scope)
        inventory = queue.assets(project, repaint_inputs=True)
        scope["assetIds"] = member_ids(inventory["items"])
        scope["sourceVersions"] = intake_sources(inventory)
        if reusable and (scope["assetIds"] != prior["assetIds"] or scope["sourceVersions"] != prior.get("sourceVersions")):
            scope["preparationId"] = str(uuid.uuid4())
            (folder / "artwork" / "request.json").unlink(missing_ok=True)
        check_phase(queue, route, project, after)
        write_record(path, scope)
        return inventory


def preparing_dispatch(queue, project):
    folder = artwork_folder(queue, project)
    return ((folder.parent / "intake-scope.json").is_file() or (folder / "request.json").is_file()
            or (queue.workdir(project, "pre-dispatch") / "dispatch.json").is_file()
            or bool(unfinished_regroup(queue, project)))


def unfinished_regroup(queue, project):
    journal = artwork_folder(queue, project).parent / "pending-links.json"
    if journal.is_file():
        state = read_record(journal)
        if not state.get("complete"):
            return state
    return None


def dispatch_problem(queue, project, task, *, require_verified=False):
    if task.get("status") not in (1, 3, 4) or (not require_verified and not preparing_dispatch(queue, project)):
        return None
    if unfinished_regroup(queue, project):
        return {"reason": "awaiting-verified-links", "detail": "待接单轮次正在改组，完成平台清单回读后再开工"}
    folder = artwork_folder(queue, project).parent
    run = task["runId"]
    coverage = {}
    try:
        intake = folder / "intake-scope.json"
        scope = read_record(intake) if intake.exists() else None
        if scope is not None and "assetIds" not in scope:
            raise ValueError("本次盘点尚未完成")
        actual, seen = set(), set()
        for row in task["items"]:
            ids = member_ids(row["memberIds"])
            if row["assetId"] not in ids or seen.intersection(ids):
                raise ValueError("派单成员重复或缺少代表资产")
            seen.update(ids)
            actual.add(tuple(ids))
        if scope is not None:
            required = set(member_ids(scope["assetIds"]))
            coverage = {"expectedAssets": len(required), "receivedAssets": len(seen),
                        "missingMembers": sorted(required - seen)}
        receipt, groups = verified_plan(queue, project)
        withdrawn = getattr(queue, "withdrawn_items", set())
        if receipt.get("boundRunId") == run and receipt.get("dispatchedItems") is not None:
            current = {row["assetId"]: member_ids(row["memberIds"]) for row in task["items"]}
            if current != {a: ids for a, ids in receipt["dispatchedItems"].items() if a not in withdrawn}:
                raise ValueError("平台代表项或成员与已核验的派单清单不符")
        if require_verified and receipt.get("afterRunId") == run:
            raise ValueError("关联方案适用于本轮结束后，请先核对当前派单分组")
        previous = receipt.get("boundRunId")
        if previous and previous != run:
            if require_verified:
                raise ValueError("关联回执属于其他轮次，请先核对当前派单分组")
            report = queue.workdir(project, previous) / "upload-verification.json"
            closed = read_record(report) if report.is_file() else {}
            if (closed.get("complete") is True and closed.get("projectId") == project
                    and closed.get("runId") == previous):
                return None  # An unrelated later run has no open preparation.
            raise ValueError("本次关联回执已用于另一张尚未核销的派单")
        request = folder / "artwork" / "request.json"
        if request.exists() and read_record(request)["planKey"] != plan_key(receipt, project, queue.environment):
            raise ValueError("本次转绘请求与关联回执不一致")
        dispatch = folder / "dispatch-request.json"
        if dispatch.is_file():
            saved = read_record(dispatch)
            if saved.get("preparationId") == receipt.get("preparationId") and saved.get("planKey") == plan_key(receipt, project, queue.environment):
                if saved.get("runId") not in (None, run):
                    raise ValueError("原派单已被替换，请核对本次轮次")
                delivered_to = {row["assetId"]: member_ids(row["memberIds"]) for row in task["items"]}
                if delivered_to != {a: ids for a, ids in saved["items"].items() if a not in withdrawn}:
                    raise ValueError("实际派单代表项或成员与核验预览不一致")
        planned = {a for group in groups for a in group}
        required = set(member_ids(scope["assetIds"])) if scope is not None else planned
        if not required or required - planned:
            raise ValueError("关联方案没有覆盖本次待转绘资产")
        expected = {tuple(group) for group in groups if (required - withdrawn).intersection(group)}
        expected_assets = {a for group in expected for a in group}
        if actual != expected:
            return {"reason": "dispatch-groups-mismatch", "detail": "派单清单与核验分组不一致",
                    "expectedGroups": len(expected), "receivedItems": len(task["items"]),
                    "missingMembers": sorted(expected_assets - seen), "unexpectedMembers": sorted(seen - expected_assets)}
    except (ValueError, OSError, KeyError, TypeError) as exc:
        return {"reason": "awaiting-verified-links", "detail": str(exc), **coverage}
    return None


def require_dispatch(queue, project, task):
    problem = dispatch_problem(queue, project, task)
    if problem:
        raise ValueError(problem["detail"])


def request_repaint(queue, project, plan, *, auto_dispatch=False):
    check_access(queue, project)
    folder = artwork_folder(queue, project)
    key = plan_key(plan, project, queue.environment)
    reserved = queue.workdir(project, "pre-dispatch") / "dispatch.json"
    if (reserved.is_file() or auto_dispatch) and not (folder.parent / "intake-scope.json").exists():
        begin_preparation(queue, project)
    folder.parent.mkdir(parents=True, exist_ok=True)
    with (folder.parent / "links.lock").open("a+") as lock:
        acquire(lock)
        check_phase(queue, "/projects/" + quote(project, safe=""), project, plan.get("afterRunId"))
        write_record(folder.parent / "plan.json", plan)
        intake = folder.parent / "intake-scope.json"
        scope = read_record(intake) if intake.exists() else {}
        write_record(folder / "request.json", {"planKey": key, "preparationId": scope.get("preparationId"),
                                               "autoDispatch": auto_dispatch})


def pending_artwork(queue, project):
    folder = artwork_folder(queue, project)
    request = folder / "request.json"
    if not request.is_file() or drawing_paused(queue, project):
        return None
    receipt = folder.parent / "latest.json"
    if not receipt.is_file():
        return None
    record = read_record(receipt)
    if record.get("boundRunId"):
        # Once bound, scheduling belongs to the run (including readback after closure).
        return None
    scope_path = folder.parent / "intake-scope.json"
    required = None
    if scope_path.is_file():
        scope = read_record(scope_path)
        if "assetIds" not in scope or scope.get("preparationId") != record.get("preparationId"):
            return None
        required = set(scope["assetIds"])
    key = read_record(request)["planKey"]
    if record.get("verified") is not True or key != plan_key(record, project, queue.environment):
        return None
    staged = folder.parent / "plan.json"
    if staged.is_file() and key != plan_key(read_record(staged), project, queue.environment):
        return None
    manifest = folder / "worklist.json"
    work = read_record(manifest) if manifest.is_file() else {}
    total = sum(required is None or bool(required.intersection(g["assetIds"])) for g in record["groups"])
    ready = 0
    skipped = 0
    if work.get("planKey") == key:
        skipped = len(work.get("skipped", []))
        for entry in work["items"]:
            path = folder / "approvals" / (digest_record(entry["memberIds"]) + ".json")
            if path.is_file():
                approval = read_record(path)
                if (approval.get("inputId") == entry["inputId"] and
                        (folder / "accepted" / entry["inputId"] / (approval["sha256"] + ".png")).is_file()):
                    try:
                        check_face_review(folder, load_input(queue, project, entry["inputId"]), approval)
                    except (KeyError, OSError, ValueError):
                        continue
                    ready += 1
    if ready < total:
        return {"totalGroups": total, "acceptedGroups": ready, "skippedGroups": skipped}
    return None


def read_group_input(queue, path, retry_reads):
    if retry_reads:
        for delay in (3, 10, 30):
            try:
                return queue.request(path)
            except requests.exceptions.SSLError:
                raise
            except (requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError):
                time.sleep(delay)
    return queue.request(path)


def group_snapshot(queue, project, ids, brief, *, retry_reads=False, plan=None):
    members, sources = [], {}
    group_ids = set()
    route = "/projects/" + quote(project, safe="") + "/assets/"
    for asset in ids:
        info = read_group_input(queue, route + quote(asset, safe=""), retry_reads)
        actual = set(member_ids(info["linkGroupMembers"])) | {asset}
        if info["assetId"] != asset or actual != set(ids) or (len(ids) > 1 and not info["linkGroupId"]):
            raise ValueError("平台关联成员与归组方案不一致")
        url, reason = select_source(info)
        if reason:
            raise ValueError(f"{asset} {reason}")
        sources[asset] = url
        group_ids.add(info["linkGroupId"] if len(ids) > 1 else None)
        member = {k: info[k] for k in ("assetId", "type", "name", "description", "character", "scene",
                  "prop", "episodeId", "episodeNumber", "episodeGenres", "refShot", "refTime", "era",
                  "effectiveEra") if info.get(k) is not None}
        member["sourceVariantId"] = source_version(info["sourceImage"])
        members.append(member)
    if len(group_ids) != 1 or len({m["type"] for m in members}) != 1:
        raise ValueError("成员的组号或资产类型不一致")
    if plan is None:
        plan, _ = verified_plan(queue, project)
    snapshot = {"projectId": project, "environment": queue.environment, "linkGroupId": group_ids.pop(),
                "projectBrief": brief, "members": members}
    version = artwork_version(plan)
    if getattr(queue, "assigned_artwork_version", version) != version:
        raise ValueError("分组规则版本与原始派单不一致")
    if getattr(queue, "assigned_look_review_version", plan.get("lookReviewVersion", 1)) != plan.get("lookReviewVersion", 1):
        raise ValueError("主体与服饰验收版本与原始派单不一致")
    if version == 2:
        snapshot.update(artworkVersion=version, artworkScope=plan.get("preparationId") or plan.get("afterRunId") or "initial")
        if text_review_applies(queue, members[0]):
            snapshot.update(readableTextReview=True, textTargetLanguage=queue.text_target_language)
            snapshot["projectBrief"] = {**brief, "targetLanguage": queue.text_target_language}
    if (queue.environment == "test" or plan.get("lookReviewVersion") == 2) and casting.human(snapshot):
        if plan.get("lookReviewVersion") == 2 and version == 2:
            snapshot["lookReviewVersion"] = 2
            palette = costume.project_palette(queue, project)
            if queue.environment == "prod" and palette is None:
                raise ValueError("缺少本轮配色档案，请核对原领取或准备记录")
            if palette == "redesign":
                snapshot["palettePolicy"] = "redesign"
            subject = ensemble.subject(members)
            if (queue.environment == "prod" and getattr(queue, "individual_market_review", False)
                    and (subject is None or subject["subjectKind"] == "individual")):
                snapshot["individualMarketReview"] = True
                if getattr(queue, "scene_scoped_costume", False):
                    snapshot["sceneScopedCostume"] = True
                # Keep the source brief unchanged for a possible ensemble with missing subjectKind.
                snapshot["individualMarketBrief"] = queue.individual_market_brief
            if (queue.environment == "prod" and getattr(queue, "group_market_review", False)
                    and brief.get("costumeLocalization") == "auto" and brief.get("targetCountry")
                    and (subject is None or subject["subjectKind"] == "group")):
                snapshot["groupMarketReview"] = True
            colors = costume.source_garment_colors(members)
            if colors:
                snapshot["sourceGarmentColors"] = colors
        else:
            ensemble.applies(members)
        rule = next((r for group, r in costume.requirements(plan) if group == sorted(ids)), None)
        if rule:
            if version != 2:
                raise ValueError("服饰品类检查需要启用逐稿登记")
            snapshot["costumeRequirement"] = rule
        elif (plan.get("automaticCostume") is True or snapshot.get("individualMarketReview")) and version == 2:
            snapshot["costumeAssessment"] = costume.assess_members(members, story_colors="lookReviewVersion" in snapshot)
    return snapshot, sources


def preparation_brief(queue, project, detail, plan):
    task = detail.get("repaintTask") or {}
    run = task.get("runId")
    if (run and task.get("status") in (1, 3, 4) and run != plan.get("afterRunId")
            and plan.get("boundRunId") in (None, run) and not dispatch_problem(queue, project, task)):
        return project_brief(detail)
    return project_brief(dict(detail, repaintTask=None))


def group_inputs(queue, project, *, retry_reads=False):
    check_access(queue, project)
    plan, groups = verified_plan(queue, project)
    detail = read_group_input(queue, "/projects/" + quote(project, safe=""), retry_reads)
    if detail.get("projectId") != project:
        raise ValueError("平台返回了其他项目")
    brief = preparation_brief(queue, project, detail, plan)
    items, skipped = [], []
    folder = artwork_folder(queue, project)
    key = plan_key(plan, project, queue.environment)
    intake = folder.parent / "intake-scope.json"
    inventory_issue = None
    if queue.environment == "test" or artwork_version(plan) == 2:
        try:
            casting.refresh_minor_inventory(queue, project, folder / "faces", detail.get("repaintTask") or {}, force=True)
        except (ValueError, OSError, KeyError, PlatformError, requests.RequestException) as exc:
            inventory_issue = type(exc).__name__
    if intake.is_file():
        required = set(read_record(intake)["assetIds"])
        groups = [ids for ids in groups if required.intersection(ids)]
    role_rows = None
    for ids in groups:
        try:
            snapshot, urls = group_snapshot(queue, project, ids, brief, retry_reads=retry_reads, plan=plan)
        except ValueError as exc:
            skipped.append({"memberIds": ids, "reason": str(exc)})
            continue
        input_id = digest_record(snapshot)
        write_record(folder / "inputs" / (input_id + ".json"), snapshot)
        items.append(dict(snapshot, inputId=input_id, memberIds=ids, sourceUrls=urls,
                          acceptedImage=approved_image(folder, ids, input_id)))
        if snapshot.get("costumeAssessment"):
            confirmed = folder / "prompts" / input_id / "source-requirement.json"
            if confirmed.is_file():
                items[-1]["confirmedCostume"] = read_record(confirmed)
        if snapshot.get("lookReviewVersion") == 2:
            pinned = folder / "prompts" / input_id / "look-review.json"
            look = read_record(pinned) if pinned.is_file() else {}
            subject = ensemble.subject(snapshot["members"], look)
            if look:
                items[-1]["confirmedLook"] = look
            if subject is None:
                items[-1]["subjectReviewNeeded"] = True
                continue
            collective = subject["subjectKind"] == "group"
        else:
            collective = queue.environment == "test" and casting.human(snapshot) and ensemble.applies(snapshot["members"])
        if collective:
            items[-1]["layout"] = "groupPortrait"
        elif (queue.environment == "test" or artwork_version(snapshot) == 2) and casting.human(snapshot):
            try:
                task = detail.get("repaintTask") or {}
                if snapshot.get("lookReviewVersion") == 2 and task.get("runId"):
                    if role_rows is None:
                        role_rows = queue.assets(project, categories=("character",))["items"]
                    refs = casting.confirmed_sources(queue, project, snapshot, task, folder / "faces", rows=role_rows)
                    if refs:
                        items[-1]["casting"] = {"personId": refs[0]["personId"], "confirmedFaceSources":
                                                [{k: v for k, v in r.items() if k != "url"} for r in refs]}
                        continue
                person, choice, portrait = casting.casting_state(folder / "faces", snapshot)
                items[-1]["casting"] = {"personId": person, "choice": choice, "hasPortrait": bool(portrait)}
            except (ValueError, FileNotFoundError, KeyError) as exc:
                items[-1]["casting"] = {"needsReview": True, "reason": str(exc)}
    write_record(folder / "worklist.json", {"planKey": key, "items": [
        {"inputId": item["inputId"], "memberIds": item["memberIds"]} for item in items], "skipped": skipped})
    result = {"projectId": project, "total": len(items), "items": items, "skipped": skipped}
    if inventory_issue:
        result["castingInventoryIssue"] = inventory_issue
    return result


def load_input(queue, project, key):
    if not re.fullmatch("[0-9a-f]{64}", key):
        raise ValueError("无效的取材编号")
    snapshot = read_record(artwork_folder(queue, project) / "inputs" / (key + ".json"))
    if (snapshot["projectId"] != project or snapshot["environment"] != queue.environment
            or digest_record(snapshot) != key):
        raise ValueError("转绘取材记录不匹配")
    return snapshot


def validate_input(queue, project, snapshot, detail, *, brief=None):
    if detail.get("projectId") != project:
        raise ValueError("平台返回了其他项目")
    task = detail.get("repaintTask") or {}
    if task.get("status") == 3:
        queue.check_start_owner(project, task["runId"])
    if hasattr(queue, "check_group_scope"):
        queue.check_group_scope(snapshot)
    ids = member_ids(snapshot["members"])
    folder = artwork_folder(queue, project).parent
    for path in (folder / "latest.json", folder / "plan.json"):
        if path.is_file() and ids not in plan_groups(read_record(path), project, queue.environment):
            raise ValueError("转绘方案已调整该组的成员")
    actual, sources = group_snapshot(queue, project, ids, project_brief(detail) if brief is None else brief)
    if actual != snapshot:
        raise ValueError("分组、原图版本或创作资料变化，请重新核对该组")
    return sources


def check_production_workflow(queue, record):
    if queue.environment == "prod" and artwork_version(record) == 2 and getattr(queue, "assigned_artwork_version", None) != 2:
        raise ValueError("新版正式转绘须由本轮 --assigned-run 执行窗口操作")


def redraw_group(queue, project, key, reason):
    check_access(queue, project)
    plan, _ = verified_plan(queue, project)
    check_production_workflow(queue, plan)
    snapshot = load_input(queue, project, key)
    if hasattr(queue, "check_group_scope"):
        queue.check_group_scope(snapshot)
    ids = member_ids(snapshot["members"])
    folder = artwork_folder(queue, project)
    path = folder / "approvals" / (digest_record(ids) + ".json")
    if not reason.strip():
        raise ValueError("请记录该组重绘原因")

    def withdraw(work=None, asset=None):
        if work and any((work / log / record_name(asset)).exists() for log in ("upload-acks", "upload-verified")):
            return {"pending": False, "alreadyDelivered": True}
        pointer = folder / "prompts" / key / "current-generation.json"
        if pointer.is_file():
            with (pointer.parent / "generation.lock").open("a+b") as lock:
                acquire(lock)
                prior_generation = read_record(pointer).get("generationId")
                if (snapshot.get("costumeRequirement") or snapshot.get("costumeAssessment")) and prior_generation:
                    write_record(folder / "generation-rejections" / (prior_generation + ".json"),
                                 {"inputId": key, "generationId": prior_generation, "reason": reason.strip()})
                write_record(pointer, {"generationId": None, "redrawPending": reason.strip()})
        approval = read_record(path) if path.is_file() else {}
        if approval.get("inputId") != key:
            return {"pending": pointer.is_file()}
        if not approval.get("redrawPending"):
            write_record(path, {**approval, "redrawPending": reason.strip()})
        return {"pending": True, "sha256": approval["sha256"]}

    with (folder.parent / "links.lock").open("a+") as lock:
        acquire(lock)
        plan, _ = verified_plan(queue, project)
        run = plan.get("boundRunId")
        work = queue.workdir(project, run)
        archive = work / "pre-dispatch-links.json"
        assigned = read_record(archive).get("dispatchedItems", {}) if run and archive.is_file() else {}
        asset = next((rep for rep, members in assigned.items() if members == ids), None)
        if asset is None:
            return withdraw()
    with upload_lock(work, asset):
        return withdraw(work, asset)


def artwork_prompt(queue, project, key, design, reference_asset=None, *, costume_review=None, text_review=None,
                   structured=False, preview=False):
    check_access(queue, project)
    plan, _ = verified_plan(queue, project)
    check_production_workflow(queue, plan)
    snapshot = load_input(queue, project, key)
    detail = queue.request("/projects/" + quote(project, safe=""))
    sources = validate_input(queue, project, snapshot, detail, brief=preparation_brief(queue, project, detail, plan))
    folder = artwork_folder(queue, project)
    members = snapshot["members"]
    selected = [m for m in members if m["assetId"] == reference_asset] if reference_asset is not None else members
    if not selected:
        raise ValueError("选用的参考资产不在该组")
    look = None
    brief = snapshot["projectBrief"]
    look_file = folder / "prompts" / key / "look-review.json"
    if snapshot.get("lookReviewVersion") == 2:
        pinned = read_record(look_file) if look_file.is_file() else {}
        if not isinstance(costume_review, dict):
            raise ValueError("人形角色出图前须提供本组服饰预检 --costume-review")
        review_data = {**pinned, **costume_review}
        subject = ensemble.subject(members, review_data)
        if subject is None:
            raise ValueError("请先查看原帧或邻镜，填写 subjectKind、subjectEvidence 确定单人或群像")
        if subject["subjectKind"] == "individual":
            costume_review = {**costume_review, "constraints": costume.scoped_constraints(members, review_data)}
            if snapshot.get("individualMarketReview"):
                brief = {**brief, **snapshot["individualMarketBrief"]}
        colors = costume.story_colors(members, review_data, keep=brief.get("costumeLocalization") == "keep",
                                      redesign=snapshot.get("palettePolicy") == "redesign")
        look = {**subject, "storyColors": colors}
        if subject["subjectKind"] == "individual" and snapshot.get("individualMarketReview"):
            casting_plan = individual_market.check_casting(snapshot, costume_review.get("marketLook"))
            look["marketEra"] = casting_plan["era"]
        if subject["subjectKind"] == "group" and (not pinned or "expectedPeopleCount" in pinned):
            look.update(ensemble.source_headcount(members, review_data))
        if subject["subjectKind"] == "group" and snapshot.get("groupMarketReview"):
            market = costume_review.get("marketLook")
            people = market.get("knownPeople") if isinstance(market, dict) else None
            if not isinstance(people, list) or not all(costume.nonempty(p) for p in people):
                raise ValueError("本组须填写 marketLook 及实际入画的 knownPeople，纯群演填空数组")
            look["knownPeople"] = sorted(people)
        if pinned and pinned != look:
            raise ValueError("本组已核定的主体或剧情颜色发生变化，请核对本组来源")
        group_portrait = subject["subjectKind"] == "group"
    else:
        group_portrait = queue.environment == "test" and casting.human(snapshot) and ensemble.applies(members, costume_review)
    extra = {"layout": "groupPortrait"} if group_portrait else {}
    rule = snapshot.get("costumeRequirement")
    assessment = snapshot.get("costumeAssessment")
    requirement_file = folder / "prompts" / key / "source-requirement.json"
    if assessment:
        costume_review = costume.inferred_design(costume_review)
        if requirement_file.is_file():
            rule = read_record(requirement_file)
            if isinstance(costume_review, dict) and costume_review.get("sourceAssessment") is not None:
                if costume.resolve_assessment(assessment, costume_review, brief) != rule:
                    raise ValueError("本套已核定的来源约束发生变化，请重新核验本组取材")
        else:
            rule = costume.resolve_assessment(assessment, costume_review, brief)
    if rule:
        design, history = costume.current_design(design, costume_review, rule, group_portrait=group_portrait)
        extra.update(costumeRequirement=rule, costumeHistory=history,
                     keepCostume=brief.get("costumeLocalization") == "keep")
    prompt_members = [costume.wardrobe_member(m)[0] for m in selected] if look and not group_portrait else selected
    market = None
    if group_portrait and snapshot.get("groupMarketReview"):
        market = ensemble.market_design(snapshot["projectBrief"], costume_review, rule or {})
    solo_market = not group_portrait and snapshot.get("individualMarketReview")
    scene_scoped = solo_market and snapshot.get("sceneScopedCostume")
    market_role = market["storyRole"] if market else None
    if solo_market:
        market_direction = individual_market.design(snapshot, costume_review, rule)
        market_role = costume_review["marketLook"]["storyRole"]
        if scene_scoped:
            # Full-series notes can describe the same actor's outfits in other scenes.
            brief = {**brief, "sourceStorySetting": None}
            individual_market.check_scene_fields(costume_review["outfit"], design, market_role,
                                                 costume_review["marketLook"]["hairMakeup"], costume_review["marketLook"]["casting"])
    lettering = None
    if snapshot.get("readableTextReview"):
        extra["textPlan"] = readable_text.check_plan(snapshot["textTargetLanguage"], text_review, design, members)
        lettering = readable_text.direction(text_review)
    prompt = render_group_prompt(brief, prompt_members, design, group_portrait=group_portrait,
                                 market_role=market_role, readable_text=lettering)
    if solo_market:
        prompt += "\n" + market_direction
    if look and "expectedPeopleCount" in look:
        prompt += f"\n本组共 {look['expectedPeopleCount']} 人同框，每人只出现一次。"
    if snapshot.get("palettePolicy") == "redesign" and brief.get("costumeLocalization") != "keep":
        prompt += ("\n服装按本组已结合原片取材、资产简介、人物设定和本场剧情选定的配色与纹样绘制。"
                   "保留项目或剧情指定的局部特征，其余在正常景别应与原片一眼可辨。")
    if (queue.environment == "test" or artwork_version(snapshot) == 2) and casting.human(snapshot):
        direction, review = check_costume(costume_review, queue, project, key, selected, brief,
                                          sources, (detail.get("repaintTask") or {}).get("runId"))
        if scene_scoped:
            direction = individual_market.scene_costume_direction(review, keep=brief.get("costumeLocalization") == "keep")
        elif rule and rule["category"] == "free" and review["source"] == "frame" and review.get("visibleDifference"):
            comparison = review["visibleDifference"]
            if comparison.startswith(("原帧", "原片", "旧款")):
                # Source facts remain attached to this generation. The image service
                # receives only the chosen garment and its new structural axis.
                direction = direction.replace("\n同一景别可见的设计：" + comparison, "")
        prompt += "\n" + direction
        extra["costumeReview"] = review
    if extra.get("costumeReview") and not group_portrait:
        faces = artwork_folder(queue, project) / "faces"
        task = detail.get("repaintTask") or {}
        refs = casting.confirmed_sources(queue, project, snapshot, task, faces)
        if snapshot.get("lookReviewVersion") == 2 and task.get("runId"):
            extra["confirmedCastChecked"] = True
        crop = costume_review.get("confirmedFaceCrop")
        if crop is not None:
            if (not isinstance(crop, list) or len(crop) != 4 or any(type(n) is not int for n in crop)
                    or not costume_review.get("confirmedFaceAssetId") or not costume_review.get("confirmedFaceVariantId")):
                raise ValueError("沿用定脸时须指定已确认的同人主图资产、版本及正脸裁区的四个整数坐标")
        if refs or crop is not None:
            extra["castingSelection"], face = casting.confirmed_reference(
                faces, refs, costume_review.get("confirmedFaceAssetId"),
                variant=costume_review.get("confirmedFaceVariantId"), crop=crop, pin=not preview)
        else:
            casting.refresh_minor_inventory(queue, project, faces, task, members=members)
            person, choice, portrait = casting.casting_state(faces, snapshot)
            if (snapshot.get("individualMarketReview") and choice and not choice.get("portraitSha256")
                    and choice.get("marketCasting") != casting_plan):
                raise ValueError("首次定脸须与本轮 face-choice 核定的目标国家、年代及选角依据一致")
            face = casting.selected_reference(faces, choice, portrait)
            if artwork_version(snapshot) == 2:
                extra["castingSelection"] = casting.selection(person, choice)
        if face:
            extra["faceReference"] = str(face)
            if artwork_version(snapshot) == 2:
                extra["faceReferenceSha256"] = hashlib.sha256(face.read_bytes()).hexdigest()
            prompt += f"\n人物面部参考图（作为图像输入附上）：{face}\n沿用参考图的面孔，按本组剧情设计妆发服饰。"
            if scene_scoped:
                prompt += "参考只用于五官与面部轮廓，发饰、耳饰、领口和衣件以本场明确选用的造型为准。"
    if look is not None:
        extra["lookReview"] = look
        costume.check_required_palette(rule or {}, look["storyColors"])
        costume.check_story_colors(look["storyColors"], review["outfit"], cohorts=review.get("cohorts"))

    if rule:
        if not scene_scoped:
            prompt += "\n本场用途与必留特征：" + "、".join([rule["purpose"], *rule["mustKeep"]])
        costume.validate_sent(prompt, rule, review, group_portrait=group_portrait)
    if look is not None:
        directions = prompt.partition("\n本组转绘设计\n")[2]
        costume.check_color_directions(look["storyColors"], directions)
    if group_portrait:
        if market:
            portraits = casting.ensemble_portraits(folder / "faces", snapshot, market["knownPeople"])
            prompt += "\n" + ensemble.market_direction(market, portraits)
            extra["groupFaceDigests"] = {person: ref["sha256"] for person, ref in portraits.items()}
        ensemble.check_layout(prompt.partition("\n本组转绘设计\n")[2])
    record = {"inputId": key, "referenceAssetId": selected[0]["assetId"] if len(selected) == 1 else None,
              "referenceAssetIds": member_ids(selected), **extra, "prompt": prompt}
    if preview:
        return {"prompt": prompt, "generationId": None} if structured else prompt
    if (folder / "approvals" / (digest_record(member_ids(members)) + ".json")).exists():
        redraw = redraw_group(queue, project, key, "已开始生成新版提示词")
        if redraw.get("alreadyDelivered"):
            record["postCloseDraft"] = True
    traced = artwork_version(snapshot) == 2 and (casting.human(snapshot) or snapshot.get("readableTextReview"))
    if traced:
        record["attemptId"] = uuid.uuid4().hex
    digest = digest_record(record if traced or extra.get("costumeReview") else prompt)
    path = folder / "prompts" / key / (digest + ".json")
    write_record(path, record)
    if traced:
        with (path.parent / "generation.lock").open("a+b") as lock:
            acquire(lock)
            if look is not None:
                if look_file.is_file() and read_record(look_file) != look:
                    raise ValueError("本组已由另一执行进程核定主体或剧情颜色，请回读取材")
                write_record(look_file, look)
            if assessment:
                if requirement_file.exists() and read_record(requirement_file) != rule:
                    raise ValueError("本套造型已有其他已核定的来源约束，请回读取材")
                write_record(requirement_file, rule)
            if not record.get("postCloseDraft"):
                write_record(path.parent / "current-generation.json", {"generationId": digest})
    return {"prompt": prompt, "generationId": digest if traced else None} if structured else prompt


def correct_confirmed_face(queue, project, run, asset, digest, file, review_path):
    check_access(queue, project)
    task = queue.detail(project)
    work = queue.workdir(project, run)
    closed = read_record(work / "upload-verification.json")
    if ((task.get("status"), task.get("runId")) != (2, run) or task["done"] != task["total"]
            or (closed.get("projectId"), closed.get("runId"), closed.get("complete")) != (project, run, True)):
        raise ValueError("结轮修图须先核实本轮全部回执")
    prior = closed.get("verifiedOutputs", {}).get(asset)
    folder = artwork_folder(queue, project)
    review = read_record(review_path)
    key = review["inputId"]
    snapshot = load_input(queue, project, key)
    queue.check_group_scope(snapshot)
    if not prior or member_ids(snapshot["members"]) != [asset] or not casting.human(snapshot):
        raise ValueError("结轮换脸需要已交的单一人物代表")
    with file.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if content_type(data) != "image/png" or hashlib.sha256(data).hexdigest() != digest or digest == prior["sha256"]:
        raise ValueError("修正版 PNG 与指定的新摘要不符")
    check_face_review(folder, snapshot, {"inputId": key, "sha256": digest, "faceReview": review})
    _, gen = generation_record(folder, key, review["generationId"], current=False)
    selected = gen.get("castingSelection") or {}
    refs = casting.confirmed_sources(queue, project, snapshot, task, folder / "faces")
    if (not gen.get("postCloseDraft") or not selected.get("faceCrop")
            or not any(all(selected.get(k) == ref[k] for k in ("assetId", "variantId", "personId")) for ref in refs)):
        raise ValueError("须使用已验收的结轮修图草稿，来源人物和主图版本须仍然一致")
    route = "/projects/" + quote(project, safe="") + "/assets/" + quote(asset, safe="")
    state_path = work / "post-close-corrections" / (digest + ".json")
    with upload_lock(work, asset):
        queue.check_write_hold(project, run, operation="upload-primary", members=[asset], digest=digest)
        state = read_record(state_path) if state_path.exists() else None
        info = queue.request(route)
        if (info.get("assetId") != asset or info.get("linkGroupId") or set(member_ids(info["linkGroupMembers"])) - {asset}
                or (info.get("sourceImage") or {}).get("variantId") != snapshot["members"][0]["sourceVariantId"]):
            raise ValueError("修图目标的成员、关联或原图版本发生变化")
        before = info["primaryImage"]["variantId"]
        if state is None:
            baseline = queue.request(route + "/candidates")
            token = baseline.get("correctionToken")
            if (before != prior["variantId"] or baseline.get("primaryVariantId") != before or not token
                    or baseline.get("runId") != run or baseline.get("linkGroupId") or member_ids(baseline["memberIds"]) != [asset]):
                raise ValueError("平台修图凭证的轮次、主图或成员不符")
            queue.check_write_hold(project, run, operation="upload-primary", members=[asset], digest=digest)
            state = dict(projectId=project, runId=run, assetId=asset, memberIds=[asset], previous=prior,
                         sha256=digest, generationId=review["generationId"], stage="submitted")
            write_record(state_path, state)
            receipt = queue.request(route + "/candidates", "POST", data=data, params={"setAsPrimary": "true"},
                                    protocol_headers={"X-Repaint-Correction-Token": token})
            state["receipt"] = {k: receipt[k] for k in ("assetId", "variantId", "runId", "done") if k in receipt}
            write_record(state_path, state)
            info = queue.request(route)
        primary = info["primaryImage"]
        version = primary["variantId"]
        listed = next((r for r in queue.assets(project, categories=("character",))["items"] if r["assetId"] == asset), {})
        if (state["assetId"] != asset or state["previous"] != prior or version == prior["variantId"]
                or info.get("assetId") != asset or info.get("linkGroupId") or set(member_ids(info["linkGroupMembers"])) - {asset}
                or state.get("receipt", {}).get("assetId", asset) != asset
                or state.get("receipt", {}).get("variantId", version) != version
                or (listed.get("primaryImage") or {}).get("variantId") != version
                or primary_digest(listed["primaryImage"]) != digest):
            raise ValueError("修图已进入对账，尚未核实新主图和摘要")
        state.update(stage="verified", variantId=version)
        write_record(state_path, state)
        return state


def generation_record(folder, key, generation, *, current):
    if not isinstance(generation, str) or not re.fullmatch("[0-9a-f]{64}", generation):
        raise ValueError("须提供本次出图的 generationId")
    directory = folder / "prompts" / key
    if current and read_record(directory / "current-generation.json").get("generationId") != generation:
        raise ValueError("已生成新的提示词，请使用本次初稿或重绘的 generationId")
    record = read_record(directory / (generation + ".json"))
    if (digest_record(record) != generation or record.get("inputId") != key or
            not (record.get("costumeReview") or record.get("textPlan")) or not record.get("attemptId")):
        raise ValueError("生成记录与本组提示词或服饰预检不符")
    # The generation digest already includes this input ID. A second digest
    # directory here made otherwise valid Windows archives impossible to clean.
    output = folder / "generation-outputs" / (generation + ".json")
    if not output.is_file():
        legacy = io_path(directory / (generation + ".output.json"))
        if legacy.is_file():
            output = legacy
    return output, record


def record_generation(queue, project, key, generation, file):
    check_access(queue, project)
    snapshot = load_input(queue, project, key)
    plan, _ = verified_plan(queue, project)
    check_production_workflow(queue, plan)
    detail = queue.request("/projects/" + quote(project, safe=""))
    validate_input(queue, project, snapshot, detail, brief=preparation_brief(queue, project, detail, plan))
    if artwork_version(snapshot) != 2 or not (casting.human(snapshot) or snapshot.get("readableTextReview")):
        raise ValueError("本组没有逐稿预检")
    folder = artwork_folder(queue, project)
    with file.open("rb") as source:
        data = source.read(MAX_BYTES + 1)
    if content_type(data) != "image/png":
        raise ValueError("生成结果须为 PNG")
    result = {"inputId": key, "generationId": generation, "sha256": hashlib.sha256(data).hexdigest()}
    directory = folder / "prompts" / key
    if not directory.is_dir():
        raise ValueError("请先生成并核对本组提示词")
    with (directory / "generation.lock").open("a+b") as lock:
        acquire(lock)
        path, _ = generation_record(folder, key, generation, current=False)
        if path.is_file():
            if read_record(path) != result:
                raise ValueError("这次生成已绑定其他 PNG，重绘须重新取得提示词")
            return result
        write_record(path, result)
    return result


def rejection_path(folder, kind, key, digest):
    # A scoped digest fits on Windows even under the full production project UUID.
    legacy = io_path(folder / kind / key / (digest + ".json"))
    return legacy if legacy.is_file() else folder / kind / (digest_record([key, digest]) + ".json")


def check_generation(folder, approval, *, current=False):
    review = approval["faceReview"]
    observation = review.get("costumeObservation")
    if not isinstance(observation, str) or not observation.strip():
        raise ValueError("须记录本次 PNG 与服饰预检相符的实际可见特征")
    key, generation = approval["inputId"], review.get("generationId")
    path, record = generation_record(folder, key, generation, current=current)
    reference = record.get("faceReferenceSha256")
    if reference and reference not in (review.get("sourceSha256"), review.get("portraitSha256")):
        raise ValueError("本次生成使用的参考脸与验收记录的 sourceSha256 或 portraitSha256 不一致")
    expected = {"inputId": key, "generationId": generation, "sha256": approval["sha256"]}
    if not path.is_file() or read_record(path) != expected:
        raise ValueError("PNG 未与本次生成绑定或摘要已变化")
    if record.get("layout") == "groupPortrait" and rejection_path(folder, "rejected-layouts", key, approval["sha256"]).is_file():
        raise ValueError("这张群像已因分栏或重复展示退回，请重绘后重新验收")
    if record.get("costumeRequirement") or "groupFaceDigests" in record:
        rejection = rejection_path(folder, "rejected-costumes", key, approval["sha256"])
        if rejection.is_file():
            raise ValueError("这份 PNG 已因服饰不符退回，请重绘后重新验收")
    colors = record.get("lookReview", {}).get("storyColors")
    if colors:
        visual = review.get("costumeVisual") or {}
        if not isinstance(visual, dict) or not isinstance(visual.get("colors"), dict):
            raise ValueError("须记录实际 PNG 中指定衣件的颜色 costumeVisual.colors")
        views = ("ensemble",) if record.get("layout") == "groupPortrait" else ("front", "side", "back")
        observations = [visual[view] for view in views if isinstance(visual.get(view), str)]
        costume.check_color_directions(colors, *observations, observation, review.get("observation", ""))
        costume.check_story_colors(colors, "\n".join(observations), observed=visual["colors"], cohorts=visual.get("cohorts"))
    if record.get("costumeRequirement"):
        costume.check_visible(record["costumeRequirement"], review, record["costumeReview"], record["keepCostume"],
                              group_portrait=record.get("layout") == "groupPortrait")
    return record


def save_approval(queue, project, approval, snapshot):
    folder = artwork_folder(queue, project)
    ids = approval["memberIds"]
    path = folder / "approvals" / (digest_record(ids) + ".json")

    def record_approval():
        prior = read_record(path) if path.is_file() else {}
        if prior.get("redrawPending") and prior["inputId"] == approval["inputId"] and prior["sha256"] == approval["sha256"]:
            raise ValueError("该 PNG 已退回重绘，请验收新版成图")
        human = casting.human(snapshot)
        localized = snapshot.get("readableTextReview")
        traced = (human or localized) and artwork_version(snapshot) == 2
        with ((folder / "prompts" / approval["inputId"] / "generation.lock").open("a+b") if traced else nullcontext()) as lock:
            generation = None
            if traced:
                acquire(lock)
            if localized:
                check_text_approval(folder, snapshot, approval, current=True)
            elif traced:
                generation = check_generation(folder, approval, current=True)
                if not generation.get("layout") and "castingSelection" not in generation and path.is_file() and read_record(path) == approval:
                    generation = None  # Idempotent readmission of an already accepted legacy output.
            group_review = (generation or {}).get("costumeReview", approval.get("faceReview"))
            if snapshot.get("lookReviewVersion") == 2:
                collective = generation["lookReview"]["subjectKind"] == "group"
            else:
                collective = queue.environment == "test" and human and ensemble.applies(snapshot["members"], group_review)
            if human and not collective and (queue.environment == "test" or traced):
                casting.check_review(folder / "faces", snapshot, approval["faceReview"], pin=True, generation=generation)
            write_record(path, approval)

    # Order the local acceptance against start binding the dispatch. Release the
    # plan lock before taking the upload lock, which also guards reconciliation.
    with (folder.parent / "links.lock").open("a+") as lock:
        acquire(lock)
        plan, _ = verified_plan(queue, project)
        run = plan.get("boundRunId")
        work = queue.workdir(project, run)
        archive = work / "pre-dispatch-links.json"
        assigned = read_record(archive).get("dispatchedItems", {}) if run and archive.is_file() else {}
        asset = next((rep for rep, group in assigned.items() if group == ids), None)
        if asset is None:
            record_approval()
            return
    with upload_lock(work, asset):
        has_journal = False
        acknowledged = False
        for log in ("upload-acks", "upload-verified", "upload-pending"):
            record = work / log / record_name(asset)
            if record.is_file():
                has_journal = True
                state = read_record(record)
                if (log == "upload-acks" and state.get("assetId") == asset
                        and state.get("sha256") == approval["sha256"] and check_receipt(state.get("receipt"), asset, run)):
                    acknowledged = True
                submitted = log != "upload-pending" or state.get("attempts") or state.get("readOnly")
                if submitted and state.get("sha256") != approval["sha256"]:
                    file = folder / "accepted" / approval["inputId"] / (approval["sha256"] + ".png")
                    if (log == "upload-pending" and queue.environment == "prod"
                            and (state.get("projectId"), state.get("runId"), state.get("assetId")) == (project, run, asset)
                            and not any((work / j / record.name).exists() for j in ("upload-acks", "upload-verified"))
                            and verified_ratio_crop(work, state, file)):
                        has_journal = False  # Queue this new digest for a named, normally reviewed submission.
                        continue
                    raise ValueError("已发起回传或已有回执，请保留原验收图并核对本轮回执")
        if acknowledged and path.is_file():
            prior = read_record(path)
            if not prior.get("redrawPending") and all(prior.get(k) == approval[k] for k in ("inputId", "memberIds", "sha256")):
                # Keep the accepted generation and its receipt when replaying identical bytes.
                return
        record_approval()
        if not has_journal and queue.environment == "prod":
            return {"runId": run, "assetId": asset, "memberIds": ids, "sha256": approval["sha256"]}


def accept_artwork(queue, project, key, file, face_review=None, *, text_review=None, deliver_ready=True):
    check_access(queue, project)
    plan, _ = verified_plan(queue, project)
    check_production_workflow(queue, plan)
    snapshot = load_input(queue, project, key)
    detail = queue.request("/projects/" + quote(project, safe=""))
    validate_input(queue, project, snapshot, detail, brief=preparation_brief(queue, project, detail, plan))
    ids = member_ids(snapshot["members"])
    with file.open("rb") as source:
        data = source.read(MAX_BYTES + 1)
    if content_type(data) != "image/png":
        raise ValueError("验收成品须为 PNG")
    if snapshot["members"][0]["type"] == "scene":
        check_scene_header(data[:24], file)
    digest = hashlib.sha256(data).hexdigest()
    folder = artwork_folder(queue, project)
    approval = {"inputId": key, "memberIds": ids, "sha256": digest}
    if face_review is not None:
        approval["faceReview"] = read_record(face_review)
    if snapshot.get("readableTextReview") and text_review is not None:
        approval["textReview"] = read_record(text_review)
    try:
        check_face_review(folder, snapshot, approval)
    except (costume.CostumeMismatch, ensemble.RepeatedLayout, readable_text.TextMismatch) as exc:
        # check_generation already cross-checked this exact output hash. Persist
        # the negative observation so a resumed worker cannot clear it by relabelling.
        if artwork_version(snapshot) != 2:
            raise
        rejected = "rejected-layouts" if isinstance(exc, ensemble.RepeatedLayout) else "rejected-costumes"
        if isinstance(exc, readable_text.TextMismatch):
            rejected = "rejected-text"
        with (folder / "prompts" / key / "generation.lock").open("a+b") as lock:
            acquire(lock)
            path = (rejection_path(folder, rejected, key, digest) if snapshot.get("lookReviewVersion") == 2 or rejected == "rejected-text"
                    else folder / rejected / key / (digest + ".json"))
            write_record(path, {**approval, "reason": str(exc)})
        raise
    directory = folder / "accepted" / key
    directory.mkdir(parents=True, exist_ok=True)
    out = directory / (digest + ".png")
    tmp = tempfile.NamedTemporaryFile(dir=directory, delete=False)
    temp_path = Path(tmp.name)
    try:
        with tmp:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        temp_path.replace(out)
    finally:
        temp_path.unlink(missing_ok=True)
    queued = save_approval(queue, project, approval, snapshot)
    if queued:
        active = detail.get("repaintTask") or {}
        if (active.get("runId") == queued["runId"] and active.get("status") == 3 and any(
                i["assetId"] == queued["assetId"] and i.get("done") is False
                and member_ids(i["memberIds"]) == ids for i in active["items"])):
            return {**approval, "queuedUpload": queued}
    delivery = auto_deliver(queue, project, only_members=ids) if deliver_ready else None
    return {**approval, "delivery": delivery} if delivery is not None else approval


def match_dispatch_input(queue, project, detail, item, key):
    ids = member_ids(item["memberIds"])
    expected = load_input(queue, project, key)
    if member_ids(expected["members"]) != ids:
        raise ValueError("取材记录与派单成员不一致")
    sources = validate_input(queue, project, expected, detail)
    # The dispatch can select a different frame from the current asset source.
    asset = item["assetId"]
    if (item["inputUrl"] != sources[asset] and
            media_digest(item["inputUrl"], max_bytes=None) != media_digest(sources[asset], max_bytes=None)):
        raise ValueError("派单原图与本组成图使用的原图不同")


def dispatch_artwork(queue, project, detail, item):
    folder = artwork_folder(queue, project)
    ids = member_ids(item["memberIds"])
    path = folder / "approvals" / (digest_record(ids) + ".json")
    if not path.is_file():
        return {}
    try:
        key = read_record(path)["inputId"]
        match_dispatch_input(queue, project, detail, item, key)
        file = approved_image(folder, ids, key)
        if not file:
            raise ValueError("本地验收成图缺失或摘要已变化")
    except (FileNotFoundError, ValueError) as exc:
        return {"preparationIssue": str(exc)}
    # approved_image has verified that the PNG hashes to its archive filename.
    return {"preparedImage": file, "preparedSha256": Path(file).stem}


def check_claimed_look_scope(queue, project, run, bound):
    if bound:
        return
    if queue.environment == "prod" and getattr(queue, "assigned_look_review_version", 1) == 2:
        raise ValueError("本轮派单已固定主体与服饰规则，请先核验本轮归组并开工")
    if queue.environment == "test" and getattr(queue, "claim_protocol", False):
        _, owner = repaint_claim.saved(queue, project, run)
        if owner.get("lookReviewVersion") == 2:
            raise ValueError("本轮领取已固定主体与服饰规则，请先核验本轮归组并开工")


def check_artwork_upload(queue, project, task, item, file, digest):
    folder = artwork_folder(queue, project)
    file = file.resolve()
    archived = queue.workdir(project, task["runId"]) / "pre-dispatch-links.json"
    accepted_file = file.is_relative_to((folder / "accepted").resolve())
    bound = read_record(archived) if archived.is_file() else {}
    check_production_workflow(queue, bound)
    if text_review_applies(queue, item) and not bound.get("verified"):
        raise ValueError("正式服道具和场景须先绑定本轮已核验的归组和文字验收")
    if casting.human({"members": [item]}):
        check_claimed_look_scope(queue, project, task["runId"], bound)
    if not accepted_file and not ((preparing_dispatch(queue, project) or artwork_version(bound) == 2) and bound):
        if queue.environment == "test" and casting.human({"members": [item]}) and ensemble.applies([item]):
            raise ValueError("群像须按组目视验收后交付，请使用本轮已核验的群像 PNG")
        return  # Ordinary run-specific uploads use their original checks.
    check_access(queue, project)
    ids = member_ids(item["memberIds"])
    if archived.is_file():
        assigned = bound.get("dispatchedItems")
        if assigned is not None and assigned.get(item["assetId"]) != ids:
            raise ValueError("派单代表或成员与本轮首次绑定的清单不一致")
    record = folder / "approvals" / (digest_record(ids) + ".json")
    if not record.is_file():
        raise ValueError("该派单成员组合尚无验收图")
    approval = read_record(record)
    key = approval.get("inputId", "")
    if (approval.get("memberIds") != ids or approval.get("sha256") != digest
            or not re.fullmatch("[0-9a-f]{64}", key)
            or (accepted_file and file != (folder / "accepted" / key / (digest + ".png")).resolve())):
        raise ValueError("成图与当前分组的验收记录不一致")
    snapshot = load_input(queue, project, key)
    if text_review_applies(queue, item) and not snapshot.get("readableTextReview"):
        raise ValueError("道具或场景缺少本轮的目标语言验收")
    check_face_review(folder, snapshot, approval, for_delivery=True)
    if snapshot.get("lookReviewVersion") == 2:
        _, generation = generation_record(folder, key, approval["faceReview"]["generationId"], current=True)
        dispatch_path = queue.workdir(project, task["runId"]) / "dispatch.json"
        dispatch = read_record(dispatch_path) if dispatch_path.is_file() else {}
        pending_face = set(dispatch.get("continuityReviewPending") or []).intersection(ids)
        if pending_face and (generation.get("castingSelection") or {}).get("source") != "platform":
            raise ValueError("本组已登记跨集定脸差异，请使用经核实的已确认主图重绘后交付")
        if generation.get("confirmedCastChecked"):
            refs = casting.confirmed_sources(queue, project, snapshot, task, folder / "faces")
            selected = generation["castingSelection"]
            if refs or selected.get("source") == "platform":
                if not any(all(selected.get(k) == ref[k] for k in ("personId", "assetId", "variantId")) for ref in refs):
                    raise ValueError("平台已确认的参考脸发生变化，请按最新主图重新核对并重绘本项")
    detail = queue.request("/projects/" + quote(project, safe=""))
    active = detail.get("repaintTask") or {}
    if active.get("runId") != task["runId"] or active.get("status") != 3:
        raise ValueError("本轮已不在交付状态")
    match_dispatch_input(queue, project, detail, item, key)


def deliver_groups(queue, project, run, *, images=None):
    check_access(queue, project)
    task = queue.detail(project)
    if task.get("runId") != run or task.get("status") not in (2, 3):
        raise ValueError("请先按平台当前派单开工")
    if images is not None:
        representatives = {item["assetId"] for item in task["items"]}
        if not images or images.keys() - representatives:
            raise ValueError("回传清单包含本轮代表项以外的资产")
        for item in task["items"]:
            asset = item["assetId"]
            if asset in images and item.get("done") is False:
                queue.check_write_hold(project, run, operation="upload-primary", members=member_ids(item["memberIds"]),
                                       digest=images[asset])
    work = queue.workdir(project, run)
    interrupted = any(i.get("done") and (work / "upload-pending" / record_name(i["assetId"])).is_file()
                      for i in task["items"])
    checked = reconcile_completed(queue, project, run, selected=None if interrupted else images)
    if checked["issues"]:
        return {"projectId": project, "runId": run, "delivered": [], "skipped": checked["issues"],
                "stage": "awaiting-receipt-verification"}
    result = deliver_approved(queue, project, task, images=images)
    result["skipped"].extend(checked["journalIssues"])
    return result


def ready_uploads(queue, project, task):
    """Recover unsent accepted images from their durable approvals and the bound dispatch."""
    work = queue.workdir(project, task["runId"])
    archive = work / "pre-dispatch-links.json"
    if not archive.is_file() or drawing_paused(queue, project):
        return []
    bound = read_record(archive)
    run = task["runId"]
    if (bound.get("projectId"), bound.get("environment"), bound.get("boundRunId"), bound.get("verified")) != (
            project, queue.environment, run, True):
        return []
    seed = bound.get("runId") or run
    folder = artwork_folder(queue, project)
    result = []
    for item in task["items"]:
        asset = item["assetId"]
        if item["done"] is not False or not item.get("inputUrl"):
            continue
        ids = member_ids(item["memberIds"])
        if (bound.get("dispatchedItems") or {}).get(asset) != ids:
            continue
        name = record_name(asset)
        if any((work / journal / name).exists() for journal in ("upload-acks", "upload-verified")):
            continue
        try:
            pending = work / "upload-pending" / name
            state = read_record(pending) if pending.exists() else None
            if state is not None and (not local_ratio_hold(state) or
                    (state.get("projectId"), state.get("runId"), state.get("assetId")) != (project, run, asset)):
                continue
            check_scope(work, project, run, item)
            if seed != run:
                check_scope(queue.workdir(project, seed), project, seed, item)
            approval = read_record(folder / "approvals" / (digest_record(ids) + ".json"))
            key = approval["inputId"]
            if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{64}", key):
                continue
            file = approved_image(folder, ids, key)
            if file and (state is None or verified_ratio_crop(work, state, file)):
                result.append({"assetId": asset, "memberIds": ids, "sha256": Path(file).stem})
        except (KeyError, ValueError, OSError):
            continue
    return result


def deliver_approved(queue, project, task, *, only_members=None, automatic=False, skip_pending=False, images=None):
    run = task["runId"]
    require_dispatch(queue, project, task)
    folder = artwork_folder(queue, project)
    delivered, skipped = [], []
    done = 0
    for item in task["items"]:
        asset = item["assetId"]
        if images is not None and asset not in images:
            continue
        ids = member_ids(item["memberIds"])
        if only_members is not None and ids != only_members:
            continue
        if item["done"] and images is None:
            done += 1
            continue
        if skip_pending and (queue.workdir(project, run) / "upload-pending" / record_name(asset)).exists():
            continue
        path = folder / "approvals" / (digest_record(ids) + ".json")
        if not path.is_file():
            if not automatic:
                skipped.append({"assetId": asset, "reason": "该派单成员组合尚无验收图"})
            continue
        try:
            approval = read_record(path)
            key, digest = approval["inputId"], approval["sha256"]
            if not all(isinstance(token, str) and re.fullmatch("[0-9a-f]{64}", token) for token in (key, digest)):
                raise ValueError("成图验收记录无效")
            if images is not None and digest != images[asset]:
                raise ValueError("指定 PNG 摘要与当前验收图不符")
            receipt = queue.deliver(project, run, asset, folder / "accepted" / key / (digest + ".png"))
        except (PlatformError, requests.RequestException) as exc:
            if not automatic:
                raise
            skipped.append({"assetId": asset, "reason": str(exc) if isinstance(exc, PlatformError) else type(exc).__name__})
            if isinstance(exc, PlatformError) and exc.status == 429:
                break
            continue
        except (KeyError, ValueError, FileNotFoundError) as exc:
            skipped.append({"assetId": asset, "reason": str(exc)})
            continue
        (delivered if receipt.get("done") else skipped).append(receipt)
    return {"projectId": project, "runId": run, "alreadyDone": done, "delivered": delivered, "skipped": skipped}


def auto_deliver(queue, project, run=None, *, only_members=None, skip_pending=False):
    if queue.environment == "prod":
        return None  # Production batches are submitted explicitly after local acceptance.
    folder = artwork_folder(queue, project)
    request = folder / "request.json"
    if not request.is_file() or drawing_paused(queue, project):
        return None
    try:
        # Re-read after persisting an approval or receiving the start acknowledgement.
        task = queue.detail(project)
        if task.get("status") != 3 or (run is not None and run != task.get("runId")):
            return None
        run = task["runId"]
        work = queue.workdir(project, run)
        archive = work / "pre-dispatch-links.json"
        if not (work / "started").is_file() or not archive.is_file():
            return None
        plan, _ = verified_plan(queue, project)
        bound = read_record(archive)
        intent = read_record(request)
        key = intent.get("planKey")
        if (plan.get("boundRunId") != run or bound.get("boundRunId") != run or bound.get("verified") is not True
                or plan.get("preparationId") != bound.get("preparationId")
                or intent.get("preparationId", plan.get("preparationId")) != plan.get("preparationId")
                or key != plan_key(bound, project, queue.environment) or key != plan_key(plan, project, queue.environment)):
            return None
        journal_issues = []
        if any(i.get("done") and (work / "upload-pending" / record_name(i["assetId"])).is_file()
               for i in task["items"]):
            checked = reconcile_completed(queue, project, run)
            if checked["issues"]:
                return {"runId": run, "skipped": checked["issues"], "stage": "awaiting-receipt-verification"}
            journal_issues = checked["journalIssues"]
        result = deliver_approved(queue, project, task, only_members=only_members, automatic=True, skip_pending=skip_pending)
        result["skipped"].extend(journal_issues)
        return result
    except (requests.RequestException, PlatformError, ValueError, OSError, KeyError) as exc:
        return {"runId": run, "deferred": type(exc).__name__ if isinstance(exc, requests.RequestException) else str(exc)}
