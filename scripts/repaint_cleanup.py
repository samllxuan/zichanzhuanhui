"""Remove downloaded media only after the corresponding run is verified."""
import hashlib
import json
import os
from pathlib import Path
import re
from contextlib import nullcontext
from urllib.parse import quote

import requests

if __package__:
    from .repaint_lock import acquire
else:
    from repaint_lock import acquire


IMAGE_SUFFIXES = {"", ".img", ".image", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".avif", ".bmp"}


def io_path(path):
    """Use Win32 extended syntax for long internal files, including UNC paths."""
    if os.name != "nt":
        return path
    name = os.path.abspath(path)
    if name.startswith("\\\\?\\") or len(name.encode("utf-16-le")) // 2 < 248:
        return path
    return Path("\\\\?\\UNC\\" + name[2:] if name.startswith("\\\\") else "\\\\?\\" + name)


def read_record(path):
    record = json.loads(io_path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(record, dict):
        raise ValueError(f"无效记录 {path.name}")
    return record


def local_path(path, root):
    # The application's ROOT is already canonical. Reject links and junctions
    # even when they point to another run inside this same installation.
    return path.is_relative_to(root) and path.resolve() == path


def children(directory, root):
    if local_path(directory, root) and directory.is_dir():
        yield from (p for p in directory.iterdir() if local_path(p, root))


def legacy_casting_cache_root(faces, scope):
    if scope is None:
        return faces
    return faces / "round-cache" / hashlib.sha256(scope.encode()).hexdigest()


def casting_cache_root(faces, scope):
    # Keep disposable files close to the project root. Durable portraits stay in faces.
    scope_key = hashlib.sha256(scope.encode()).hexdigest()[:32] if scope is not None else "legacy"
    return faces.parents[2] / "face-cache" / scope_key


def casting_cache_files(folder, *, closed_run=False):
    project = folder.parents[1]
    prep = project / "pre-dispatch"
    archive = folder / "pre-dispatch-links.json"
    if not local_path(archive, project) or not archive.is_file():
        return
    plan = read_record(archive)
    if (plan.get("verified"), plan.get("projectId"), plan.get("boundRunId")) != (True, project.name, folder.name):
        return
    if closed_run and (plan.get("artworkVersion") != 2 or not plan.get("preparationId")):
        return  # Older unscoped casting directories may already be shared with a successor.
    scope = None
    if plan.get("artworkVersion") == 2:
        scope = plan.get("preparationId") or plan.get("afterRunId") or "initial"
    else:
        latest = prep / "latest.json"
        intake = prep / "intake-scope.json"
        if not local_path(latest, project) or not latest.is_file() or read_record(latest).get("boundRunId") != folder.name:
            return
        if intake.exists() and (not local_path(intake, project) or read_record(intake).get("preparationId") != plan.get("preparationId")):
            return
    cache = casting_cache_root(prep / "artwork" / "faces", scope)
    for path in children(cache / "library-cache", project):
        if re.fullmatch(r"[0-9a-f]{64}", path.name) and path.is_file():
            yield path
    for page in children(cache / "pages", project):
        if re.fullmatch(r"[0-9a-f]{64}\.jpg", page.name) and page.is_file():
            yield page
    cache = legacy_casting_cache_root(prep / "artwork" / "faces", scope)
    for path in children(cache / "library-cache", project):
        if re.fullmatch(r"[0-9a-f]{64}", path.name) and path.is_file():
            yield path
    for person in children(cache / "searches", project):
        for catalog in children(person, project):
            for category in children(catalog, project):
                for page in children(category, project):
                    if re.fullmatch(r"[0-9]+\.jpg", page.name) and page.is_file():
                        yield page


def media_files(folder, *, closed_run=False):
    yield from casting_cache_files(folder, closed_run=closed_run)
    for name in ("originals", "inputs"):
        for path in children(folder / name, folder):
            if path.suffix.lower() in IMAGE_SUFFIXES and path.is_file():
                yield path
    review = folder / "video-review"
    for path in children(review / "episodes", folder):
        if re.fullmatch(r"[0-9a-f]{64}\.video", path.name) and path.is_file():
            yield path
    for directory in children(review, folder):
        if re.fullmatch(r"ep[0-9]+-range", directory.name):
            path = directory / "source.mp4"
            if local_path(path, folder) and path.is_file():
                yield path
    for directory in children(folder / "video-parts", folder):
        if directory.name.isdecimal():
            for path in children(directory, folder):
                if path.name.isdecimal() and path.is_file():
                    yield path


def awaiting_upload_check(folder):
    if next((folder / "upload-pending").glob("*.json"), None):
        return True
    if not (folder / "upload-verified").is_dir():
        return False
    report = folder / "upload-verification.json"
    if report.is_file():
        try:
            data = read_record(report)
        except (ValueError, OSError):
            return True
        return not (data.get("complete") and data.get("runId") == folder.name)
    return True


def local_hold(folder, *, closed_run=False):
    if awaiting_upload_check(folder):
        return True
    for name in ("scope.json", "dispatch.json"):
        path = folder / name
        if not local_path(path, folder):
            return True
        if path.exists():
            record = read_record(path)
            if (record.get("projectId", folder.parents[1].name) != folder.parents[1].name
                    or record.get("runId", folder.name) != folder.name or record.get("hold")):
                return True
            if (name == "dispatch.json" and record.get("status") not in ("complete", "completed")
                    and (not closed_run or record.get("status") in ("blocked", "awaiting-admin-review", "paused", "held"))):
                return True
    return False


def confirmed_assets(task, folder):
    items = task.get("items")
    if (task.get("status") != 2 or task.get("runId") != folder.name
            or not isinstance(items, list) or not items
            or task.get("total", len(items)) != len(items) or task.get("done", len(items)) != len(items)):
        return set()
    assets = set()
    for item in items:
        if not isinstance(item, dict):
            return set()
        asset = item.get("assetId")
        variant = item.get("variantId")
        if (not isinstance(asset, str) or not asset or asset in assets or item.get("done") is not True
                or not variant or variant != item.get("currentVariantId")):
            return set()
        ack = folder / "upload-acks" / (hashlib.sha256(asset.encode()).hexdigest() + ".json")
        if not local_path(ack, folder) or not ack.is_file():
            return set()
        record = read_record(ack)
        receipt = record.get("receipt")
        if (record.get("assetId") != asset or not isinstance(receipt, dict)
                or receipt.get("assetId") != asset or receipt.get("runId") != folder.name
                or receipt.get("done") is not True or receipt.get("variantId") != variant):
            return set()
        assets.add(asset)
    return assets


def legacy_closed_outputs(queue, folder, total):
    """Reconstruct an older complete report only from matching per-upload proofs."""
    start = folder / "start-receipt.json"
    if not local_path(start, folder) or not start.is_file():
        return {}
    owner = read_record(start)
    identity = (queue.environment, folder.parents[1].name, folder.name)
    if (owner.get("environment"), owner.get("projectId"), owner.get("runId")) != identity:
        return {}
    if owner.get("status") != 3 or owner.get("ownershipConfirmed", True) is not True:
        return {}
    outputs = {}
    paths = list(children(folder / "upload-verified", folder))
    if not total or len(paths) != total:
        return {}
    for path in paths:
        state = read_record(path)
        asset = state.get("assetId")
        baseline = state.get("baseline") or {}
        if (not isinstance(asset, str) or not asset or path.name != hashlib.sha256(asset.encode()).hexdigest() + ".json"
                or (state.get("projectId"), state.get("runId")) != identity[1:]
                or state.get("capturedBeforeUpload") is not True or asset not in (baseline.get("memberIds") or [])
                or not state.get("verifiedVariantId")):
            return {}
        outputs[asset] = {"sha256": state.get("sha256"), "variantId": state["verifiedVariantId"]}
    return outputs


def closed_assets(queue, folder):
    report = folder / "upload-verification.json"
    if not local_path(report, folder) or not report.is_file():
        return set()
    data = read_record(report)
    if (data.get("complete") is not True or data.get("issues") != [] or data.get("verified") != data.get("total")
            or (data.get("projectId"), data.get("runId")) != (folder.parents[1].name, folder.name)):
        return set()
    if "verifiedOutputs" in data:
        if data.get("environment") != queue.environment:
            return set()
        assets = data["verifiedOutputs"]
    else:
        assets = legacy_closed_outputs(queue, folder, data.get("total"))
    if not isinstance(assets, dict) or not assets or len(assets) != data.get("total"):
        return set()
    expected_names = {hashlib.sha256(a.encode()).hexdigest() + ".json" for a in assets}
    if {p.name for p in children(folder / "upload-acks", folder) if p.suffix == ".json"} != expected_names:
        return set()
    for asset, proof in assets.items():
        path = folder / "upload-acks" / (hashlib.sha256(asset.encode()).hexdigest() + ".json")
        if not isinstance(proof, dict) or not local_path(path, folder) or not path.is_file():
            return set()
        ack = read_record(path)
        receipt = ack.get("receipt") or {}
        if (not isinstance(ack.get("sha256"), str) or not re.fullmatch("[0-9a-f]{64}", ack["sha256"])
                or not receipt.get("variantId") or receipt.get("done") is not True
                or (ack.get("assetId"), receipt.get("assetId"), receipt.get("runId"), ack["sha256"], receipt["variantId"]) !=
                   (asset, asset, folder.name, proof.get("sha256"), proof.get("variantId"))):
            return set()
    return set(assets)


def clean_run(queue, folder, apply):
    if not local_path(folder, queue.runs_dir.resolve()) or next(media_files(folder), None) is None:
        return None
    lock_path = folder / "worker.lock"
    if not local_path(lock_path, folder):
        return None
    # Use the worker's own lock across both readback and deletion. Migrated
    # runs can have a started marker without a lock file on this machine.
    with (lock_path.open("a+b") if apply or lock_path.exists() else nullcontext()) as lock:
        if lock is not None:
            try:
                acquire(lock, wait=False)
            except BlockingIOError:
                return {"skipped": "worker-active"}
        assets = closed_assets(queue, folder)
        if local_hold(folder, closed_run=bool(assets)):
            return {"skipped": "held"}
        project = folder.parents[1].name
        closed = bool(assets)
        if not assets:
            detail = queue.request("/projects/" + quote(project, safe=""))
            if detail.get("projectId") != project or detail.get("repaintStatus") != 2:
                return {"skipped": "project-not-complete"}
            assets = confirmed_assets(detail.get("repaintTask") or {}, folder)
            if assets:
                if __package__:
                    from .repaint_delivery import verify_uploads
                else:
                    from repaint_delivery import verify_uploads
                verified = verify_uploads(queue, project, folder.name, cleanup=False, persist=apply)
                if not verified["complete"]:
                    return {"skipped": "member-images-unconfirmed"}
        elif (next(casting_cache_files(folder), None) is not None
              and next(casting_cache_files(folder, closed_run=True), None) is None):
            # Unversioned casting files are shareable. Inspect the current owner before removing any.
            current = queue.request("/projects/" + quote(project, safe=""))
            closed = not (current.get("projectId") == project and current.get("repaintStatus") == 2
                          and (current.get("repaintTask") or {}).get("runId") == folder.name)
        if not assets:
            return {"skipped": "run-or-receipts-unconfirmed"}
        count = size = 0
        for path in media_files(folder, closed_run=closed):
            if path.parent.name in ("originals", "inputs") and path.stem not in assets:
                continue
            length = path.stat().st_size
            if apply:
                path.unlink()
            count += 1
            size += length
        return {"files": count, "bytes": size}


def clean_cache(queue, apply=False):
    root = queue.runs_dir.resolve()
    results = []
    for folder in sorted(root.glob("*/auto/*")):
        if not local_path(folder, root) or not folder.is_dir():
            continue
        try:
            result = clean_run(queue, folder, apply)
        except (OSError, ValueError, RuntimeError, requests.RequestException) as exc:
            result = {"error": str(exc)}
            # The scheduler must observe the platform's backoff for this env.
            if isinstance(exc, RuntimeError) and str(exc).startswith("HTTP 429"):
                raise
        if result is not None:
            results.append({"projectId": folder.parents[1].name, "runId": folder.name, **result})
    return {"mode": "apply" if apply else "preview", "runs": results}
