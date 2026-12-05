"""Scheduler-owned reassignment of an unopened round, with an immutable review batch."""
from contextlib import ExitStack
import hashlib
import json
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from uuid import UUID

if __package__:
    from . import repaint_artwork as artwork
    from .repaint_approval import lock_held
    from .repaint_cleanup import read_record
    from .repaint_delivery import check_scope, member_ids, write_record
    from .repaint_lock import acquire
    from .repaint_settings import settings
else:
    import repaint_artwork as artwork
    from repaint_approval import lock_held
    from repaint_cleanup import read_record
    from repaint_delivery import check_scope, member_ids, write_record
    from repaint_lock import acquire
    from repaint_settings import settings


def uuid(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError("交接需要完整的窗口、项目及轮次 ID")
    return value


def transfer_info(record):
    if "runTransfer" not in record:
        return None
    info = record["runTransfer"]
    if (record["environment"] != "prod" or info["runId"] != record["runId"]
            or uuid(info["to"]) != record["threadId"] or uuid(info["from"]) == info["to"]
            or uuid(info["scheduler"]) != record["schedulerThreadId"]
            or not re.fullmatch("[0-9a-f]{64}", info["batchId"])):
        raise ValueError("轮次交接记录不一致")
    return info


def batch_file(folder, identifier):
    if not re.fullmatch("[0-9a-f]{64}", identifier):
        raise ValueError("无效的复审批次")
    return folder / "batch-reviews" / (identifier + ".json")


def batch_preparation_path(folder, identifier):
    path = batch_file(folder, identifier).with_suffix("") / "pre-dispatch"
    if os.name != "nt":
        return path
    absolute = str(path.absolute())
    if absolute.startswith("\\\\?\\"):
        return Path(absolute)
    if absolute.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + absolute[2:])
    return Path("\\\\?\\" + absolute)


def load_batch(folder, record):
    info = transfer_info(record)
    path = batch_file(folder, info["batchId"])
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != info["batchId"]:
        raise ValueError("复审清单内容已变化")
    batch = json.loads(data)
    if (batch["environment"], batch["projectId"], batch["runId"], batch["targetThreadId"]) != (
            "prod", record["projectId"], folder.name, info["to"]):
        raise ValueError("复审清单与当前派单不匹配")
    return batch


def batch_review_source(folder, record):
    """Identify the human message for independent review of this exact batch."""
    transfer = transfer_info(record)
    if not transfer:
        return None
    batch = load_batch(folder, record)
    message = batch.get("userMessage") or {}
    return {"projectId": batch["projectId"], "runId": batch["runId"], "batchId": transfer["batchId"],
            "groups": len(batch["groups"]), "members": batch["memberCount"],
            "threadId": uuid(message.get("threadId")), "turnId": uuid(message.get("turnId")),
            "userMessageId": uuid(message.get("itemId"))}


def inherited_targets(folder, batch):
    """Describe the prior decision's targets without treating it as a decision on another batch."""
    path = folder / "approval-block.json"
    if not path.is_file():
        return None
    block = read_record(path)
    prior_run = block.get("originalRunId")
    if not prior_run or prior_run == batch["runId"]:
        return None
    prior = read_record(folder.parent / uuid(prior_run) / "approval-block.json")
    for row, run in ((prior, prior_run), (block, batch["runId"])):
        if (row.get("environment"), row.get("projectId"), row.get("runId"), row.get("status"),
                row.get("adminReviewRequired")) != ("prod", batch["projectId"], run, "blocked", True):
            raise ValueError("继承记录与原轮次的拒绝记录不一致")
    def targets(groups, representative, digest_key, members_key):
        members, digests = set(), set()
        if not groups:
            raise ValueError("缺少原操作的资产范围")
        for g in groups:
            ids = member_ids(g[members_key])
            digest = g[digest_key]
            if g[representative] not in ids or not re.fullmatch("[0-9a-f]{64}", digest):
                raise ValueError("审批范围中的代表、成员或文件摘要无效")
            members.update(ids)
            digests.add(digest)
        return members, digests
    old_members, old_images = targets(prior["rejectedGroups"], "representative", "finalSha256", "members")
    copied = targets(block["rejectedGroups"], "assetId", "sha256", "memberIds")
    if copied != (old_members, old_images):
        raise ValueError("继承的拒绝范围与原始记录不符")
    members, images = targets(batch["groups"], "assetId", "sha256", "memberIds")
    return {"priorRunId": prior_run, "priorReviewId": block.get("originalReviewId"),
            "overlappingMembers": len(old_members & members), "overlappingImages": len(old_images & images)}


def held_batch_status(folder, dispatch):
    batch = load_batch(folder, dispatch)
    batch_id = dispatch["runTransfer"]["batchId"]
    review = {"batchId": batch_id, "groups": len(batch["groups"]), "members": batch["memberCount"],
              "status": "awaiting-admin-review"}
    prior = inherited_targets(folder, batch)
    if prior:
        review["priorDecisionScope"] = prior
        if not (prior["overlappingMembers"] or prior["overlappingImages"]):
            review["status"] = "separate-batch-decision-required"
    observed = batch_file(folder, batch_id).with_suffix(".command-review.json")
    if observed.is_file():
        decision = read_record(observed)
        if ((decision.get("projectId"), decision.get("runId"), decision.get("batchId"), decision.get("threadId"))
                != (batch["projectId"], folder.name, batch_id, dispatch["threadId"])
                or decision.get("recordType") != "local-command-review-outcome" or decision.get("decision") != "rejected"
                or not decision.get("reasonVerbatim")):
            raise ValueError("本地拒绝回读与当前复审批次不符")
        # This record reports a refusal. It can never authorize a production request.
        review.update(status="batch-command-denied", reason=decision["reasonVerbatim"], record=str(observed))
    return review


def command_refusal(folder, dispatch):
    transfer = transfer_info(dispatch)
    if transfer and batch_file(folder, transfer["batchId"]).with_suffix(".command-review.json").is_file():
        return held_batch_status(folder, dispatch)
    return None


def validate_groups(batch, task, folder):
    live = {item["assetId"]: item for item in task["items"]}
    seen = set()
    if not batch["groups"] or task["runId"] != batch["runId"]:
        raise ValueError("复审批次为空或轮次已变化")
    for group in batch["groups"]:
        rep = group["assetId"]
        ids = member_ids(group["memberIds"])
        if (rep not in live or rep not in ids or seen.intersection(ids)
                or ids != member_ids(live[rep]["memberIds"])
                or (not live[rep].get("done") and "variantAtReadback" in group
                    and live[rep].get("currentVariantId") != group["variantAtReadback"])
                or not re.fullmatch("[0-9a-f]{64}", group["sha256"])):
            raise ValueError("待复审的代表项、成员或摘要不匹配")
        check_scope(folder, batch["projectId"], batch["runId"], live[rep])
        seen.update(ids)
    if len(seen) != batch["memberCount"]:
        raise ValueError("复审清单的成员总数不匹配")


def check_staged(queue, batch):
    folder = artwork.artwork_folder(queue, batch["projectId"])
    for group in batch["groups"]:
        ids = member_ids(group["memberIds"])
        record = read_record(folder / "approvals" / (artwork.digest_record(ids) + ".json"))
        if (record["sha256"] != group["sha256"] or
                not artwork.approved_image(folder, ids, record["inputId"])):
            raise ValueError("本批独立归档的正脸或 PNG 摘要不匹配")


def source_file(root, relative):
    path = (root / relative).resolve(strict=True)
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError("素材超出本批原始目录")
    return path


def stage_artwork(queue, manifest):
    """Recheck the source versions, existing visual reviews and final artwork in a run-private archive."""
    assignment = queue.assignment
    project, run, folder = assignment.project, assignment.seed, assignment.folder
    record = assignment.check_owner()
    batch = load_batch(folder, record)
    digest = record["runTransfer"]["batchId"]
    manifest = manifest.resolve(strict=True)
    root = manifest.parent
    if not manifest.is_relative_to(folder.parents[1].resolve()) or hashlib.sha256(manifest.read_bytes()).hexdigest() != digest:
        raise ValueError("取材清单与本轮已登记摘要不一致")
    task = queue.detail(project)
    validate_groups(batch, task, folder)
    dest = queue.batch_preparation
    result = dict(runId=run, batchId=digest, groups=len(batch["groups"]), members=batch["memberCount"],
                  artworkDirectory=str(dest / "artwork"))
    dest.parent.mkdir(parents=True, exist_ok=True)
    with (dest.parent / "stage.lock").open("a+b") as lock:
        acquire(lock)
        if dest.exists():
            check_staged(queue, batch)
            return result
        links = read_record(folder / "asset-links.json")
        if ((links.get("environment"), links.get("projectId"), links.get("runId"), links.get("verified"))
                != ("prod", project, run, True)):
            raise ValueError("缺少当前轮次本身的已核验关联回读")
        live_groups = {i["assetId"]: member_ids(i["memberIds"]) for i in task["items"]}
        recorded = {g["representativeAssetId"]: member_ids(g["assetIds"]) for g in links["groups"] if g["verified"] is True}
        if live_groups != recorded:
            raise ValueError("本轮原始关联回读与实时派单分组不一致")
        versions = links["members"]
        shared = folder.parents[1] / "pre-dispatch" / "artwork"
        with TemporaryDirectory(dir=dest.parent) as scratch:
            staged = Path(scratch) / "pre-dispatch"
            queue.batch_preparation = staged
            try:
                write_record(staged / "latest.json", links)
                faces = staged / "artwork" / "faces"
                cast = {"projectId": project, "environment": "prod", "portraits": {}, "assetPersonIds": {}}
                fresh_cast = None
                for group in batch["groups"]:
                    ids = member_ids(group["memberIds"])
                    old = read_record(shared / "approvals" / (artwork.digest_record(ids) + ".json"))
                    key = old["inputId"]
                    if not re.fullmatch("[0-9a-f]{64}", key):
                        raise ValueError("缺少可核实的原片输入摘要")
                    snapshot = read_record(shared / "inputs" / (key + ".json"))
                    if (artwork.digest_record(snapshot) != key or member_ids(snapshot["members"]) != ids
                            or snapshot["projectId"] != project or snapshot["environment"] != "prod"
                            or any((m["sourceVariantId"], snapshot["linkGroupId"], ids) != (
                                versions[m["assetId"]]["originalVersion"], versions[m["assetId"]]["linkGroupId"],
                                member_ids(versions[m["assetId"]]["actualMembers"])) for m in snapshot["members"])):
                        raise ValueError("原片版本或成员与本轮实际关联不一致")
                    write_record(staged / "artwork" / "inputs" / (key + ".json"), snapshot)
                    review = read_record(source_file(root, group["review"]))
                    if (review.get("accepted") is not True or review["sha256"] != group["sha256"]
                            or member_ids(review["memberIds"]) != ids):
                        raise ValueError("目视验收记录与交接 PNG 不一致")
                    image = source_file(root, group["png"])
                    if hashlib.sha256(image.read_bytes()).hexdigest() != group["sha256"]:
                        raise ValueError("PNG 已在移交后被替换")
                    face_review = None
                    person = review.get("personId")
                    if person:
                        if fresh_cast is None:
                            fresh_cast = read_record(source_file(root, "cast.json"))
                        actor = fresh_cast[person]
                        portrait = source_file(root, actor["portrait"])
                        data = portrait.read_bytes()
                        face_sha = hashlib.sha256(data).hexdigest()
                        if (source_file(root, review["portraitPath"]) != portrait or face_sha != review.get("portraitSha256")
                                or not set(ids).issubset(actor["memberIds"]) or person != group.get("person")
                                or not data.startswith(b"\x89PNG\r\n\x1a\n")):
                            raise ValueError("人物与该批已定正脸不一致")
                        faces.mkdir(parents=True, exist_ok=True)
                        filename = face_sha + ".png"
                        (faces / filename).write_bytes(data)
                        cast["portraits"][person] = filename
                        cast["assetPersonIds"].update(dict.fromkeys(ids, person))
                        write_record(faces / "cast.json", cast)
                        face_review = staged / "artwork" / "face-reviews" / (key + ".json")
                        write_record(face_review, dict(decision="approved", inputId=key, sha256=group["sha256"],
                            personId=person, portraitSha256=face_sha, observation=review["visualReview"]))
                    accepted = artwork.accept_artwork(queue, project, key, image, face_review, deliver_ready=False)
                    if accepted["sha256"] != group["sha256"]:
                        raise ValueError("归档 PNG 与仅本批授权的摘要不同")
                check_staged(queue, batch)
                staged.rename(dest)
            finally:
                queue.batch_preparation = dest
    return result


def transfer(queue, assignment, old, new, manifest, digest):
    old, new = uuid(old), uuid(new)
    folder = assignment.folder
    project, run = assignment.project, assignment.seed
    source_dir = folder.parents[1].resolve()
    manifest = manifest.resolve(strict=True)
    if not manifest.is_relative_to(source_dir) or old == new or queue.environment != "prod":
        raise ValueError("须使用本项目的交接清单和不同的正式服执行窗口")
    data = manifest.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("交接清单与指定摘要不同")
    packet = json.loads(data)
    if (packet["environment"], packet["projectId"], packet["runId"], packet["targetThreadId"]) != (
            "prod", project, run, new):
        raise ValueError("交接清单不是指定项目、轮次和新窗口")
    with ExitStack() as stack:
        # Serialize transfers across projects, and exclude scheduler and worker starts.
        for path in (queue.runs_dir / ".dispatch" / "transfer.lock", folder.parent / "worker-turn.lock",
                     folder / "worker.lock"):
            acquire(stack.enter_context(path.open("a+b")), wait=False)
        record = read_record(folder / "dispatch.json")
        scheduler = uuid(record["schedulerThreadId"])
        if (os.environ.get("CODEX_THREAD_ID") != scheduler
                or (record["environment"], record["projectId"], record["runId"], record.get("hostId")) != (
                    "prod", project, run, "local")):
            raise ValueError("只能由该轮已登记的本机正式服调度窗口办理交接")
        change = {"runId": run, "from": old, "to": new, "scheduler": scheduler, "batchId": digest}
        if transfer_info(record):
            if record["runTransfer"] != change:
                raise ValueError("本轮已办理其他交接")
            load_batch(folder, record)
            return change
        if record.get("threadId") != old or record.get("slotReserved") or record.get("hold"):
            raise ValueError("原绑定、预留或暂停状态不允许交接")
        if any(lock_held(p) for p in (folder / "upload-locks").glob("*.lock")):
            raise ValueError("本轮仍有上传正在执行")
        reserve = source_dir / "windows-dispatch-reservation.json"
        if reserve.exists() and read_record(reserve).get("slotReserved"):
            raise ValueError("本项目仍有调度预留")
        for directory in (queue.runs_dir, queue.runs_dir.parent / settings["test"]["runs_directory"]):
            for path in directory.glob("*/auto/*/dispatch.json"):
                prior = read_record(path)
                if prior.get("threadId") == new:
                    raise ValueError("目标窗口已有其他派单")
                if path.parent.parent == folder.parent and prior.get("threadId") not in (old, None):
                    raise ValueError("本项目已有冲突的执行窗口")
        task = queue.detail(project)
        if (task.get("runId"), task.get("status"), task.get("done")) != (run, 1, 0):
            raise ValueError("只可移交仍待领取且零交付的当前轮次")
        validate_groups(packet, task, folder)
        for row in packet["groups"]:
            image = (manifest.parent / row["png"]).resolve(strict=True)
            review = (manifest.parent / row["review"]).resolve(strict=True)
            if not image.is_relative_to(source_dir) or not review.is_relative_to(source_dir):
                raise ValueError("成图和目视验收记录须来自本项目")
            png = image.read_bytes()
            receipt = read_record(review)
            if (not png.startswith(b"\x89PNG\r\n\x1a\n") or hashlib.sha256(png).hexdigest() != row["sha256"]
                    or receipt.get("accepted") is not True or receipt.get("sha256") != row["sha256"]
                    or member_ids(receipt["memberIds"]) != member_ids(row["memberIds"])):
                raise ValueError("交接 PNG 与本项目待复审摘要不匹配")
        dest = batch_file(folder, digest)
        dest.parent.mkdir(exist_ok=True)
        # A crash before publishing dispatch.json leaves only an unreferenced copy.
        with NamedTemporaryFile(dir=dest.parent, delete=False) as stream:
            temp = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            temp.replace(dest)
        finally:
            temp.unlink(missing_ok=True)
        write_record(folder / "dispatch.json", {**record, "threadId": new, "runTransfer": change})
        return change
