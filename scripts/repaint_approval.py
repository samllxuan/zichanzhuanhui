"""Match original refusal evidence to proposed effects and manage the owning lease."""
import hashlib
import json
import math
import os
import re
import threading
import time
from pathlib import Path, PureWindowsPath
from urllib.parse import urlsplit
from uuid import UUID

import requests

if __package__:
    from .repaint_cleanup import io_path, read_record
    from .repaint_lock import acquire
    from .repaint_settings import settings
else:
    from repaint_cleanup import io_path, read_record
    from repaint_lock import acquire
    from repaint_settings import settings


def window_review(thread_id, sessions=None):
    """Read the last applied settings, independently of project defaults and dispatch text."""
    unknown = {"threadId": thread_id, "reviewer": "unknown"}
    if not thread_id:
        return unknown
    try:
        if str(UUID(thread_id)) != thread_id:
            return unknown
        if sessions is None:
            sessions = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
        files = sorted(sessions.glob(f"*/*/*/rollout-*-{thread_id}.jsonl"))
        if len(files) != 1:
            return unknown
        latest = unknown
        with files[0].open("rb") as stream:
            for line in stream:
                prefix = line[:200]
                if b'"turn_context"' not in prefix and b'"thread_settings_applied"' not in prefix:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue  # A running window can be appending the last line.
                payload = event.get("payload") or {}
                if event.get("type") == "turn_context":
                    settings = payload
                elif (payload.get("type") == "thread_settings_applied" and payload.get("thread_id") == thread_id):
                    settings = payload.get("thread_settings") or {}
                else:
                    continue
                reviewer = settings.get("approvals_reviewer")
                latest = {"threadId": thread_id, "reviewer": reviewer or "unknown",
                          "approvalPolicy": settings.get("approval_policy"), "observedAt": event.get("timestamp")}
        return latest
    except (ValueError, OSError):
        return unknown


UPLOAD = "upload-primary"
UNKNOWN_DENIAL_REASON = "Codex 命令审批拒绝，原决定的适用范围待核实"


class LocalHold(ValueError):
    def __init__(self, hold):
        self.hold = hold
        label = "等待管理员核对原决定" if hold.get("reason") == "awaiting-admin-review" else "待重新核验"
        super().__init__(f"本地调度拦截，{label} " + json.dumps(hold, ensure_ascii=False))


def destination_key(value):
    if not isinstance(value, str):
        return None
    try:
        url = urlsplit(value)
        if (url.scheme == "https" and url.hostname and not (url.username or url.password or url.query or url.fragment)
                and "%" not in url.path and not set(url.path.split("/")).intersection({".", ".."})):
            return (url.hostname, url.port or 443, url.path.rstrip("/"))
    except ValueError:
        pass
    return None


def source_id(record):
    source = record.get("decisionSource")
    if isinstance(source, dict) and all(isinstance(source.get(k), str) and source[k].strip()
                                        for k in ("threadId", "turnId", "itemId")):
        return tuple(source[k] for k in ("threadId", "turnId", "itemId"))


LEGACY_FIELDS = ("originalRunId", "originalReviewId", "originalTargetItemId", "originalRecord", "rejectedGroups")


def review_target(record):
    """A native review may be the source item or carry a separate reviewId on the command item."""
    source = record.get("decisionSource") or {}
    target = source.get("targetItemId", record.get("targetItemId"))
    review = source.get("reviewId", record.get("reviewId"))
    if target is not None and review is None:
        review = source.get("itemId")
    return review, target if target is not None else source.get("itemId")


def archive_reference_matches(reference, original):
    if not isinstance(reference, str) or not reference:
        return False
    # Never open a path supplied by a copied record. Only compare the portable archive identifiers.
    parts = PureWindowsPath(reference).parts
    if not parts or ".." in parts or parts[-1] != Path(original["record"]).name:
        return False
    if len(parts) == 1:
        return True
    if parts[-2] != "approval-denials":
        # An export can use a different directory tree. The filename corroborates the
        # separately matched native identifiers. A recognizable conflicting tree does not.
        return not {"auto", "approval-observations", "approval-denials"}.intersection(parts[:-1])
    if len(parts) >= 3 and parts[-3] != original["runId"]:
        return False
    if len(parts) >= 5 and parts[-4] == "auto":
        if parts[-5] != original["projectId"]:
            return False
        if len(parts) >= 6:
            environments = {env for env in settings.sections() if settings.get(env, "runs_directory", fallback=None) == parts[-6]}
            if environments and original["environment"] not in environments:
                return False
    return True


def group_effects(groups):
    if not isinstance(groups, list) or not groups:
        return None
    effects = []
    for group in groups:
        if not isinstance(group, dict):
            return None
        members, representative, digest = group.get("memberIds"), group.get("assetId"), group.get("sha256")
        if (not isinstance(members, list) or not all(isinstance(v, str) and v.strip() for v in members)
                or representative not in members or len(set(members)) != len(members)
                or not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest)):
            return None
        effects.append((representative, tuple(sorted(members)), digest))
    return tuple(sorted(effects))


def missing_evidence(record):
    missing = []
    scope = record.get("decisionScope")
    if scope not in ("project", "run", "batch"):
        missing.append("decisionScope")
        missing.extend(k for k in ("destination", "operation", "groups") if not record.get(k))
    if not source_id(record):
        missing.append("decisionSource.threadId/turnId/itemId")
    else:
        source = record["decisionSource"]
        for field in ("reviewId", "targetItemId"):
            values = [obj[field] for obj in (source, record) if field in obj]
            if values and (any(not isinstance(v, str) or not v.strip() for v in values) or values[0] != values[-1]):
                missing.append(field)
    if not isinstance(record.get("denialReason"), str) or not record["denialReason"].strip():
        missing.append("denialReason")
    if scope == "batch" or "destination" in record:
        if not destination_key(record.get("destination")):
            missing.append("destination")
    if scope != "batch" and ("groups" in record or record.get("operation") not in (None, UPLOAD, "start", "asset-links", "dispatch")):
        missing.append("explicit scope of the original decision")
    if scope == "batch":
        if record.get("operation") != UPLOAD:
            missing.append("operation")
        if group_effects(record.get("groups")) is None:
            missing.append("groups.assetId/memberIds/sha256")
    return missing


def record_denial(folder, environment, project, run, decision):
    """Append a reference to an actual command denial. This interface cannot grant approval."""
    if __package__:
        from .repaint_delivery import write_record
    else:
        from repaint_delivery import write_record
    if ((decision.get("environment"), decision.get("projectId"), decision.get("runId")) != (environment, project, run)
            or decision.get("stage") != "command-approval-denied" or decision.get("processStarted") is not False):
        raise ValueError("须引用上传进程未启动的原始命令拒绝及其环境、项目和轮次")
    missing = missing_evidence(decision)
    unknown = decision.get("decisionScope") == "unknown" and source_id(decision) and decision.get("denialReason")
    if missing and not unknown:
        raise ValueError("原决定缺少 " + ", ".join(missing))
    fields = ("environment", "projectId", "runId", "stage", "processStarted", "decisionSource",
              "denialReason", "decisionScope", "destination", "operation", "groups", "reviewId", "targetItemId")
    record = {k: decision[k] for k in fields if k in decision}
    key = hashlib.sha256(json.dumps(source_id(record)).encode()).hexdigest()
    directory = folder / ("approval-observations" if unknown else "approval-denials")
    io_path(directory).mkdir(parents=True, exist_ok=True)
    path = directory / (key + ".json")
    with io_path(directory / "records.lock").open("a+b") as lock:
        acquire(lock)
        if io_path(path).exists():
            if read_record(path) != record:
                raise ValueError("同一原始决定已有不同记录，保留原范围")
        else:
            write_record(path, record)
    return {"stage": "command-approval-denied", "processStarted": False, "record": str(path)}


def conflicting_fields(summary, original):
    """Compare every stated scope field; the summary's enclosing run is only its location."""
    conflicts = []
    for field in ("environment", "projectId", "stage", "processStarted", "decisionScope", "destination",
                  "operation", "groups", "rejectedGroups", "denialReason"):
        if field not in summary or field == "decisionScope" and summary[field] in (None, "unknown"):
            continue
        value = summary[field]
        expected = original.get("groups" if field == "rejectedGroups" else field)
        if field == "stage" and value == "local-dispatch-hold":
            # A projected block describes the scheduler here. decisionStage refers to the original.
            continue
        if field == "denialReason" and value == UNKNOWN_DENIAL_REASON and summary.get("decisionScope") == "unknown":
            continue
        if field == "destination" and destination_key(expected) and destination_key(expected) == destination_key(value):
            continue
        if field in ("groups", "rejectedGroups"):
            if field == "rejectedGroups" and value == [] and original["decisionScope"] in ("project", "run"):
                continue
            effects = group_effects(value)
            if effects is None or effects != group_effects(expected):
                conflicts.append(field)
            continue
        if type(value) is not type(expected) or value != expected:
            conflicts.append(field)
    if "decisionStage" in summary and summary["decisionStage"] not in ("scope-unconfirmed", original["stage"]):
        conflicts.append("decisionStage")
    if ("originRunId" in summary and summary["originRunId"] != original["runId"]
            or summary.get("runId") not in (summary["recordRunId"], original["runId"])):
        conflicts.append("originRunId")
    review, target = review_target(original)
    for field, expected in (("originalRunId", original["runId"]), ("originalReviewId", review),
                            ("originalTargetItemId", target)):
        if field in summary and (not expected or summary[field] != expected):
            conflicts.append(field)
    if "originalRecord" in summary and not archive_reference_matches(summary["originalRecord"], original):
        conflicts.append("originalRecord")
    if "decisionSource" in summary and source_id(summary) != source_id(original):
        conflicts.append("decisionSource")
    for field, expected in (("reviewId", review), ("targetItemId", target)):
        for obj in (summary, summary.get("decisionSource")):
            if isinstance(obj, dict) and field in obj and obj[field] != expected:
                conflicts.append(field)
    return conflicts


def decisions(auto, environment, project):
    """Read all original rounds. A mutable dispatch summary is never an approval."""
    found, originals, historical = [], {}, {}
    for folder in io_path(auto).glob("*"):
        if not folder.is_dir():
            continue
        for path in [*sorted(io_path(folder / "approval-denials").glob("*.json")),
                     *sorted(io_path(folder / "approval-observations").glob("*.json")),
                     folder / "approval-block.json", folder / "dispatch.json"]:
            if not io_path(path).is_file():
                continue
            archive = path.parent.name in ("approval-denials", "approval-observations")
            try:
                r = read_record(path)
                legacy_block = (path.name == "approval-block.json" and "status" not in r and "adminReviewRequired" not in r
                                and any(k in r for k in LEGACY_FIELDS))
                if not archive and not legacy_block and not (r.get("adminReviewRequired") or r.get("status") in ("blocked", "awaiting-admin-review")):
                    continue
                source = source_id(r)
                foreign = r.get("environment", environment) != environment or r.get("projectId", project) != project
                if foreign and (archive or not source and not any(k in r for k in LEGACY_FIELDS)):
                    continue
                if archive and r.get("runId", folder.name) != folder.name:
                    raise ValueError("拒绝记录归属不符")
                missing = missing_evidence(r)
                if any(k not in r for k in ("environment", "projectId", "runId")):
                    missing.append("environment/projectId/runId")
                if path.parent.name == "approval-denials":
                    if r.get("stage") != "command-approval-denied" or r.get("processStarted") is not False:
                        missing.append("native command denial before process start")
                    if not missing:
                        original = {**r, "record": str(path)}
                        originals.setdefault(source, []).append(original)
                        review, target = review_target(r)
                        if review and target:
                            historical.setdefault((folder.name, review, target), []).append(original)
            except (OSError, ValueError, TypeError):
                r, missing = {}, ["readable original decision"]
            found.append({**r, "runId": r.get("runId", folder.name), "recordRunId": folder.name,
                          "record": str(path), "missingEvidence": missing})
    result = []
    for row in found:
        candidates = originals.get(source_id(row), [])
        has_legacy = any(k in row for k in LEGACY_FIELDS)
        if has_legacy and not candidates:
            key = tuple(row.get(k) for k in LEGACY_FIELDS[:3])
            if all(isinstance(v, str) and v.strip() for v in key):
                candidates = historical.get(key, [])
        if not candidates and (row.get("environment", environment) != environment or row.get("projectId", project) != project):
            continue
        if len(candidates) == 1 and Path(row["record"]).parent.name != "approval-denials":
            original = candidates[0]
            conflicts = conflicting_fields(row, original)
            if len(originals[source_id(original)]) != 1:
                conflicts.append("unique original decision")
            if not source_id(row) and original["decisionScope"] == "batch" and "rejectedGroups" not in row:
                conflicts.append("rejectedGroups")
            if conflicts:
                row["missingEvidence"].append("conflicting original: " + ", ".join(conflicts))
                row["runId"] = row["recordRunId"]
            else:
                # The immutable original remains in the result and restricts its actual effects.
                continue
        elif len(candidates) > 1:
            row["missingEvidence"].append("unique original decision and originRunId")
        elif not candidates and Path(row["record"]).name in ("approval-block.json", "dispatch.json"):
            row["missingEvidence"].append("linked original denial")
            if has_legacy:
                row["missingEvidence"].append("originalRunId/originalReviewId/originalTargetItemId: no matching archive")
                row["runId"] = row["recordRunId"]
        result.append(row)
    return result


def restriction(records, run, destination=None, *, operation=None, members=None, digest=None):
    for r in records:
        scope = r.get("decisionScope")
        missing = r["missingEvidence"]
        if missing:
            # Keep the legacy run hold. An upload in another round needs enough
            # original evidence to establish independence as well.
            if run != r["runId"] and operation != UPLOAD and scope != "project":
                continue
        elif scope == "run" and run != r["runId"]:
            continue
        elif r.get("destination") and destination_key(destination) and destination_key(r["destination"]) != destination_key(destination):
            continue
        elif r.get("operation") and r["operation"] != operation:
            continue
        elif scope == "batch":
            if operation != UPLOAD:
                continue
            if not any((members is None or set(members).intersection(g["memberIds"]))
                       and (digest is None or digest == g["sha256"]) for g in r["groups"]):
                continue
        return {"reason": "awaiting-admin-review", "stage": "local-dispatch-hold",
                "decisionStage": r.get("stage", "scope-unconfirmed"), "decisionScope": scope or "unknown",
                "missingEvidence": missing, "record": r["record"], "originRunId": r["runId"],
                "denialReason": r.get("denialReason"), "decisionSource": r.get("decisionSource"),
                "processStarted": r.get("processStarted")}
    return None


def admin_hold(folder, environment, project, run, destination=None):
    return restriction(decisions(folder.parent, environment, project), run, destination)


class UploadJournalError(ValueError):
    """A local upload record cannot establish the identity or state of its operation."""


def upload_record(path, project, run, asset=None):
    try:
        state = read_record(path)
        owner = state.get("assetId")
        if (not isinstance(owner, str) or not owner or (asset is not None and owner != asset)
                or hashlib.sha256(owner.encode()).hexdigest() + ".json" != path.name
                or (state.get("projectId"), state.get("runId")) != (project, run)
                or not isinstance(state.get("file"), str) or not state["file"]
                or not re.fullmatch("[0-9a-f]{64}", str(state.get("sha256", "")))
                or type(state.get("attempts")) is not int or state["attempts"] < 0):
            raise ValueError
        for name in ("notBefore", "inFlightUntil"):
            if name in state and (type(state[name]) not in (float, int) or not math.isfinite(state[name])):
                raise ValueError
        if "baseline" in state or state["attempts"]:
            baseline = state.get("baseline")
            if (not isinstance(baseline, dict) or not isinstance(baseline.get("memberIds"), list)
                    or owner not in baseline["memberIds"] or "linkGroupId" not in baseline
                    or not baseline.get("sourceVariantId") or not baseline.get("primaryVariantId")
                    or not isinstance(baseline.get("candidates"), list)):
                raise ValueError
        return state
    except (ValueError, OSError) as exc:
        raise UploadJournalError("本项上传记录损坏或归属不符") from exc


def upload_stages(folder, project, run):
    """Report only evidence written by this run's upload process."""
    result = []
    for path in (folder / "upload-pending").glob("*.json"):
        try:
            state = upload_record(path, project, run)
            stage = state.get("stage")
            if (folder / "upload-acks" / path.name).is_file():
                stage = "awaiting-receipt-verification"
            elif not stage and state.get("attempts"):
                stage = "upload-outcome-unknown"
            if stage:
                row = {"assetId": state["assetId"], "stage": stage}
                if stage == "platform-error":
                    row["platformStatus"] = state.get("platformStatus")
                result.append(row)
        except (KeyError, OSError, ValueError):
            result.append({"record": path.name, "stage": "local-dispatch-hold", "reason": "unreadable-upload-journal"})
    return result


def lock_held(path):
    try:
        with path.open("r+b") as stream:
            acquire(stream, wait=False)
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    return False


def wait_for_release(folder, environment, project, run, stdin_fd, *, interval=2, check_work=None, destination=None):
    """Wait for normal Enter/EOF, or an approval hold for this exact lease."""
    finished = threading.Event()
    fd = os.dup(stdin_fd)

    def read_terminal():
        # Use raw descriptor reads. A daemon blocked on Python's buffered stdin
        # could deadlock interpreter shutdown when the owner exits on a hold.
        try:
            while True:
                data = os.read(fd, 256)
                if not data or b"\n" in data or b"\r" in data:
                    break
        except OSError:
            pass  # Terminal was closed.
        finally:
            os.close(fd)
            finished.set()

    threading.Thread(target=read_terminal, daemon=True).start()
    previous, recheck = None, 0
    while not finished.wait(interval):
        try:
            records = decisions(folder.parent, environment, project)
            if not records:
                previous = None
                continue
            journals = (folder / "upload-acks", folder / "upload-verified", folder / "upload-pending")
            signature = (records, [p.stat().st_mtime_ns if p.is_dir() else None for p in journals])
            if signature == previous and time.monotonic() < recheck:
                continue
            if any(lock_held(path) for path in (folder / "upload-locks").glob("*.lock")):
                continue
            if restriction(records, run, destination) or (check_work and check_work(records)):
                return "awaiting-admin-review"
            previous, recheck = signature, time.monotonic() + 60
        except (OSError, ValueError, RuntimeError, requests.RequestException):
            # Older dispatch writers may briefly expose an incomplete record.
            continue
    return "terminal-closed"
