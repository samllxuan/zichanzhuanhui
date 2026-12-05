"""Durable reconciliation of individual repaint uploads."""
import hashlib
import io
import json
import os
import re
import tempfile
import time
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qs, quote, urljoin, urlsplit

import requests

if __package__:
    from . import repaint_approval
    from .check_scene_ratio import check_scene_header
    from .repaint_cleanup import clean_run, io_path, read_record
    from .repaint_lock import acquire
else:
    import repaint_approval
    from check_scene_ratio import check_scene_header
    from repaint_cleanup import clean_run, io_path, read_record
    from repaint_lock import acquire


MAX_BYTES = 10 * 1024 * 1024
MAX_POSTS = 10
MAX_RECHECK_DELAY = 60
# After a worker dies the POST may still be in flight through its 120s read timeout.
INTERRUPTED_POST_GRACE = 150
LOCAL_RATIO_HOLD = "本次导出尺寸未通过精确16:9，已发起的上传仅回读，保留原摘要；禁止续传原图。"


class PlatformError(RuntimeError):
    def __init__(self, message, status, retry_after=None, candidate_saved=False):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        self.candidate_saved = candidate_saved

    def backoff(self):
        try:
            if self.retry_after and self.retry_after.strip().isdigit():
                return int(self.retry_after)
            return max(0, parsedate_to_datetime(self.retry_after).timestamp() - time.time())
        except (TypeError, ValueError, OverflowError, AttributeError):
            return 60


def replace_record(source, target):
    # Windows can briefly deny a rename while another handle is open.
    # Retry only the local rename, using the same fully written file.
    for delay in (0.025, 0.05, 0.1, 0.2, 0.4, None):
        try:
            source.replace(target)
            return
        except OSError as exc:
            if delay is None or getattr(exc, "winerror", None) not in (5, 32, 33):
                raise
            time.sleep(delay)


def write_record(path, data):
    path = io_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8")
    tmp = Path(stream.name)
    try:
        with stream:
            json.dump(data, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        replace_record(tmp, path)
    except BaseException as exc:
        try:
            tmp.unlink(missing_ok=True)
        except OSError as cleanup_error:
            exc.add_note(f"清理临时回执 {tmp} 时失败：{cleanup_error}")
        raise


def record_name(asset):
    return hashlib.sha256(asset.encode()).hexdigest() + ".json"


def output_path(file, folder):
    location = file.resolve()
    return str(location.relative_to(folder) if location.is_relative_to(folder) else location)


def content_type(data):
    if len(data) > MAX_BYTES:
        raise ValueError("回传文件超过 10 MiB")
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        from PIL import Image
        try:
            with io.BytesIO(data) as stream:
                with Image.open(stream, formats=["PNG"]) as png:
                    png.verify()
                # Pillow verifies chunks up to IEND, excluding its length and CRC.
                if data[stream.tell()-8:stream.tell()+4] != b"\0\0\0\0IEND\xaeB\x60\x82":
                    raise ValueError("缺少完整 PNG 结束块")
                stream.seek(0)
                with Image.open(stream, formats=["PNG"]) as png:
                    for frame in range(png.n_frames):
                        png.seek(frame)
                        png.load()
        except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
            raise ValueError("PNG 文件不完整或无法解码，请重新导出") from exc
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    raise ValueError("回传文件须为 PNG、JPEG、WebP 或 GIF")


def media_digest(url, *, max_bytes=MAX_BYTES, output=None):
    # Fetch original bytes without the platform credentials or implicit netrc auth.
    with requests.Session() as media:
        media.trust_env = False
        for _ in range(6):
            parts = urlsplit(url)
            if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
                raise ValueError("平台主图需要 HTTPS 媒体地址")
            with media.get(url, stream=True, allow_redirects=False, timeout=(12, 90),
                           proxies=requests.utils.get_environ_proxies(url)) as response:
                if response.is_redirect:
                    url = urljoin(url, response.headers["Location"])
                    continue
                if response.status_code != 200:
                    raise ValueError(f"主图字节核对失败，HTTP {response.status_code}")
                digest = hashlib.sha256()
                total = 0
                for block in response.iter_content(65536):
                    total += len(block)
                    if max_bytes is not None and total > max_bytes:
                        raise ValueError("平台主图超出成图大小范围")
                    digest.update(block)
                    if output is not None:
                        output.write(block)
                return digest.hexdigest()
    raise ValueError("主图重定向次数过多")


def primary_digest(image):
    urls = list(dict.fromkeys(url for url in (image.get("bucketUrl"), image.get("url")) if url))
    if not urls:
        raise ValueError("平台未返回生效主图地址")
    for url in urls:
        try:
            return media_digest(url)
        except (ValueError, requests.RequestException):
            if url == urls[-1]:
                raise


def member_ids(rows):
    if not isinstance(rows, list):
        raise ValueError("平台未返回关联成员清单")
    ids = [x.get("assetId") if isinstance(x, dict) else x for x in rows]
    if not all(isinstance(x, str) and x for x in ids) or len(set(ids)) != len(ids):
        raise ValueError("关联成员编号不完整或重复")
    return sorted(ids)


def source_version(image):
    image = image or {}
    if image.get("variantId") or not image.get("url"):
        return image.get("variantId")
    parts = urlsplit(image["url"])
    key = parse_qs(parts.query).get("key")
    identity = json.dumps([parts.netloc, parts.path, key]) if key else image["url"]
    return "url-sha256:" + hashlib.sha256(identity.encode()).hexdigest()


def baseline(item, info):
    asset = item["assetId"]
    if info.get("assetId") != asset or "linkGroupId" not in info:
        raise ValueError("资产身份或分组无法核对")
    members = member_ids(item["memberIds"])
    linked = member_ids(info["linkGroupMembers"])
    if asset not in members or sorted(set(linked) | {asset}) != members or (len(members) > 1 and not info["linkGroupId"]):
        raise ValueError("实际关联成员与派单不符")
    candidates = info.get("candidates")
    if not isinstance(candidates, list):
        raise ValueError("平台未返回候选图清单")
    variants = [(c.get("variantId") or c.get("id")) if isinstance(c, dict) else c for c in candidates]
    if not all(isinstance(v, str) and v for v in variants):
        raise ValueError("无法核对候选图版本")
    primary = info.get("primaryImage") or {}
    source_id = source_version(info.get("sourceImage"))
    if not primary.get("variantId") or primary["variantId"] != item.get("currentVariantId") or not source_id:
        raise ValueError("当前主图或原图版本无法核对")
    return {"memberIds": members, "linkGroupId": info["linkGroupId"], "sourceVariantId": source_id,
            "primaryVariantId": primary["variantId"], "candidates": sorted(variants)}


def check_scope(folder, project, run, item):
    check_scope_items(folder, project, run, (item,))


def check_scope_items(folder, project, run, items):
    path = folder / "scope.json"
    if path.is_file():
        scope = read_record(path)
        excluded = set(scope.get("excludedAssetIds", []))
        if (scope.get("projectId", project) != project or scope.get("runId", run) != run or scope.get("hold")
                or any(("allowedTypes" in scope and item["type"] not in scope["allowedTypes"])
                       or excluded.intersection(item["memberIds"]) for item in items)):
            raise ValueError("当前范围不允许回传该项")


def check_opening(folder, project, run, item, current):
    asset = item["assetId"]
    known_primary_and_members = False
    path = folder / "task-inputs.json"
    if path.exists():
        inputs = read_record(path)
        if (inputs.get("projectId"), inputs.get("runId")) != (project, run):
            raise ValueError("开工清单与当前项目或轮次不符")
        before = next((i for i in inputs["items"] if i["assetId"] == asset), None)
        if before and (member_ids(before["memberIds"]) != current["memberIds"]
                       or (before.get("currentVariantId") and before["currentVariantId"] != current["primaryVariantId"])):
            raise ValueError("上传前主图或关联成员与开工清单不符")
        known_primary_and_members = bool(before and before.get("currentVariantId"))
    path = folder / "input-versions.json"
    if path.exists():
        before = read_record(path).get(asset, {})
        for key, live in (("startingPrimaryVariantId", "primaryVariantId"), ("sourceVariantId", "sourceVariantId")):
            if before.get(key) and before[key] != current[live]:
                raise ValueError("上传前图像版本与开工快照不符")
        if before.get("listHasLinkGroupField", "linkGroupId" in before) and before["linkGroupId"] != current["linkGroupId"]:
            raise ValueError("上传前分组与开工快照不符")
    return known_primary_and_members


def legacy_pending(folder, asset):
    path = folder / "delivery-pending.json"
    if not path.exists():
        return False
    records = json.loads(path.read_text(encoding="utf-8-sig"))
    if isinstance(records, dict):
        return asset in records
    if isinstance(records, list):
        return any((x.get("assetId") if isinstance(x, dict) else x) == asset for x in records)
    raise ValueError("旧版待核记录无法读取")


def check_receipt(receipt, asset, run):
    return (isinstance(receipt, dict) and receipt.get("assetId") == asset and receipt.get("runId") == run
            and receipt.get("done") is True and bool(receipt.get("variantId")))


def check_backoff(folder):
    path = folder / "upload-backoff.json"
    if path.exists() and read_record(path)["notBefore"] > time.time():
        raise ValueError("平台要求暂缓回传，下次续跑按 Retry-After 时间核对")


def save_backoff(folder, delay):
    # Concurrent assets may receive different deadlines. Keep the longest one.
    with (folder / "upload-backoff.lock").open("a+b") as lock:
        acquire(lock)
        path = folder / "upload-backoff.json"
        previous = read_record(path)["notBefore"] if path.exists() else 0
        write_record(path, {"notBefore": max(previous, time.time() + delay)})


@contextmanager
def upload_lock(folder, asset):
    lock = folder / "upload-locks" / record_name(asset).replace(".json", ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a+b") as lease:
        acquire(lease)
        yield


def local_ratio_hold(state):
    if "holdCode" in state:
        return state["holdCode"] == "scene-aspect-ratio"
    return state.get("holdReason") == LOCAL_RATIO_HOLD  # Older journals only stored the message.


def verified_ratio_crop(folder, state, file):
    """The only replacement for an attempted upload is a lossless crop of this same archived image."""
    if (not local_ratio_hold(state) or state.get("readOnly") is not True
            or state.get("capturedBeforeUpload") is not True or not 0 < state.get("attempts", 0) < MAX_POSTS
            or state.get("inFlightUntil", 0) > time.time() or state.get("notBefore", 0) > time.time()
            or (state.get("baseline") or {}).get("candidates") != []):
        return False
    accepted = (folder.parents[1] / "pre-dispatch" / "artwork" / "accepted").resolve()
    old, new = (folder / state["file"]).resolve(), Path(file).resolve()
    if (old.parent.parent != accepted or new.parent != old.parent or old == new
            or not re.fullmatch("[0-9a-f]{64}", old.parent.name)
            or old.name != state["sha256"] + ".png" or not re.fullmatch("[0-9a-f]{64}\\.png", new.name)):
        return False
    from PIL import Image
    for path in (old, new):
        if not path.is_file() or path.stat().st_size > MAX_BYTES or hashlib.sha256(path.read_bytes()).hexdigest() != path.stem:
            return False
    with Image.open(old) as before, Image.open(new) as after:
        unit = min(before.width // 16, before.height // 9)
        if (before.format != "PNG" or after.format != "PNG" or before.width * 9 == before.height * 16
                or after.size != (16 * unit, 9 * unit) or max(before.size) > 8192):
            return False
        left, top = (before.width - after.width) // 2, (before.height - after.height) // 2
        crop = before.crop((left, top, left + after.width, top + after.height))
        return crop.convert("RGBA").tobytes() == after.convert("RGBA").tobytes()


def bind_corrected_crop(queue, project, run, asset, file, state, pending):
    folder = pending.parent.parent
    for reading in range(2):
        queue.check_write_hold(project, run)
        check_backoff(folder)
        task = queue.detail(project)
        item = next((i for i in task.get("items", []) if i["assetId"] == asset), {})
        if (task.get("runId") != run or task.get("status") != 3 or item.get("type") != "scene"
                or item.get("done") is not False):
            raise ValueError("原上传已生效或场景轮次已变化，请回读原回执")
        check_scope(folder, project, run, item)
        queue.check_artwork_upload(project, task, item, file, file.stem)
        info = queue.request("/projects/{}/assets/{}".format(quote(project, safe=""), quote(asset, safe="")))
        current = baseline(item, info)
        if current != state["baseline"] or not check_opening(folder, project, run, item, current):
            raise ValueError("开工快照、成员、候选或主图与原发送前状态不符")
        if len(current["memberIds"]) > 1:
            bound = read_record(folder / "pre-dispatch-links.json")
            if ((bound.get("projectId"), bound.get("boundRunId"), bound.get("verified")) != (project, run, True)
                    or bound["dispatchedItems"].get(asset) != current["memberIds"]):
                raise ValueError("联动成员与已核验的派单分组不符")
            for member in current["memberIds"]:
                if member == asset:
                    continue
                primary = bound["opening"][member]["primaryVariantId"]
                detail = queue.request("/projects/{}/assets/{}".format(quote(project, safe=""), quote(member, safe="")))
                live = baseline({**item, "assetId": member, "currentVariantId": primary}, detail)
                if live["linkGroupId"] != current["linkGroupId"] or live["candidates"]:
                    raise ValueError("联动成员的分组或候选图已变化")
        if reading == 0:
            time.sleep(min(2 ** state["attempts"], MAX_RECHECK_DELAY))
    prior = dict(state)
    updated = {k: state[k] for k in ("projectId", "runId", "assetId", "baseline", "attempts", "capturedBeforeUpload")}
    updated.update(sha256=file.stem, file=output_path(file, folder), superseded=prior)
    write_record(pending, updated)
    state.clear()
    state.update(updated)


def reconcile(queue, project, run, asset, file, *, readback_only=False):
    folder = queue.workdir(project, run)
    name = record_name(asset)
    pending = folder / "upload-pending" / name
    verified = folder / "upload-verified" / name
    ack_path = folder / "upload-acks" / name
    with upload_lock(folder, asset):
        path = pending if pending.exists() else verified
        state = repaint_approval.upload_record(path, project, run, asset) if path.exists() else {}
        if state.get("notBefore", 0) > time.time():
            raise ValueError(f"本项按退避时间暂缓至 {state['notBefore']} (Unix)")
        if (state.get("sha256") != file.stem and not ack_path.exists() and not verified.exists()
                and getattr(queue, "command", None) == "deliver-groups"
                and getattr(queue, "delivery_images", {}).get(asset) == file.stem
                and verified_ratio_crop(folder, state, file)):
            try:
                bind_corrected_crop(queue, project, run, asset, file, state, pending)
            except PlatformError as exc:
                if exc.status == 429:
                    save_backoff(folder, exc.backoff())
                raise
        if (state.get("attempts") == 0 and "baseline" not in state and not ack_path.exists()
                and not verified.exists() and state.get("file") != output_path(file, folder)):
            # A transport error while reading inputs may leave a zero-POST journal.
            # A newly approved input version can supersede it before any upload.
            accepted = (folder.parents[1] / "pre-dispatch" / "artwork" / "accepted").resolve()
            if (file.resolve().is_relative_to(accepted)
                    and (folder / state["file"]).resolve().is_relative_to(accepted)):
                state = {}
        try:
            return deliver_locked(queue, project, run, asset, file, state, pending, verified, ack_path, readback_only=readback_only)
        except (ValueError, OSError, RuntimeError, requests.RequestException) as exc:
            if isinstance(exc, PlatformError) and exc.status == 429:
                save_backoff(folder, exc.backoff())
            if not state and (isinstance(exc, requests.RequestException)
                              or isinstance(exc, PlatformError) and exc.status in (408, 429, 500, 502, 503, 504)):
                if file.is_file() and file.stat().st_size <= MAX_BYTES:
                    state.update(projectId=project, runId=run, assetId=asset, file=output_path(file, folder),
                                 sha256=hashlib.sha256(file.read_bytes()).hexdigest(), attempts=0)
            if state and not verified.exists():
                # Persist a reason without logging signed media URLs or credentials.
                state["lastError"] = type(exc).__name__ if isinstance(exc, requests.RequestException) else str(exc)
                if isinstance(exc, PlatformError) and exc.status == 429:
                    state["notBefore"] = time.time() + exc.backoff()
                write_record(pending, state)
            raise


def deliver_locked(queue, project, run, asset, file, state, pending, verified, ack_path, *, readback_only):
    folder = pending.parent.parent
    asset_route = "/projects/{}/assets/{}".format(quote(project, safe=""), quote(asset, safe=""))
    upload_route = "/repaint/projects/{}/runs/{}/assets/{}/candidates".format(
        quote(project, safe=""), quote(run, safe=""), quote(asset, safe=""))
    ack = read_ack(ack_path) if ack_path.exists() else None
    data = None
    fresh_response = False
    while True:
        check_backoff(folder)
        task = queue.detail(project)
        if task.get("runId") != run:
            raise ValueError("本轮任务已变更，请重新取单")
        item = next((i for i in task["items"] if i["assetId"] == asset), None)
        if not item or not isinstance(item.get("done"), bool):
            raise ValueError("资产已移出本轮或完成状态缺失")
        if readback_only and not item["done"]:
            raise ValueError("已交状态在对账期间发生变化，保留待核")
        if not item["done"]:
            links = queue.dispatch_link_check(project, task)
            if links and asset in links["conflicting"]:
                raise ValueError("平台交付项覆盖了需要不同成图的资产，暂停该项回传")
        if item["done"] is False and not (item.get("inputUrl") or "").strip():
            if "baseline" in state or ack:
                raise ValueError("已开始回传的任务原图缺失")
            pending.unlink(missing_ok=True)
            return {"assetId": asset, "done": False, "skipped": "missing-task-input"}
        if data is None:
            # A saved receipt can be reconciled even after the local output was moved.
            if not (item["done"] and ack and not file.exists()):
                with file.open("rb") as stream:
                    data = stream.read(MAX_BYTES + 1)
                mime = content_type(data)
                digest = hashlib.sha256(data).hexdigest()
            else:
                digest = ack["sha256"]
        if (state and state["sha256"] != digest) or (ack and (ack.get("sha256") != digest
                or ack.get("assetId") != asset or not check_receipt(ack.get("receipt"), asset, run))):
            raise ValueError("本地成图、上传记录或回执不匹配")
        if not item["done"]:
            if item["type"] == "scene" and not state.get("readOnly"):
                try:
                    check_scene_header(data[:24], file)
                except ValueError:
                    if state.get("attempts") and data[:16] == b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR":
                        state.update(readOnly=True, holdCode="scene-aspect-ratio", holdReason="场景导出比例需要修正")
                    raise
            queue.check_artwork_upload(project, task, item, file, digest)
        info = queue.request(asset_route)
        current = baseline(item, info)
        if not item["done"]:
            queue.check_write_hold(project, run, operation=repaint_approval.UPLOAD, members=current["memberIds"], digest=digest)
        if "baseline" not in state:
            if not item["done"]:
                known_start = check_opening(folder, project, run, item, current)
                if legacy_pending(folder, asset) and (not known_start or current["candidates"]):
                    state["readOnly"] = True
                    state["holdReason"] = "旧版待核记录缺少未收图的证据，保留待核"
            state.update(projectId=project, runId=run, assetId=asset, file=output_path(file, folder), sha256=digest,
                         baseline=current, capturedBeforeUpload=item["done"] is False, attempts=0)
            write_record(pending, state)
        original = state["baseline"]
        if any(current[k] != original[k] for k in ("memberIds", "linkGroupId", "sourceVariantId")):
            state["readOnly"] = True
            raise ValueError("关联成员、分组或原片版本已变化")
        if item["done"] is True:
            variant = item.get("variantId")
            if not variant or variant != current["primaryVariantId"]:
                raise ValueError("派单回执与实际主图版本不一致")
            if ack is None:
                if media_digest(info["primaryImage"]["url"]) != digest:
                    raise ValueError("正式生效的主图字节与本轮成图不匹配")
                ack = {"assetId": asset, "sha256": digest, "recoveredFromReadback": True,
                       "receipt": {"assetId": asset, "runId": run, "done": True, "variantId": variant}}
                write_record(ack_path, ack)
                # A concurrent edit may have occurred while downloading the image.
                continue
            if ack["receipt"]["variantId"] != variant:
                raise ValueError("上传回执与实际主图不一致")
            if pending.exists():
                state.pop("lastError", None)
                state.pop("notBefore", None)
                state.update(verifiedVariantId=variant, stage="verified")
                write_record(pending, state)
            if queue.legacy_start(project, run):
                checked = verify_uploads(queue, project, run, asset_ids=[asset])
                if checked["issues"]:
                    raise ValueError(checked["issues"][0]["reason"])
            if pending.exists():
                verified.parent.mkdir(parents=True, exist_ok=True)
                replace_record(pending, verified)
            return ack["receipt"] if fresh_response else {**ack["receipt"], "alreadyDelivered": True}

        check_scope(folder, project, run, item)
        if task.get("status") != 3 or item["done"] is not False:
            raise ValueError("本轮不处于可交付状态")
        if ack or verified.exists() or state.get("readOnly") or current != original:
            state["readOnly"] = True
            raise ValueError(state.get("holdReason", "已有回执、候选或主图变化，保留待核"))
        if state.get("observeAgain"):
            # Two independent reads bracket the settling interval. A late commit
            # can become visible even after the first unchanged task/asset pair.
            time.sleep(min(2 ** state["attempts"], MAX_RECHECK_DELAY))
            state.pop("observeAgain")
            write_record(pending, state)
            continue
        if state.get("inFlightUntil", 0) > time.time():
            raise ValueError("上次发起的请求可能仍在处理，下一次续跑再核对")
        if state["attempts"] >= MAX_POSTS:
            raise ValueError(f"本项已达到 {MAX_POSTS} 次自动上传上限，保留待核")
        check_backoff(folder)
        state["attempts"] += 1
        state["inFlightUntil"] = time.time() + INTERRUPTED_POST_GRACE
        state["stage"] = "upload-outcome-unknown"
        state.pop("platformStatus", None)
        state.pop("lastError", None)
        write_record(pending, state)
        try:
            receipt = queue.request(upload_route, "POST", params={"setAsPrimary": "true"},
                                    data=data, content_type=mime)
        except repaint_approval.LocalHold:
            state["attempts"] -= 1
            state.pop("inFlightUntil", None)
            state["stage"] = "local-dispatch-hold"
            raise
        except PlatformError as exc:
            state.update(stage="platform-error", platformStatus=exc.status)
            if exc.candidate_saved or exc.status not in (408, 429, 500, 502, 503, 504):
                state["readOnly"] = True
                state["holdReason"] = str(exc)
            if exc.status == 429:
                state.pop("inFlightUntil", None)
                # An explicitly rejected request does not consume the transport retry budget.
                if not exc.candidate_saved:
                    state["attempts"] -= 1
                raise
        except requests.RequestException:
            state["stage"] = "upload-outcome-unknown"
        else:
            state["stage"] = "awaiting-receipt-verification"
            state["readOnly"] = True
            if check_receipt(receipt, asset, run):
                ack = {"assetId": asset, "sha256": digest, "receipt": receipt}
                write_record(ack_path, ack)
                fresh_response = True
            else:
                state["holdReason"] = "上传响应不完整，保留待核"
        state.pop("inFlightUntil", None)
        if not ack and not state.get("readOnly"):
            state["observeAgain"] = True
        write_record(pending, state)


def reconcile_completed(queue, project, run, selected=None, *, verify_all=False):
    """Recover receipts without a POST, then verify affected completed groups before any retry."""
    task = queue.detail(project)
    if task.get("runId") != run:
        raise ValueError("已交回执核对时轮次已变化")
    folder = queue.workdir(project, run)
    done = {i["assetId"] for i in task["items"] if i.get("done") is True
            and (selected is None or i["assetId"] in selected)}
    confirmed, issues, isolated = 0, [], []
    for asset in sorted(done):
        path = folder / "upload-pending" / record_name(asset)
        if path.is_file():
            try:
                state = repaint_approval.upload_record(path, project, run, asset)
                queue.deliver(project, run, asset, folder / state["file"], readback_only=True)
                confirmed += 1
            except repaint_approval.UploadJournalError:
                # The durable verified record and receipt can survive a damaged pending copy.
                # Only retire the latter after a fresh, read-only check of the entire group.
                with upload_lock(folder, asset):
                    if not path.is_file():
                        continue
                    try:
                        repaint_approval.upload_record(path, project, run, asset)
                    except repaint_approval.UploadJournalError:
                        pass
                    else:
                        # Another worker repaired the pending state, or the damaged file was the ack.
                        isolated.append({"assetId": asset, "stage": "local-dispatch-hold", "reason": "unreadable-upload-journal"})
                        continue
                    if path.is_file() and (folder / "upload-acks" / path.name).is_file():
                        checked = verify_uploads(queue, project, run, asset_ids=[asset], ignore_pending=True)
                        if checked["batchVerified"]:
                            archive = folder / "damaged-upload-records" / path.name
                            archive.parent.mkdir(exist_ok=True)
                            replace_record(path, archive)
                            confirmed += 1
                            continue
                isolated.append({"assetId": asset, "stage": "local-dispatch-hold", "reason": "unreadable-upload-journal"})
            except (OSError, ValueError, RuntimeError, KeyError, requests.RequestException) as exc:
                issues.append({"assetId": asset, "stage": "awaiting-receipt-verification",
                               "reason": type(exc).__name__ if isinstance(exc, requests.RequestException) else str(exc)})
    acks = folder / "upload-acks"
    has_ack = (any((acks / record_name(a)).is_file() for a in selected)
               if selected is not None else next(acks.glob("*.json"), None) is not None)
    if not issues and (done or has_ack or verify_all):
        targets = selected
        if isolated and not verify_all:
            targets = done.difference(i["assetId"] for i in isolated)
        if targets is None or targets:
            checked = verify_uploads(queue, project, run, completed_only=True,
                                     asset_ids=list(targets) if targets is not None else None)
            issues = []
            damaged_assets = {i["assetId"] for i in isolated}
            for issue in checked["issues"]:
                if verify_all and issue.get("assetId") in damaged_assets:
                    continue  # This entire group's effect remains excluded from recovery.
                if issue.get("reason") == "unreadable-upload-journal":
                    isolated.append(issue)
                else:
                    issues.append(issue)
    return {"confirmed": confirmed, "issues": issues, "journalIssues": isolated}


def resume_uploads(queue, project, run):
    problem = queue.assignment_problem(project, run)
    if problem:
        raise ValueError(json.dumps(problem, ensure_ascii=False))
    folder = queue.workdir(project, run)
    recovered = reconcile_completed(queue, project, run)
    if recovered["issues"]:
        return {**recovered, "reconciliationBlocked": True}
    issues = list(recovered["journalIssues"])
    damaged = {record_name(i["assetId"]) for i in issues}
    confirmed = recovered["confirmed"]
    for path in sorted((folder / "upload-pending").glob("*.json")):
        if path.name in damaged:
            continue
        try:
            check_backoff(folder)
        except ValueError as exc:
            return {"confirmed": confirmed, "issues": issues, "deferred": str(exc)}
        try:
            state = repaint_approval.upload_record(path, project, run)
            asset = state["assetId"]
            if (state["projectId"], state["runId"], record_name(asset)) != (project, run, path.name):
                raise ValueError("待续传记录归属不匹配")
            result = queue.deliver(project, run, asset, folder / state["file"])
            if result.get("done") is True:
                confirmed += 1
            else:
                issues.append({"assetId": asset, "reason": result})
        except (OSError, ValueError, RuntimeError, KeyError, requests.RequestException) as exc:
            issues.append({"record": path.name, "reason": type(exc).__name__ if isinstance(exc, requests.RequestException) else str(exc)})
    return {"confirmed": confirmed, "issues": issues}


def read_ack(path):
    try:
        ack = read_record(path)
        if (not isinstance(ack.get("receipt"), dict) or not isinstance(ack.get("sha256"), str)
                or not re.fullmatch(r"[a-f0-9]{64}", ack["sha256"])):
            raise ValueError
        return ack
    except ValueError as exc:
        raise repaint_approval.UploadJournalError("本项回执文件损坏") from exc


def verify_uploads(queue, project, run, *, completed_only=False, asset_ids=None, cleanup=True, persist=True,
                   ignore_pending=False, batch=None, batch_id=None):
    problem = queue.assignment_problem(project, run)
    if problem:
        raise ValueError(json.dumps(problem, ensure_ascii=False))
    folder = queue.workdir(project, run)
    detail = queue.request("/projects/" + quote(project, safe=""))
    task = detail.get("repaintTask") or {}
    if task.get("runId") != run or detail.get("projectId") != project:
        raise ValueError("结轮核验的项目或轮次已变更")
    items = task["items"]
    if not items or len({i["assetId"] for i in items}) != len(items) or task.get("total", len(items)) != len(items):
        raise ValueError("结轮清单为空、重复或不完整")
    selected = {}
    receipts = {}
    if batch is not None:
        if (batch["projectId"], batch["runId"]) != (project, run) or not re.fullmatch("[0-9a-f]{64}", batch_id or ""):
            raise ValueError("复审核验范围不符")
        selected = {g["assetId"]: g for g in batch["groups"]}
        items = [i for i in items if i["assetId"] in selected]
        if not items or len(items) != len(batch["groups"]):
            raise ValueError("本轮已缺少复审批次中的代表项")
    if selected and (asset_ids is not None or completed_only):
        raise ValueError("移交批次须核验整份清单")
    scoped = asset_ids is not None
    if scoped:
        requested = member_ids(asset_ids)
        if not requested or task.get("status") not in (2, 3):
            raise ValueError("批次核验需要当前轮次的一组代表项")
        by_id = {item["assetId"]: item for item in items}
        if not set(requested) <= by_id.keys():
            raise ValueError("批次中有本轮派单以外的代表项")
        items = [by_id[a] for a in requested]
    else:
        assets = {row["assetId"]: row for row in queue.assets(project)["items"]}
        groups = {}
        for key, row in assets.items():
            if row.get("linkGroupId"):
                groups.setdefault(row["linkGroupId"], set()).add(key)
    opening = folder / "input-versions.json"
    versions = read_record(opening) if opening.exists() else {}
    changes_path = folder / "post-run-links.json"
    post_run = read_record(changes_path) if changes_path.exists() and task.get("status") == 2 else {}
    inputs = folder / "task-inputs.json"
    inputs_by_id = {}
    if inputs.exists():
        snapshot = read_record(inputs)
        if snapshot.get("runId") != run or snapshot.get("projectId") != project:
            raise ValueError("开工清单与当前项目或轮次不符")
        inputs_by_id = {i["assetId"]: i for i in snapshot["items"]}
    archive = folder / "pre-dispatch-links.json"
    bound = read_record(archive) if archive.is_file() else {}
    frozen = bound.get("dispatchedItems")
    if frozen is not None and (bound.get("projectId") != project or bound.get("boundRunId") != run
                               or bound.get("environment") != queue.environment):
        raise ValueError("派单快照的项目、环境或轮次不符")
    issues = []
    representatives = {i["assetId"] for i in task["items"]}
    if completed_only:
        if task.get("status") not in (2, 3):
            raise ValueError("续跑核验时平台状态已变化")
        completed_count = sum(i.get("done") is True for i in task["items"])
        if (any(type(i.get("done")) is not bool for i in task["items"])
                or task.get("done", completed_count) != completed_count):
            issues.append({"reason": "平台已交数量与逐项状态不一致"})
    expected_acks = {record_name(i["assetId"]) for i in items if i.get("done") is True}
    acks = folder / "upload-acks"
    if scoped or selected:
        local_acks = {record_name(i["assetId"]) for i in items if (acks / record_name(i["assetId"])).is_file()}
    else:
        local_acks = {p.name for p in acks.glob("*.json")}
    for name in sorted(local_acks - expected_acks):
        try:
            ack = read_record(acks / name)
            if not isinstance(ack.get("receipt"), dict) or not ack.get("assetId"):
                raise ValueError
        except ValueError:
            owner = next((a for a in representatives if record_name(a) == name), None)
            issues.append({"assetId": owner, "stage": "local-dispatch-hold",
                           "reason": "unreadable-upload-journal" if owner else "unmapped-upload-receipt"})
            continue
        issues.append({"assetId": ack.get("assetId"), "reason": "本地已交代表项缺少匹配的平台回执"})
    if completed_only:
        items = [i for i in items if i.get("done") is True]
    image_digests = {}
    verified_outputs = {}
    correction_files = list((folder / "post-close-corrections").glob("*.json")) if task.get("status") == 2 else []
    corrected = {}
    for correction_file in correction_files:
        change = read_record(correction_file)
        if (change.get("stage") == "verified" and change.get("runId") == run and change.get("projectId") == project
                and change.get("sha256") == correction_file.stem):
            corrected[(change.get("assetId"), change.get("variantId"))] = change
    def read_asset(asset):
        row = queue.request("/projects/{}/assets/{}".format(quote(project, safe=""), quote(asset, safe="")))
        if row.get("assetId") != asset or "linkGroupId" not in row:
            raise ValueError(f"无法核对成员 {asset} 的身份或分组")
        return row

    for item in items:
        asset = item["assetId"]
        name = record_name(asset)
        try:
            ack = read_ack(folder / "upload-acks" / name)
            row = read_asset(asset) if scoped else assets[asset]
            primary_url = (row.get("primaryImage") or {}).get("url")
            if not isinstance(primary_url, str) or not primary_url.strip():
                raise ValueError("派单代表项缺少生效主图地址")
            original_version = ack["receipt"]["variantId"]
            live_version = row["primaryImage"].get("variantId")
            correction = corrected.get((asset, live_version))
            if correction is None and any(target == asset for target, _ in corrected):
                raise ValueError("生效主图已偏离结轮修图回执")
            if correction and not selected:
                if (correction.get("previous") != {"variantId": original_version, "sha256": ack["sha256"]}
                        or correction.get("memberIds") != member_ids(item["memberIds"]) or correction["memberIds"] != [asset]
                        or item.get("variantId") not in (original_version, live_version)
                        or item.get("currentVariantId") not in (original_version, live_version)
                        or primary_digest(row["primaryImage"]) != correction["sha256"]):
                    raise ValueError("结轮修正版与原回执、成员或生效主图不一致")
            elif not (original_version == item.get("variantId") == item.get("currentVariantId") == live_version):
                raise ValueError("回执与生效主图不一致")
            if item.get("done") is not True or ack.get("assetId") != asset or not check_receipt(ack["receipt"], asset, run):
                raise ValueError("回执与生效主图不一致")
            path = folder / "upload-verified" / name
            group = row["linkGroupId"]
            members = member_ids(item["memberIds"])
            if selected:
                batch_item = selected[asset]
                if ack.get("sha256") != batch_item["sha256"] or member_ids(batch_item["memberIds"]) != members:
                    raise ValueError("回执摘要或成员与复审批次不一致")
                member_versions = {}
                for mid in members:
                    image = assets[mid].get("primaryImage") or {}
                    url = image.get("url")
                    if not url or not image.get("variantId"):
                        raise ValueError(f"成员 {mid} 缺少生效主图")
                    if url not in image_digests:
                        image_digests[url] = media_digest(url)
                    if image_digests[url] != batch_item["sha256"]:
                        raise ValueError(f"成员 {mid} 主图与复审 PNG 摘要不一致")
                    member_versions[mid] = image["variantId"]
            if frozen is not None and frozen.get(asset) != members:
                raise ValueError("代表项或成员与首次绑定的派单不一致")
            if scoped:
                actual = set(member_ids(row["linkGroupMembers"])) | {asset}
            else:
                actual = groups[group] if group else {asset}
            expected_live = members
            if asset in post_run:
                change = post_run[asset]
                if (group != change["after"]["linkGroupId"] or change["before"]["memberIds"] != members
                        or change["after"]["primaryVariantId"] != item["variantId"]):
                    raise ValueError("结轮后关联的回读记录与清单或主图不符")
                expected_live = change["after"]["memberIds"]
                group = change["before"]["linkGroupId"]
            if asset not in members or actual != set(expected_live) or (len(actual) > 1 and not row["linkGroupId"]):
                raise ValueError("实际关联成员与派单不一致")
            for member in members:
                if member == asset:
                    continue
                member_row = read_asset(member) if scoped else assets[member]
                if scoped and member in actual and (member_row["linkGroupId"] != row["linkGroupId"]
                        or set(member_ids(member_row["linkGroupMembers"])) | {member} != actual):
                    raise ValueError(f"同组成员 {member} 的关联与代表项不一致")
                picture = member_row.get("primaryImage") or {}
                url = picture.get("url")
                if not isinstance(url, str) or not url.strip() or not picture.get("variantId"):
                    raise ValueError(f"同组成员 {member} 缺少生效主图")
                if url != row["primaryImage"].get("url"):
                    if url not in image_digests:
                        image_digests[url] = media_digest(url)
                    if image_digests[url] != ack.get("sha256"):
                        raise ValueError(f"同组成员 {member} 的生效主图与验收图不一致")
            if asset in inputs_by_id and members != member_ids(inputs_by_id[asset]["memberIds"]):
                raise ValueError("派单成员与开工清单不一致")
            version = versions.get(asset, {})
            opened = version.get("listHasLinkGroupField", "linkGroupId" in version) and "linkGroupId" in version
            if opened and group != version["linkGroupId"]:
                raise ValueError("实际分组与开工记录不一致")
            if scoped and not path.exists() and not ignore_pending:
                path = folder / "upload-pending" / name
            prior = {}
            if path.exists():
                try:
                    prior = read_record(path)
                    if not isinstance(prior.get("baseline"), dict):
                        raise ValueError
                except ValueError as exc:
                    raise repaint_approval.UploadJournalError("本项上传核验记录损坏") from exc
            if prior and (prior["baseline"]["linkGroupId"] != group or prior["baseline"]["memberIds"] != members
                          or prior["sha256"] != ack.get("sha256") or prior["verifiedVariantId"] != original_version):
                raise ValueError("实际分组、成图摘要或回执与上传记录不一致")
            if not prior.get("capturedBeforeUpload") and not (opened and asset in inputs_by_id):
                raise ValueError("缺少上传前的分组或成员记录")
            if selected:
                receipts[asset] = {"variantId": item["variantId"], "sha256": ack["sha256"],
                                   "memberVariants": member_versions}
            verified_outputs[asset] = {"variantId": live_version, "sha256": correction["sha256"] if correction else ack["sha256"]}
        except repaint_approval.UploadJournalError:
            issues.append({"assetId": asset, "stage": "local-dispatch-hold", "reason": "unreadable-upload-journal"})
        except (ValueError, TypeError, KeyError, OSError, requests.RequestException) as exc:
            issues.append({"assetId": asset, "reason": type(exc).__name__ if isinstance(exc, requests.RequestException) else str(exc)})
    total = len(items)
    failed = {issue.get("assetId") for issue in issues}
    verified = sum(i["assetId"] not in failed for i in items)
    if selected:
        member_count = sum(len(row["memberVariants"]) for row in receipts.values())
        result = {"projectId": project, "runId": run, "total": total, "verified": verified, "issues": issues,
                  "batchId": batch_id, "complete": not issues and member_count == batch["memberCount"],
                  "verifiedMembers": member_count, "receipts": receipts}
        if persist:
            write_record(folder / "batch-reviews" / (batch_id + ".verification.json"), result)
        return result
    if scoped and not completed_only:
        return {"projectId": project, "runId": run, "assetIds": requested, "verified": verified,
                "issues": issues, "batchVerified": not issues}
    if completed_only:
        return {"verified": verified, "issues": issues}
    withdrawn = getattr(queue, "withdrawn_items", set())
    if inputs_by_id.keys() - representatives - withdrawn:
        issues.append({"reason": "平台结轮清单遗漏开工取材的代表项"})
    if frozen is not None:
        for asset in sorted(frozen.keys() - {i["assetId"] for i in items} - withdrawn):
            issues.append({"assetId": asset, "reason": "结轮清单遗漏首次绑定的代表项"})
    complete = (not issues and detail.get("repaintStatus") == task.get("status") == 2
                and task.get("done", total) == total and not next((folder / "upload-pending").glob("*.json"), None))
    result = {"projectId": project, "runId": run, "complete": complete, "total": total,
              "verified": verified, "issues": issues}
    if withdrawn:
        result["withdrawnItems"] = sorted(withdrawn)
    if complete:
        result.update(environment=queue.environment, verifiedOutputs=verified_outputs)
    if persist:
        write_record(folder / ("post-close-verification.json" if correction_files else "upload-verification.json"), result)
    if complete and cleanup:
        try:
            cleaned = clean_run(queue, queue.runs_dir.resolve() / project / "auto" / run, apply=True)
            if cleaned:
                result["cacheCleanup"] = cleaned
        except (ValueError, OSError, RuntimeError, requests.RequestException) as exc:
            result["cacheCleanup"] = {"deferred": type(exc).__name__}
    return result
