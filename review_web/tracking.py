"""Durable handoff identity and read-only reconciliation with the production catalog."""
from contextlib import closing
from hashlib import sha256
from itertools import groupby
import hmac
import json
import logging
import sqlite3
import threading

import requests
from scripts.repaint_settings import review_receipt_url

from .platform import CatalogLoading, is_replaced
from .rework import pending_reviews

SCHEMA = """
CREATE TABLE IF NOT EXISTS rework_old_variants(review_id INTEGER PRIMARY KEY, old_variant TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rework_batches(
    id TEXT PRIMARY KEY, project TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS rework_members(
    batch TEXT NOT NULL REFERENCES rework_batches(id), asset TEXT NOT NULL, old_variant TEXT NOT NULL,
    old_version TEXT NOT NULL, notes TEXT NOT NULL, verified_variant TEXT, checked_at TEXT,
    PRIMARY KEY(batch,asset));
CREATE INDEX IF NOT EXISTS rework_project ON rework_batches(project);
CREATE INDEX IF NOT EXISTS rework_unverified ON rework_members(batch) WHERE verified_variant IS NULL;
"""


def batch_ticket(secret, batch):
    signature = hmac.new(secret.encode(), ("rework-notice:"+batch).encode(), sha256).hexdigest()
    return batch+"."+signature


def prepare_batch(project, text, pictures, secret):
    if not pictures:
        return "", "", []
    members = []
    for picture in pictures:
        notes = json.dumps([r["id"] for r in picture["feedback"]])
        for row in picture["members"]:
            members.append((row["id"], row["adopted"]["id"], row["version"], notes))
    identity = json.dumps([project,text,members],ensure_ascii=False).encode()
    batch = sha256(identity).hexdigest()[:32]
    ticket = batch_ticket(secret,batch)
    text += (f"\n\n重绘清单编号：{batch}\n回执通知凭证：{ticket}\n"
             "正式服的每张图回传后，核对当前主图与回执的 variantId。使用队列 deliver 或 resume-uploads 时"
             f"传 --review-ticket 和上述凭证。其他回传工具请向 {review_receipt_url()} "
             "发送 POST JSON（projectId、assetId、variantId），Authorization 使用 Bearer 加上述凭证。"
             "通知待重试时仅重发通知。")
    return batch, text, members


def save_batch(db, batch, project, members):
    db.execute("INSERT OR IGNORE INTO rework_batches(id,project) VALUES(?,?)",(batch,project))
    db.executemany("""INSERT OR IGNORE INTO rework_members(batch,asset,old_variant,old_version,notes)
                      VALUES(?,?,?,?,?)""", ((batch,*m) for m in members))


def members_for(db, project):
    return db.execute("""SELECT m.* FROM rework_members m JOIN rework_batches b ON b.id=m.batch
                         WHERE b.project=?""", (project,))


def record_variant(db, batch, aid, variant):
    db.execute("""UPDATE rework_members SET verified_variant=?,checked_at=CURRENT_TIMESTAMP
                  WHERE batch=? AND asset=? AND verified_variant IS NULL""",(variant,batch,aid))


def reconcile_open(db, platform):
    # Older installations stored only whether a picture was visible. Recover
    # its variant only while the recorded review version still matches exactly.
    legacy = db.execute("""SELECT r.id,r.project,r.asset,r.version FROM reviews r
        LEFT JOIN rework_old_variants v ON v.review_id=r.id WHERE r.decision='changes'
        AND v.review_id IS NULL AND json_extract(r.snapshot,'$.adopted.id') IS NULL
        AND json_extract(r.snapshot,'$.adoptedVariantId') IS NULL ORDER BY r.project""").fetchall()
    for pid, group in groupby(legacy,key=lambda r:r["project"]):
        try:
            rows = platform.assets(pid,require_fresh=True)
        except (CatalogLoading,requests.RequestException,RuntimeError):
            continue
        with db:
            for r in group:
                row = rows.get(r["asset"])
                old = row["adopted"]["id"] if row and row["adopted"] and row["version"]==r["version"] else ""
                db.execute("INSERT OR IGNORE INTO rework_old_variants VALUES(?,?)",(r["id"],old))
    projects = db.execute("""SELECT DISTINCT b.project FROM rework_batches b JOIN rework_members m
                             ON b.id=m.batch WHERE verified_variant IS NULL""").fetchall()
    for (pid,) in projects:
        try:
            members = [m for m in members_for(db,pid) if m["verified_variant"] is None]
            active = {r["id"] for r in pending_reviews(db,pid)}
            live = [m for m in members if active.intersection(json.loads(m["notes"]))]
            with db:
                for m in members:
                    if not active.intersection(json.loads(m["notes"])):
                        record_variant(db,m["batch"],m["asset"],"")
            if not live:
                continue
            rows = platform.assets(pid,require_fresh=True)
            metadata = platform.review_metadata(pid)
            with db:
                for m in live:
                    row = rows.get(m["asset"])
                    if row and is_replaced(row,metadata) and row["adopted"]["id"] != m["old_variant"]:
                        record_variant(db,m["batch"],m["asset"],row["adopted"]["id"])
        except (CatalogLoading,requests.RequestException,RuntimeError):
            continue  # Keep outstanding members for the next complete catalog.


def start_reconciliation(dbfile, platform):
    wake = threading.Event()
    def run():
        while True:
            try:
                with closing(sqlite3.connect(dbfile,timeout=10)) as db:
                    db.row_factory = sqlite3.Row
                    reconcile_open(db,platform)
            except Exception:
                logging.exception("Review handoff reconciliation failed")
            wake.wait(45)
            wake.clear()
    threading.Thread(target=run,name="review-handoff-check",daemon=True).start()
    return wake
