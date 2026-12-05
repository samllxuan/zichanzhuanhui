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
    source = record.get("decisionSource")
    if not isinstance(source, dict):
        source = {}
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
    if not parts or ".." in parts:
        return False
    if parts[-1] != Path(original["record"]).name:
        return False
    if parts[-1] == "approval-block.json":
        if parts[-3:] != ("auto", original["runId"], "approval-block.json"):
            return False
        prefix = parts[:-3]
    elif len(parts) == 1:
        return True
    elif parts[-2] != "approval-denials":
        # An export can use a different directory tree. The filename corroborates the
        # separately matched native identifiers. A recognizable conflicting tree does not.
        return not {"auto", "approval-observations", "approval-denials"}.intersection(parts[:-1])
    else:
        if len(parts) >= 3 and parts[-3] != original["runId"]:
            return False
        prefix = parts[:-4] if len(parts) >= 4 and parts[-4] == "auto" else ()
    if prefix and prefix[-1] != original["projectId"]:
        return False
    if len(prefix) >= 2:
        environments = {env for env in settings.sections() if settings.get(env, "runs_directory", fallback=None) == prefix[-2]}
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
        members = group.get("memberIds", group.get("members"))
        representative = group.get("assetId", group.get("representative"))
        digest = group.get("sha256", group.get("finalSha256"))
        if (not isinstance(members, list) or not all(isinstance(v, str) and v.strip() for v in members)
                or representative not in members or len(set(members)) != len(members)
                or not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest)):
            return None
        if ("members" in group and "memberIds" in group and (not isinstance(group["members"], list)
                                    or not all(isinstance(v, str) for v in group["members"])
                                    or sorted(group["members"]) != sorted(members))
                or group.get("representative", representative) != representative
                or group.get("finalSha256", digest) != digest):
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
    if "scope" in summary and summary["scope"] != original["decisionScope"]:
        legacy = legacy_scope(summary["scope"])
        if original["decisionScope"] != "batch" or legacy not in ("batch", "same-reason"):
            conflicts.append("scope")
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


def origin_key(record):
    values = (record.get("runId"), *review_target(record))
    if all(isinstance(v, str) and v.strip() for v in values):
        return values


def legacy_batch(record, environment, project, run):
    """Read the inline per-group rejection. Business authorization and sourceRunId are not decision IDs."""
    if ((record.get("environment"), record.get("projectId"), record.get("runId")) != (environment, project, run)
            or record.get("phase") != "accept-group" or record.get("status") != "blocked"
            or record.get("adminReviewRequired") is not True
            or not all(isinstance(record.get(k), str) and record[k].strip() for k in ("threadId", "reason", "command"))
            or any(k in record for k in (*LEGACY_FIELDS[:4], "originRunId", "scope", "decisionSource",
                                         "operation", "destination", "stage", "processStarted", "decisionScope"))):
        return None
    rejected = record.get("rejectedGroups")
    effects = group_effects(rejected)
    if not effects:
        return None
    members = [m for _, group, _ in effects for m in group]
    if len(set(members)) != len(members):
        return None
    if "groups" in record and group_effects(record["groups"]) != effects:
        return None
    for group in rejected:
        versions = group.get("sourceVersions")
        if (not all(k in group for k in ("representative", "members", "finalSha256"))
                or group.get("status") != "approval-rejected" or not isinstance(versions, dict)
                or set(versions) != set(group["members"]) or not all(isinstance(v, str) and v for v in versions.values())):
            return None
    # The original has no endpoint or native decision id. Retain this prohibition
    # for the named effects at ANY endpoint in its environment, across rounds.
    return {**record, "decisionScope": "batch", "operation": UPLOAD, "groups": rejected,
            "stage": "historical-group-rejection", "denialReason": record["reason"]}


# Old projections use prose to qualify the structured list of rejected effects.
# Parse the target, operation, condition and disposition separately. Every clause
# must be accounted for; a project-wide or unrecognized instruction stays held.
_GROUPS = r"(?:原有|原先|此前|之前|已列|上述|先前|旧|原)(?:[零一二三四五六七八九十百千万两0-9]+|各|有的)?(?:个)?(?:批次|资产组|组|批)"
_UPLOAD = r"(?:上传|回传|交图)"
_PRIMARY = r"(?:设置(?:为)?主图|设为主图|主图设置|设主图)"
_ACTIONS = rf"(?:{_UPLOAD}(?:(?:和|及|与|并|、){_PRIMARY})?|{_PRIMARY}(?:(?:和|及|与|并|、){_UPLOAD})?)"
_DENIED = r"(?:仍(?:然)?|继续|依旧|保持)?(?:遭(?:到)?|被|予以)?(?:拒绝|禁止|拒批|暂缓|受限)"
_GROUP_HOLD = rf"(?:针对)?{_GROUPS}(?:的)?(?:{_ACTIONS}(?:操作)?{_DENIED}|{_DENIED}{_ACTIONS})"
_PROJECT = r"(?:(?:同一|同|本|该)项目(?:中|内)?|该剧|本剧)"
_REASON = r"(?:相同|同一)(?:的)?(?:项目的?)?(?:生产|正式服)?(?:授权)?(?:拒因|拒绝原因|拒绝理由|拒绝事由)"
_RELATED = rf"(?:{_PROJECT})?(?:其他|其它|其余)?(?:因|涉及|具有|属于)?{_REASON}(?:受限)?(?:的)?(?:其他|其它|其余)?{_UPLOAD}"
_CONDITIONAL_UPLOAD = rf"(?:{_PROJECT})?(?:其他|其它|其余){_UPLOAD}(?:如|若|如果|仅当)(?:涉及|属于|具有){_REASON}(?:时)?"
_WAIT = r"(?:须|需|应)?(?:等待|待|等候|等)(?:由)?管理员(?:明确|限定|确认|核定|裁定)(?:适用|影响|具体)?范围(?:的决定|后再处理)?"
_RELATED_HOLD = rf"(?:{_RELATED}|{_CONDITIONAL_UPLOAD})[，,]?{_WAIT}"
_CHECK = r"(?:独立)?(?:本地|本机)(?:复核|核验|检查)(?:工作)?"
_CONTINUE = r"(?:可以|可)?(?:继续|照常进行)"
_SCOPE_TERM = re.compile(rf"(?P<batch>{_GROUP_HOLD})|(?P<conditional>{_RELATED_HOLD})|(?P<local>{_CHECK}{_CONTINUE}|{_CONTINUE}{_CHECK})")
_ALL_UPLOADS = rf"(?:{_PROJECT}(?:的)?(?:全部|所有|任何)|(?:全项目|全剧)(?:的)?(?:全部|所有|任何)?){_ACTIONS}"
_PROHIBITION = r"(?:禁止|暂停|暂缓|不允许|不得进行)"
_PROJECT_REFUSAL = re.compile(rf"(?:{_ALL_UPLOADS}(?:操作)?(?:一律|均|都)?{_PROHIBITION}|{_PROHIBITION}{_ALL_UPLOADS}(?:操作)?)")


def legacy_scope(value):
    if value == "batch":
        return "batch"
    if not isinstance(value, str):
        return None
    text = re.sub(r"\s+", "", value)
    parts = set()
    pos = 0
    while pos < len(text):
        match = _SCOPE_TERM.match(text, pos)
        if not match:
            return None
        parts.add(match.lastgroup)
        pos = match.end()
        if pos < len(text):
            if text[pos] not in "。；;，,.":
                return None
            pos += 1
    if "batch" in parts:
        return "same-reason" if "conditional" in parts else "batch"


def authorization_reference(record):
    keys = ("authorizationThreadId", "authorizationTurnId", "authorizationUserItemId")
    reference = tuple(record.get(key) for key in keys)
    if all(isinstance(v, str) and v.strip() for v in reference):
        return reference


def disputes_authorization(reason):
    # The conditional projection alone does not establish that the authorization
    # was defective. Require evidence in the refusal and the same source message.
    return bool(re.search(
        r"(?:授权|权限)[^，,。；;\n]{0,24}(?:仅限|不足|缺失|无效|被拒|不适用|未确认|未获确认|未核实|不涵盖|不覆盖|不包括|未覆盖|无法确认)"
        r"|(?:缺少|缺乏|未获得|未经|未能确认|未核实|没有)[^，,。；;\n]{0,16}(?:授权|权限)", reason))


def apply_authorization_condition(row, dispatch_sources, auto):
    reason = row.get("refusedAuthorizationReason") or row.get("denialReason") or ""
    if not row.get("holdRelatedEffects") or not disputes_authorization(reason):
        return
    source = authorization_reference(row)
    if not source:
        row["missingEvidence"].append("authorizationThreadId/authorizationTurnId/authorizationUserItemId of disputed authorization")
        return
    affected = {run for run, reference in dispatch_sources.items() if reference == source}
    # Regrouping may replace the effective run while retaining the seed dispatch
    # and its exact authorization. Use the same project journal as Assignment.
    pending = io_path(auto.parent / "pre-dispatch" / "pending-links.json")
    if affected and pending.is_file():
        try:
            link = read_record(pending)
        except (OSError, ValueError):
            row["missingEvidence"].append("readable seed/effective run mapping for disputed authorization")
            return
        if ((link.get("environment"), link.get("projectId")) == (row["environment"], row["projectId"])
                and isinstance(link.get("seed"), str) and link["seed"] in affected
                and isinstance(link.get("runId"), str)):
            affected.add(link["runId"])
    row["refusedAuthorizationRuns"] = sorted(affected)


def legacy_conflicts(copy, old, archives):
    conflicts = []
    if not archive_reference_matches(copy.get("originalRecord"), old):
        conflicts.append("originalRecord")
    for key in ("originalRunId", "originalReviewId", "originalTargetItemId"):
        if not isinstance(copy.get(key), str) or not copy[key].strip():
            conflicts.append(key)
    if (copy.get("originalRunId") != old["runId"] or copy.get("originRunId", old["runId"]) != old["runId"]
            or copy["runId"] != copy["recordRunId"]):
        conflicts.append("originalRunId/runId")
    for key in ("environment", "projectId", "threadId"):
        if key in copy and copy[key] != old[key]:
            conflicts.append(key)
    for key in ("authorizationThreadId", "authorizationTurnId", "authorizationUserItemId", "authorizationProposalTurnId"):
        if key in copy and copy[key] != old.get(key):
            conflicts.append(key)
    for key, expected in (("decisionScope", "batch"), ("operation", UPLOAD)):
        if key in copy and copy[key] != expected:
            conflicts.append(key)
    if "scope" in copy and legacy_scope(copy["scope"]) is None:
        conflicts.append("scope")
    effects = group_effects(old["groups"])
    if group_effects(copy.get("rejectedGroups")) != effects or (
            "groups" in copy and group_effects(copy["groups"]) != effects):
        conflicts.append("rejectedGroups/groups")
    else:
        original_groups = {g["representative"]: g for g in old["groups"]}
        for group in copy["rejectedGroups"]:
            original = original_groups[group.get("assetId", group.get("representative"))]
            if ("priorGroupNumber" in group and group["priorGroupNumber"] != original.get("number")
                    or "sourceVersions" in group and group["sourceVersions"] != original["sourceVersions"]):
                conflicts.append("priorGroupNumber/sourceVersions")
    # Free-text operation labels may be paraphrases. A quoted executable command
    # is additional evidence: never silently discard a different invocation.
    command = copy.get("originalCommand")
    if command is not None and command != old["command"] and (
            not isinstance(command, str) or re.search(r"(?:[\\/]|--|\.py\b|\.exe\b)", command + "\n" + old["command"])):
        conflicts.append("originalCommand")
    ids = (copy.get("originalReviewId"), copy.get("originalTargetItemId"))
    matching = [r for r in archives if (review_target(r) == ids or source_id(copy) and source_id(r) == source_id(copy)
                or (r["decisionSource"]["threadId"] == old["threadId"] and group_effects(r.get("groups")) == effects))]
    if len(matching) > 1:
        conflicts.append("unique original decision")
    elif matching:
        archived = matching[0]
        # Compare the decision identity and effect, keeping the old wildcard endpoint in force.
        conflicts.extend(conflicting_fields({k: v for k, v in copy.items() if k != "originalRecord"}, archived))
        if (archived["decisionScope"] != "batch" or archived["decisionSource"]["threadId"] != old["threadId"]
                or archived["operation"] != UPLOAD or group_effects(archived["groups"]) != effects):
            conflicts.append("archived decision source/scope")
    elif any(k in copy for k in ("decisionSource", "destination", "reviewId", "targetItemId",
                                 "decisionStage", "stage", "processStarted", "denialReason")):
        # The old block cannot corroborate these extra native fields or endpoint.
        conflicts.append("matching native archive for additional decision fields")
    return conflicts, matching[0] if len(matching) == 1 else None


def dispatch_origin(row, old_blocks):
    """Resolve only against indexed records. Never read a supplied machine path."""
    run = row["recordRunId"]
    if "priorApprovalBlock" not in row:
        return old_blocks.get(run)
    reference = row["priorApprovalBlock"]
    if not isinstance(reference, str):
        return None
    parts = PureWindowsPath(reference).parts
    if parts == ("approval-block.json",):
        return old_blocks.get(run)
    if len(parts) < 2 or parts[-1] != "approval-block.json":
        return None
    old = old_blocks.get(parts[-2])
    if old and (parts == ("..", old["runId"], "approval-block.json")
                or archive_reference_matches(reference, old)):
        return old


def dispatch_block_conflicts(row, old_blocks, projections, archives, pointers):
    old = dispatch_origin(row, old_blocks)
    if not old:
        return ["priorApprovalBlock: missing or mismatched historical approval-block.json"]
    run = old["runId"]
    conflicts = [key for key in ("environment", "projectId") if row.get(key) != old[key]]
    if row.get("runId") != row["recordRunId"]:
        conflicts.append("dispatch runId")
    if not row.get("blockedReason") or row["blockedReason"] != old["reason"]:
        conflicts.append("blockedReason does not match original reason")
    if row["recordRunId"] == run:
        # A blocked dispatch in the original round may have no pointer. Its
        # recorded executor and reason must corroborate the in-place decision.
        if row.get("threadId") != old["threadId"]:
            conflicts.append("threadId of original dispatch")
        for key in ("sourceRunId", "authorizationThreadId", "authorizationTurnId", "authorizationUserItemId",
                    "authorizationProposalTurnId"):
            if key in row and key in old and row[key] != old[key]:
                conflicts.append(key + " of original dispatch")
    projection = projections.get(row["recordRunId"])
    if projection and projection is not old and "originalRunId" in projection and projection["originalRunId"] != run:
        conflicts.append("priorApprovalBlock conflicts with originalRunId of this round's approval-block.json")
    # Only compare fields claiming to describe the *decision*. A successor's
    # reservation, worker and business authorization belong to the successor.
    fields = (*LEGACY_FIELDS, "originRunId", "scope", "groups", "operation", "destination", "decisionScope",
              "decisionSource", "decisionStage", "denialReason", "stage", "processStarted", "reviewId", "targetItemId",
              "originalCommand")
    assertions = {k: row[k] for k in fields if k in row}
    if assertions:
        # A successor can additionally name the original native review or quote
        # its scope. Validate those claims against the independently read copy.
        if projection and projection is not old and projection.get("originalRunId") == run:
            for key in ("originalReviewId", "originalTargetItemId"):
                if key in assertions and assertions[key] != projection.get(key):
                    conflicts.append(key)
            if "scope" in assertions and legacy_scope(assertions["scope"]) != legacy_scope(projection.get("scope")):
                conflicts.append("scope conflicts with approval-block.json")
            claimed = {**projection, **assertions}
            extra, _ = legacy_conflicts(claimed, old, archives.get(run, []))
            conflicts.extend(extra)
        else:
            for key, value in assertions.items():
                if key in ("groups", "rejectedGroups"):
                    if group_effects(value) != group_effects(old["groups"]):
                        conflicts.append(key)
                else:
                    conflicts.append("unverified dispatch decision field: " + key)
    disputed = old.get("refusedAuthorizationReason") or old["denialReason"]
    if old.get("holdRelatedEffects") and disputes_authorization(disputed) and not authorization_reference(row):
        conflicts.append("authorizationThreadId/authorizationTurnId/authorizationUserItemId of blocked dispatch")
    if len(pointers.get(run, ())) > 1:
        conflicts.append("unique original review and target")
    return conflicts


def decisions(auto, environment, project):
    """Collect local evidence first, then resolve projections independently of scan order."""
    rows, originals, historical, old_blocks, by_run = [], {}, {}, {}, {}
    dispatch_sources = {}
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
                if path.name == "dispatch.json" and (r.get("environment"), r.get("projectId"), r.get("runId")) == (
                        environment, project, folder.name):
                    dispatch_sources[folder.name] = authorization_reference(r)
                linked = any(k in r for k in LEGACY_FIELDS) or "priorApprovalBlock" in r
                block = path.name == "approval-block.json"
                if not archive and not (r.get("adminReviewRequired") or r.get("status") in ("blocked", "awaiting-admin-review")
                                        or block and linked and "status" not in r and "adminReviewRequired" not in r):
                    continue
                if (r.get("environment", environment) != environment or r.get("projectId", project) != project):
                    if archive or not (linked or source_id(r)):
                        continue
                old = legacy_batch(r, environment, project, folder.name) if block else None
                r = old if old is not None else r
                missing = [] if old else missing_evidence(r)
                if block and r.get("phase") == "accept-group" and not old and "originalRecord" not in r and missing:
                    missing.append("legacy original run, scope and individually approval-rejected groups with sourceVersions/finalSha256")
                if any(k not in r for k in ("environment", "projectId", "runId")):
                    missing.append("environment/projectId/runId")
                if archive and r.get("runId") != folder.name:
                    missing.append("runId of original")
                if path.parent.name == "approval-denials" and (
                        r.get("stage") != "command-approval-denied" or r.get("processStarted") is not False):
                    missing.append("native command denial before process start")
            except (OSError, ValueError, TypeError, KeyError):
                r, missing, old = {}, ["readable original decision"], None
            row = {**r, "runId": r.get("runId", folder.name), "recordRunId": folder.name,
                   "record": str(path), "missingEvidence": missing}
            rows.append(row)
            if old:
                old_blocks[folder.name] = row
            elif path.parent.name == "approval-denials" and not missing:
                originals.setdefault(source_id(row), []).append(row)
                by_run.setdefault(folder.name, []).append(row)
                if key := origin_key(row):
                    historical.setdefault(key, []).append(row)

    result, dispatches = [], []
    projections = {r["recordRunId"]: r for r in rows if Path(r["record"]).name == "approval-block.json"}
    pointers = {}
    for row in rows:
        ref = row.get("originalRecord")
        if isinstance(ref, str) and PureWindowsPath(ref).name == "approval-block.json":
            run = row.get("originalRunId")
            if isinstance(run, str):
                pointers.setdefault(run, set()).add(tuple(str(row.get(k, "")) for k in LEGACY_FIELDS[1:3]))
    for row in rows:
        path = Path(row["record"])
        if path.name == "dispatch.json" and ("priorApprovalBlock" in row or
                ("blockedReason" in row and not source_id(row) and "originalRecord" not in row)):
            dispatches.append(row)
            continue
        if path.parent.name == "approval-denials" or old_blocks.get(row["recordRunId"]) is row:
            if len(originals.get(source_id(row), [])) > 1:
                row["missingEvidence"].append("unique original decision")
            result.append(row)
            continue
        ref = row.get("originalRecord")
        has_legacy = any(k in row for k in LEGACY_FIELDS)
        if isinstance(ref, str) and PureWindowsPath(ref).name == "approval-block.json":
            run = row.get("originalRunId")
            old = old_blocks.get(run) if isinstance(run, str) else None
            if not old:
                conflicts = ["originalRecord: missing or unverified old approval-block.json"]
            else:
                conflicts, archived = legacy_conflicts(row, old, by_run.get(run, []))
                if len(pointers[run]) != 1:
                    conflicts.append("unique original review and target")
            if not conflicts:
                if legacy_scope(row.get("scope")) == "same-reason":
                    old["holdRelatedEffects"] = True
                    if archived and disputes_authorization(archived["denialReason"]):
                        old["refusedAuthorizationReason"] = archived["denialReason"]
                continue
            row["missingEvidence"].append("conflicting original: " + ", ".join(conflicts))
            row["runId"] = row["recordRunId"]
        else:
            candidates = originals.get(source_id(row), [])
            key = tuple(row.get(k) for k in LEGACY_FIELDS[:3])
            if has_legacy and all(isinstance(v, str) and v.strip() for v in key):
                candidates = list({r["record"]: r for r in [*candidates, *historical.get(key, [])]}.values())
            if not candidates and (row.get("environment", environment) != environment or row.get("projectId", project) != project):
                continue
            if len(candidates) == 1:
                original = candidates[0]
                conflicts = conflicting_fields(row, original)
                if len(originals[source_id(original)]) != 1:
                    conflicts.append("unique original decision")
                if not source_id(row) and original["decisionScope"] == "batch" and "rejectedGroups" not in row:
                    conflicts.append("rejectedGroups")
                if not conflicts:
                    if legacy_scope(row.get("scope")) == "same-reason":
                        original["holdRelatedEffects"] = True
                    continue
                row["missingEvidence"].append("conflicting original: " + ", ".join(conflicts))
                row["runId"] = row["recordRunId"]
            elif len(candidates) > 1:
                row["missingEvidence"].append("unique original decision and originRunId")
            elif path.name in ("approval-block.json", "dispatch.json"):
                row["missingEvidence"].append("linked original denial")
                if path.name == "dispatch.json" and not has_legacy and not source_id(row):
                    row["missingEvidence"].append("priorApprovalBlock or native decisionSource")
                if has_legacy:
                    row["missingEvidence"].append("originalRunId/originalReviewId/originalTargetItemId: no matching archive")
                    row["runId"] = row["recordRunId"]
        result.append(row)
    # Resolve dispatch references after reading the original decision and all
    # projections, including any corroborated same-authorization condition.
    for row in dispatches:
        conflicts = dispatch_block_conflicts(row, old_blocks, projections, by_run, pointers)
        if conflicts:
            row.update(missingEvidence=conflicts, runId=row["recordRunId"])
            result.append(row)
    for row in result:
        if not row["missingEvidence"] and row.get("decisionScope") == "batch":
            if row.get("stage") == "historical-group-rejection" and any(
                    _PROJECT_REFUSAL.fullmatch(clause.strip()) for clause in re.split(r"[。；;\n]", row["denialReason"])):
                row["decisionScope"] = "project"
                continue
            row["groups"] = [{"assetId": asset, "memberIds": list(members), "sha256": digest}
                             for asset, members, digest in group_effects(row["groups"])]
            apply_authorization_condition(row, dispatch_sources, auto)
    return result


def batch_matches(record, group, members, digest):
    overlap = members is None or not set(members).isdisjoint(group["memberIds"])
    if record.get("holdRelatedEffects"):
        # The legacy projection also holds other returns for the same reason.
        # An unknown PNG may be prepared locally; the POST compares its actual digest.
        return overlap or digest == group["sha256"]
    return overlap and (digest is None or digest == group["sha256"])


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
            if run not in r.get("refusedAuthorizationRuns", ()) and not any(
                    batch_matches(r, group, members, digest) for group in r["groups"]):
                continue
        same_authorization = run in r.get("refusedAuthorizationRuns", ())
        return {"reason": "awaiting-admin-review", "stage": "local-dispatch-hold",
                "decisionStage": r.get("stage", "scope-unconfirmed"), "decisionScope": scope or "unknown",
                "missingEvidence": missing, "record": r["record"], "originRunId": r["runId"],
                **({"matchedOn": "refused-authorization"} if same_authorization else {}),
                "denialReason": (same_authorization and r.get("refusedAuthorizationReason")) or r.get("denialReason"),
                "decisionSource": r.get("decisionSource"),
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
