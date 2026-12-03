"""Independent drama asset review site. Run with python -m review_web.app."""
import argparse
from collections import defaultdict
from datetime import timedelta
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path
import secrets
import sqlite3
import time

from flask import Flask, abort, flash, g, redirect, render_template, request, send_file, session, url_for
import requests
from PIL import Image
from waitress import serve
from werkzeug.exceptions import BadGateway
from werkzeug.security import check_password_hash, generate_password_hash

from .platform import CatalogLoading, Media, Platform, picture, asset_view, project_choices, is_replaced
from .grouping import ReviewCards
from .rework import handoff, pending_reviews, picture_queues
from . import tracking


SCHEMA = """
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, pw TEXT NOT NULL, admin INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS grants(uid INTEGER REFERENCES users, project TEXT, title TEXT, PRIMARY KEY(uid,project));
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS attempts(ip TEXT PRIMARY KEY, start INTEGER, failures INTEGER);
CREATE TABLE IF NOT EXISTS reviews(id INTEGER PRIMARY KEY, project TEXT, asset TEXT, version TEXT, uid INTEGER REFERENCES users,
 decision TEXT, note TEXT, stamp TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')), snapshot TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS review_lookup ON reviews(project,asset,version,uid,id);
CREATE VIEW IF NOT EXISTS review_appearances AS
 SELECT id,project,uid,asset,version,NULL AS shared_variant FROM reviews
 UNION ALL
 SELECT r.id,r.project,r.uid,m.key,json_extract(m.value,'$[0]'),json_extract(m.value,'$[1]')
 FROM reviews r JOIN json_each(r.snapshot,'$.sharedPictures') m;
"""
TYPES = {"character": "角色", "scene": "场景", "prop": "道具"}
STATES = ("待审核", "待复核", "需修改", "已通过")


def summary(rows, reviews):
    latest = {}
    seen = set()
    for r in reviews:
        seen.add(r["asset"])
        latest[r["asset"], r["version"], r["uid"]] = r["decision"]
    current = {}
    for (asset, ver, _), decision in latest.items():
        if asset in rows and rows[asset]["version"] == ver:
            if decision == "changes" or asset not in current:
                current[asset] = decision
    return {aid: {"changes": "需修改", "pass": "已通过"}.get(current.get(aid),
            "待复核" if aid in seen else "待审核") for aid in rows}


def create_app(folder=None, platform=None, *, direct_images=None):
    app = Flask(__name__)
    folder = Path(folder or os.getenv("REVIEW_DATA_DIR") or Path(__file__).resolve().parents[1] / ".review-data")
    folder.mkdir(parents=True, exist_ok=True)
    dbfile = folder / "review.sqlite3"
    db = sqlite3.connect(dbfile)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA + tracking.SCHEMA)
    db.execute("INSERT OR IGNORE INTO settings VALUES('secret',?)", (secrets.token_hex(32),))
    app.secret_key = db.execute("SELECT value FROM settings WHERE key='secret'").fetchone()[0]
    setup = folder / "setup-code.txt"
    if not db.execute("SELECT 1 FROM users LIMIT 1").fetchone():
        if not setup.exists():
            setup.write_text(secrets.token_urlsafe(24), encoding="utf8")
        db.execute("INSERT OR REPLACE INTO settings VALUES('setup',?)",
                   (generate_password_hash(setup.read_text("utf8").strip()),))
    db.commit()
    db.close()
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                      SESSION_COOKIE_SECURE=os.getenv("REVIEW_HTTPS") == "1",
                      PERMANENT_SESSION_LIFETIME=timedelta(hours=10), MAX_CONTENT_LENGTH=16384)
    monitor = None
    if platform is None:
        platform = Platform(folder)
        try:
            platform.projects()
        except CatalogLoading:
            pass
        monitor = tracking.start_reconciliation(dbfile,platform)
    if direct_images is None:
        direct_images = os.getenv("REVIEW_IMAGE_MODE") == "direct"
    media = None if direct_images else Media(folder / "images", platform)
    image_sources = " ".join("https://"+host for host in sorted(platform.hosts)) if direct_images else ""
    app.jinja_env.globals.update(types=TYPES, states=STATES, direct_images=direct_images)

    @app.before_request
    def authorize():
        if request.endpoint == "static":
            return
        g.db = sqlite3.connect(dbfile, timeout=15)
        g.db.row_factory = sqlite3.Row
        if request.endpoint == "rework_receipt":
            return  # This endpoint validates a batch-scoped bearer credential.
        g.user = g.db.execute("SELECT id,name,admin FROM users WHERE id=?", (session.get("uid"),)).fetchone()
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(24)
        if request.method == "POST" and not hmac.compare_digest(session["csrf"], request.form.get("csrf", "")):
            abort(403)
        g.backoffice = request.path == "/admin" or request.path.startswith("/admin/") or request.endpoint == "setup_account"
        if request.endpoint in ("login", "admin_login", "setup_account"):
            return
        if not g.user:
            if request.endpoint == "image":
                abort(403)
            return redirect(url_for("admin_login" if g.backoffice else "login"))
        if g.backoffice and not g.user["admin"]:
            abort(403)
        pid = (request.view_args or {}).get("p")
        if pid and not g.user["admin"] and not g.db.execute(
                "SELECT 1 FROM grants WHERE uid=? AND project=?", (g.user["id"], pid)).fetchone():
            abort(403)

    @app.teardown_request
    def close(_):
        if hasattr(g, "db"):
            g.db.close()

    @app.after_request
    def headers(resp):
        resp.headers.update({"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
                             "Referrer-Policy": "same-origin", "X-Frame-Options": "DENY",
                             "Content-Security-Policy": f"default-src 'self'; img-src 'self' blob: {image_sources}; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"})
        if request.endpoint in ("static","image") and resp.status_code in (200,304):
            resp.headers["Cache-Control"] = "private, no-cache"
        return resp

    @app.errorhandler(CatalogLoading)
    def loading(_):
        return render_template("loading.html",retry=request.method=="GET"),202,{"Retry-After":"2"}

    @app.errorhandler(requests.RequestException)
    @app.errorhandler(RuntimeError)
    def upstream_error(_):
        return render_template("error.html", message="正式服暂时无法读取，请稍后重试。"), 502

    def account(admin=False):
        name = request.form.get("name", "").strip()
        password = request.form.get("password", "")
        if not 1 <= len(name) <= 64 or not 10 <= len(password) <= 256:
            abort(400, "请填写账号和 10 至 256 位密码")
        try:
            return g.db.execute("INSERT INTO users(name,pw,admin) VALUES(?,?,?)",
                                (name, generate_password_hash(password), int(admin))).lastrowid
        except sqlite3.IntegrityError:
            abort(409, "账号名已存在")

    @app.route("/setup", methods=["GET", "POST"])
    def setup_account():
        row = g.db.execute("SELECT value FROM settings WHERE key='setup'").fetchone()
        if not row:
            abort(404)
        if request.method == "POST":
            if not check_password_hash(row[0], request.form.get("code", "")):
                abort(403)
            with g.db:
                if not g.db.execute("DELETE FROM settings WHERE key='setup'").rowcount:
                    abort(409)
                account(True)
            setup.unlink(missing_ok=True)
            flash("管理员已建立，请登录")
            return redirect(url_for("admin_login"))
        return render_template("login.html", setup=True)

    @app.route("/login", methods=["GET", "POST"])
    @app.route("/admin/login", methods=["GET", "POST"], endpoint="admin_login")
    def login():
        if request.method == "POST":
            ip = request.remote_addr or "local"
            now = int(time.time())
            fail = g.db.execute("SELECT * FROM attempts WHERE ip=?", (ip,)).fetchone()
            if fail and fail["start"] > now - 300 and fail["failures"] >= 15:
                abort(429)
            user = g.db.execute("SELECT * FROM users WHERE name=?", (request.form.get("name", "").strip(),)).fetchone()
            if user and check_password_hash(user["pw"], request.form.get("password", "")) and (not g.backoffice or user["admin"]):
                session.clear()
                session.update(uid=user["id"], csrf=secrets.token_urlsafe(24))
                session.permanent = True
                g.db.execute("DELETE FROM attempts WHERE ip=?", (ip,))
                g.db.commit()
                return redirect(url_for("admin" if user["admin"] else "home"))
            expired = not fail or fail["start"] <= now - 300
            g.db.execute("INSERT OR REPLACE INTO attempts VALUES(?,?,?)",
                         (ip, now if expired else fail["start"], 1 if expired else fail["failures"] + 1))
            g.db.commit()
            flash("账号或密码不正确")
        return render_template("login.html", first=g.backoffice and setup.exists())

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("admin_login" if g.user["admin"] else "login"))

    def projects():
        if g.user["admin"]:
            return platform.projects()
        return dict(g.db.execute("SELECT project,title FROM grants WHERE uid=?", (g.user["id"],)))

    @app.get("/")
    def home():
        items = projects()
        term = request.args.get("q", "").strip().casefold()
        hits = [(p, title) for p, title in items.items() if term in title.casefold() or term in p]
        page = max(1, request.args.get("page", 1, type=int))
        return render_template("projects.html", items=hits[(page-1)*24:page*24], total=len(hits), page=page)

    @app.route("/admin", methods=["GET", "POST"])
    def admin():
        if not g.user["admin"]:
            abort(403)
        if request.method == "POST":
            action = request.form.get("action")
            with g.db:
                if action == "create":
                    uid = account()
                else:
                    uid, pid = request.form.get("uid"), request.form.get("project", "").strip()
                    if not g.db.execute("SELECT 1 FROM users WHERE id=? AND admin=0", (uid,)).fetchone():
                        abort(400)
                    if action == "revoke":
                        g.db.execute("DELETE FROM grants WHERE uid=? AND project=?", (uid, pid))
                    elif action == "grant":
                        title = platform.projects().get(pid)
                        if title is None:
                            abort(400)
                        g.db.execute("INSERT OR IGNORE INTO grants VALUES(?,?,?)", (uid,pid,title))
                    else:
                        abort(400)
            if action == "grant" and isinstance(platform,Platform) and platform.catalogs:
                try:
                    platform.assets(pid)
                except (CatalogLoading, RuntimeError):
                    pass  # The grant is saved. Opening the project retries a failed prefetch.
            flash({"create":"用户已创建，可以开始分配剧集","grant":"剧集已分配","revoke":"已撤销该剧集的访问权限"}[action])
            context = {k:request.form[k] for k in ("pick","q","page") if request.form.get(k)}
            return redirect(url_for("user_projects",uid=uid,**context))
        return rework()

    @app.get("/admin/users")
    def users():
        return render_template("admin.html", users=g.db.execute("""SELECT u.id,u.name,count(g.project) AS dramas
            FROM users u LEFT JOIN grants g ON g.uid=u.id WHERE u.admin=0 GROUP BY u.id ORDER BY u.name"""))

    @app.get("/admin/users/new")
    def new_user():
        return render_template("new_user.html")

    @app.get("/admin/users/<int:uid>/projects")
    def user_projects(uid):
        user = g.db.execute("SELECT id,name FROM users WHERE id=? AND admin=0",(uid,)).fetchone()
        if not user:
            abort(404)
        assigned = dict(g.db.execute("SELECT project,title FROM grants WHERE uid=? ORDER BY title",(uid,)))
        term = request.args.get("q","").strip()
        picking = any(key in request.args for key in ("pick","q","page"))
        hits = []
        if picking:
            available = {pid:title for pid,title in platform.projects().items() if pid not in assigned}
            hits = project_choices(available, platform.repaint_times(), term)
        last_page = max(1,(len(hits)+23)//24)
        page = min(last_page,max(1,request.args.get("page",1,type=int)))
        return render_template("user_projects.html", reviewer=user, assigned=assigned, term=term,
                               picking=picking,hits=hits[(page-1)*24:page*24], total=len(hits), page=page)

    def decisions(p):
        return list(g.db.execute("""WITH latest AS (
                SELECT asset,version,MAX(id) AS id FROM review_appearances WHERE project=? GROUP BY asset,version,uid)
            SELECT r.id,latest.asset,latest.version,r.uid,r.decision,r.note,u.name AS reviewer
            FROM latest JOIN reviews AS r USING(id) LEFT JOIN users AS u ON u.id=r.uid
            ORDER BY r.id""", (p,)))

    def review_catalog(p, *, fresh=False):
        metadata = platform.review_metadata(p)
        catalog = platform.assets(p,require_fresh=True) if fresh else platform.assets(p)
        rows = {aid:row for aid,row in catalog.items() if is_replaced(row,metadata)}
        return rows,metadata

    def rework_items(p, reviews, fresh=False):
        rows, metadata = review_catalog(p, fresh=fresh)
        passes = {(r["asset"],r["version"]) for r in decisions(p) if r["decision"]=="pass"}
        return picture_queues(rows, ReviewCards(rows, metadata), reviews, tracking.members_for(g.db,p), passes)

    def batch_document(p,title,pictures):
        return tracking.prepare_batch(p,handoff(p,title,pictures,TYPES),pictures,app.secret_key)

    @app.get("/admin/rework")
    def rework():
        by_project = defaultdict(list)
        for opinion in pending_reviews(g.db):
            by_project[opinion["project"]].append(opinion)
        tracked = {r[0] for r in g.db.execute("SELECT DISTINCT project FROM rework_batches")}
        for pid in tracked:
            by_project.setdefault(pid,[])
        titles = platform.projects() if by_project else {}
        dramas = []
        ready = {}
        for pid, reviews in by_project.items():
            if pid not in titles:
                continue
            item = dict(pid=pid, title=titles[pid], latest=reviews[0]["id"] if reviews else 0, state="ready")
            try:
                changes, rechecks = rework_items(pid, reviews) if reviews else ([],[])
            except CatalogLoading:
                item["state"] = "loading"
            except (requests.RequestException, RuntimeError):
                item["state"] = "failed"
            else:
                if not changes and not rechecks and pid not in tracked:
                    continue
                ready[pid] = changes,rechecks
                item.update(count=len(changes), rechecks=len(rechecks), notes=sum(len(pic["feedback"]) for pic in changes),
                            latest=max((pic["feedback"][0]["id"] for pic in changes+rechecks),default=0))
            dramas.append(item)
        dramas.sort(key=lambda d: d["latest"], reverse=True)
        selected = request.args.get("project")
        if selected is None:
            selected = next((d["pid"] for d in dramas if d["state"] == "ready"),
                            dramas[0]["pid"] if dramas else None)
        active = next((d for d in dramas if d["pid"] == selected), None)
        pictures,rechecks = ready.get(selected, ([],[]))
        tab = request.args.get("tab")
        if tab not in ("changes","recheck"):
            tab = "changes" if pictures else "recheck"
        displayed = rechecks if tab=="recheck" else pictures
        signature = [(i["row"]["id"],i["row"]["version"],[r["id"] for r in i["feedback"]])
                     for i in pictures+rechecks]
        watch = sha256(json.dumps([dramas,selected,signature],sort_keys=True).encode()).hexdigest()
        if request.args.get("poll")=="1":
            return {"watch":watch}
        _,text,_ = batch_document(selected,active["title"],pictures) if pictures else ("","",[])
        last = max(1,(len(displayed)+11)//12)
        page = min(last,max(1,request.args.get("page",1,type=int)))
        mine = {(r["asset"],r["version"]):r["id"] for r in decisions(selected)
                if r["uid"]==g.user["id"]} if tab=="recheck" and displayed else {}
        return render_template("rework.html", dramas=dramas, active=active, pictures=pictures,
                               visible=displayed[(page-1)*12:page*12], page=page, last=last,tab=tab,mine=mine,
                               manifest=text, digest=sha256(text.encode()).hexdigest(),watch=watch)

    @app.route("/admin/rework/<p>/manifest",methods=["GET","POST"])
    def rework_manifest(p):
        title = platform.projects().get(p)
        if title is None:
            abort(404)
        # Check the catalog before taking a short database snapshot. An opinion
        # cannot be amended between digest verification and recording the handoff.
        rows,metadata = review_catalog(p,fresh=True)
        with g.db:
            if request.method == "POST":
                g.db.execute("BEGIN IMMEDIATE")
            reviews = list(pending_reviews(g.db,p))
            passes = {(r["asset"],r["version"]) for r in decisions(p) if r["decision"]=="pass"}
            pictures,_ = picture_queues(rows,ReviewCards(rows,metadata),reviews,tracking.members_for(g.db,p),passes)
            batch,text,members = batch_document(p,title,pictures)
            digest = sha256(text.encode()).hexdigest()
            if request.method == "POST":
                if not pictures or request.form.get("digest") != digest:
                    return {"changed":True},409
                tracking.save_batch(g.db,batch,p,members)
        if request.method == "POST" and monitor:
            monitor.set()
        return {"count":len(pictures), "text":text, "digest":digest, "batch":batch}

    @app.post("/api/rework/receipt")
    def rework_receipt():
        scheme,_,ticket = request.headers.get("Authorization","").partition(" ")
        batch = ticket.partition(".")[0]
        if (scheme.lower()!="bearer" or len(batch)!=32 or not ticket.isascii() or
                not hmac.compare_digest(ticket,tracking.batch_ticket(app.secret_key,batch))):
            abort(403)
        data = request.get_json(silent=True)
        if not isinstance(data,dict) or any(not isinstance(data.get(k),str) or not 0<len(data[k])<=256
                                            for k in ("projectId","assetId","variantId")):
            abort(400)
        p,a,v = (data[k] for k in ("projectId","assetId","variantId"))
        member = g.db.execute("""SELECT m.* FROM rework_members m JOIN rework_batches b ON b.id=m.batch
                                 WHERE b.project=? AND m.batch=? AND m.asset=?""",(p,batch,a)).fetchone()
        if not member:
            abort(404)
        if v == member["old_variant"]:
            return {"verified":False},409
        if member["verified_variant"] == v:
            return {"verified":True}
        if member["verified_variant"] is not None:
            return {"verified":False},409
        detail = platform.detail(p,a)
        adopted = detail.get("primaryImage") or {}
        if detail.get("assetId") != a or adopted.get("variantId") != v or not adopted.get("url"):
            return {"verified":False},409
        row = asset_view(detail,[m["assetId"] for m in detail.get("linkGroupMembers") or []])
        metadata = platform.review_metadata(p)
        if not is_replaced(row,metadata):
            # The catalog enriches proxied media with the storage object key.
            listed = platform.assets(p,require_fresh=True).get(a)
            if not listed or not is_replaced(listed,metadata) or listed["adopted"]["id"] != v:
                return {"verified":False},409
        with g.db:
            tracking.record_variant(g.db,batch,a,v)
            confirmed = g.db.execute("SELECT verified_variant FROM rework_members WHERE batch=? AND asset=?",(batch,a)).fetchone()[0]
        if confirmed != v:
            return {"verified":False},409
        if isinstance(platform,Platform) and platform.catalogs:
            platform.catalogs.expire(p)
        if monitor:
            monitor.set()
        return {"verified":True}

    @app.get("/p/<p>")
    def assets(p):
        rows,metadata = review_catalog(p)
        log = decisions(p)
        statuses = summary(rows,log)
        last_decision = {(r["asset"],r["version"]):r for r in log if r["uid"]==g.user["id"]}
        cards = ReviewCards(rows,metadata)
        hits,counts = cards.listing(statuses,request.args,cards.return_reasons(rows,log))
        page = min(max(1,(len(hits)+23)//24), max(1,request.args.get("page",1,type=int)))
        return render_template("assets.html", title=projects().get(p, p), p=p, items=hits[(page-1)*24:page*24],
            total=len(hits), episodes=sorted({a["episode"] for a in rows.values() if a["episode"] is not None}),
            page=page, counts=counts, size=sum(counts.values()),last_decision=last_decision,
            scope_filters={k:request.args[k] for k in ("episode","kind") if request.args.get(k)},
            revision=log[-1]["id"] if log else 0)

    @app.route("/p/<p>/a/<a>", methods=["GET", "POST"])
    def compare(p, a):
        rows,metadata = review_catalog(p)
        row = rows.get(a)
        if not row:
            abort(404)
        cards = ReviewCards(rows,metadata)
        key = cards.keys[a]
        params = {k: request.args[k] for k in ("episode","kind","state","page") if request.args.get(k)}
        if request.method == "POST":
            details = platform.detail(p,a)
            if details.get("assetId") != a:
                abort(404)
            row = asset_view(details,[m["assetId"] for m in details.get("linkGroupMembers") or []])
            for side in ("source","adopted"):
                pic, previous = row[side], rows[a][side]
                if pic and previous and pic["id"]==previous["id"] and pic["url"]==previous["url"] and previous.get("objectKey"):
                    pic.setdefault("objectKey",previous["objectKey"])
            if (request.form.get("version") != row["version"] or row["version"] != rows[a]["version"]
                    or not is_replaced(row,metadata)):
                if isinstance(platform,Platform) and platform.catalogs:
                    platform.catalogs.expire(p)
                abort(409, "资产已经更新，请刷新后重新审核")
            choice, note = request.form.get("decision"), request.form.get("note", "").strip()
            if choice not in ("pass","changes") or len(note) > 2000 or (choice == "changes" and not note):
                abort(400, "需修改时请填写具体意见（最多 2000 字）")
            clean = dict(row,replaced=True,adoptedVariantId=row["adopted"]["id"])
            for side in ("source", "adopted"):
                if direct_images:
                    url = platform.media_url(row[side])
                    if row[side] and not url and choice == "pass":
                        abort(400,"图片没有可用的系统链接")
                    clean[side] = {"id":row[side]["id"],"url":url} if url else None
                    continue
                clean[side] = bool(row[side])
                if row[side]:
                    try:
                        fetch_image(p, row, side, False)
                    except BadGateway:
                        if choice != "changes":
                            raise
                        clean[side] = False
                        clean[side + "Error"] = "审核时图片加载失败"
            # Store one opinion. Pin cross-episode uses to their own versions so
            # replacing one member cannot invalidate the others' review.
            shared_members = cards.picture_members(a)
            clean["sharedPictures"] = {m["id"]:[m["version"],m["adopted"]["id"]]
                                       for m in shared_members if m["id"] != a}
            from_list = request.form.get("origin") == "list"
            with g.db:
                g.db.execute("BEGIN IMMEDIATE")
                last = g.db.execute("""SELECT r.id,r.decision,r.note FROM review_appearances m
                    JOIN reviews r USING(id) WHERE m.project=? AND m.asset=? AND m.version=? AND m.uid=?
                    ORDER BY r.id DESC LIMIT 1""",(p,a,row["version"],g.user["id"])).fetchone()
                same = last and (last["decision"],last["note"]) == (choice,note)
                if not same and (from_list or "previous" in request.form):
                    if request.form.get("previous",type=int) != (last["id"] if last else 0):
                        abort(409,"审核意见已变更，请刷新后重试")
                if not same:
                    g.db.execute("INSERT INTO reviews(project,asset,version,uid,decision,note,snapshot) VALUES(?,?,?,?,?,?,?)",
                        (p,a,row["version"],g.user["id"],choice,note,json.dumps(clean, ensure_ascii=False)))
            if from_list:
                if g.user["admin"] and request.form.get("back") == "rework":
                    flash("复核意见已保存")
                    return redirect(url_for("rework",project=p,tab="recheck"),code=303)
                response_format = request.headers.get("X-Review-List")
                if response_format in ("1","2"):
                    log = decisions(p)
                    statuses = summary(rows,log)
                    status = cards.picture_status(statuses[m["id"]] for m in shared_members)
                    if response_format == "2":
                        reasons = cards.return_reasons(rows,log)
                        own = next(r for r in reversed(log) if r["asset"] == a
                                   and r["version"] == row["version"] and r["uid"] == g.user["id"])
                        return dict(status=status,reasons=reasons.get((key,cards.pictures[a]),[]),
                                    previous=own["id"],myPass=own["decision"]=="pass",revision=log[-1]["id"])
                    return "",204,{"X-Picture-Approved": "1" if status == "已通过" else "0",
                                   "X-Review-Revision": str(log[-1]["id"])}
                flash("审核意见已保存")
                return redirect(url_for("assets",p=p,**params),code=303)
            flash("审核意见已保存")
            log = decisions(p)
            done = {(cards.keys[r["asset"]],cards.pictures[r["asset"]]) for r in log if r["uid"] == g.user["id"]
                    and r["asset"] in rows and r["version"] == rows[r["asset"]]["version"]}
            hits,_ = cards.listing(summary(rows,log),params,skip_pictures=done)
            pos = cards.order.index(key)
            eligible = {cards.keys[r["id"]]:r["id"] for r in hits}
            nxt = next((eligible[k] for k in cards.order[pos+1:]+cards.order[:pos+1] if k in eligible),None)
            return redirect(url_for("compare",p=p,a=nxt,**params) if nxt else url_for("assets",p=p,**params))
        history = list(g.db.execute("""SELECT r.id,m.version,r.decision,r.note,r.stamp,u.name AS reviewer
                 FROM review_appearances m JOIN reviews r USING(id) JOIN users u ON u.id=r.uid
                 WHERE m.project=? AND m.asset=? ORDER BY m.id DESC""",(p,a)))
        log = decisions(p)
        statuses = summary(rows,log)
        shared_members = cards.picture_members(a)
        status = cards.picture_status(statuses[m["id"]] for m in shared_members)
        own = next((r for r in reversed(log) if r["asset"] == a and r["version"] == row["version"]
                    and r["uid"] == g.user["id"]),None)
        appearances = {}
        for member in cards.groups[key]:
            if params.get("episode") and str(member["episode"]) != params["episode"]:
                continue
            appearances.setdefault(cards.pictures[member["id"]],[]).append(member)
        return render_template("compare.html", p=p,row=row,title=projects().get(p,p),history=history,
            params=params,card_name=cards.names[key],appearances=appearances.values(),
            member_count=sum(map(len,appearances.values())),picture_status=status,own=own,
            shared_episodes=cards.episode_label(shared_members),
            reasons=cards.return_reasons(rows,log).get((key,cards.pictures[a]),[]))

    def fetch_image(p, row, side, thumb):
        try:
            return media.take(p,row,side,thumb)
        except (OSError, ValueError, requests.RequestException):
            live = platform.detail(p,row["id"])
            refreshed = picture(live.get("sourceImage" if side=="source" else "primaryImage"))
            if not refreshed or refreshed["id"] != row[side]["id"]:
                abort(409, "图片已更新，请刷新页面")
            try:
                return media.take(p,dict(row, **{side:refreshed}),side,thumb)
            except (OSError, ValueError, requests.RequestException):
                abort(502, "图片加载失败，可单独重试")

    @app.get("/p/<p>/image/<a>/<v>/<side>")
    def image(p,a,v,side):
        if side not in ("source","adopted"):
            abort(404)
        thumb = request.args.get("thumb") == "1"
        row = platform.assets(p).get(a)
        eligible = row and is_replaced(row,platform.review_metadata(p))
        if direct_images:
            pic = row[side] if eligible and row["version"] == v else None
            if not pic:
                saved = g.db.execute("SELECT snapshot FROM reviews WHERE project=? AND asset=? AND version=? ORDER BY id DESC",(p,a,v))
                for entry in saved:
                    snapshot = json.loads(entry[0])
                    if snapshot.get("replaced") and isinstance(snapshot.get(side),dict):
                        pic = snapshot[side]
                        break
            url = platform.media_url(pic,thumb)
            if not url:
                abort(404,"此版本没有可用的系统图片链接")
            return redirect(url)
        path = media.path(p,a,v,side,thumb)
        if not eligible or row["version"] != v:
            saved = g.db.execute("SELECT snapshot FROM reviews WHERE project=? AND asset=? AND version=?",
                                 (p,a,v))
            if not path.exists() or not any(eligible or json.loads(r[0]).get("replaced") for r in saved):
                abort(404)
        elif not row[side]:
            abort(404)
        elif not path.exists():
            if request.headers.get("Prefer") == "respond-async":
                if not media.prepare(path,fetch_image,(p,row,side,thumb)):
                    return "",202,{"Retry-After":"1"}
            else:
                path = fetch_image(p,row,side,thumb)
        with Image.open(path) as stored:
            mime = Image.MIME[stored.format]
        return send_file(path,mimetype=mime,conditional=True)

    @app.get("/p/<p>/opinions")
    def opinions(p):
        rows,_ = review_catalog(p)
        records = g.db.execute("""SELECT r.*,u.name reviewer FROM reviews r JOIN users u ON r.uid=u.id
           WHERE r.project=? ORDER BY r.id DESC""",(p,))
        entries = []
        active_ids = {r["id"] for r in decisions(p) if r["asset"] in rows
                      and r["version"] == rows[r["asset"]]["version"]}
        for r in records:
            active = r["id"] in active_ids
            snapshot = json.loads(r["snapshot"])
            if ((request.args.get("all") and (r["asset"] in rows or snapshot.get("replaced")))
                    or (active and r["decision"]=="changes")):
                entries.append((r,snapshot,active))
        return render_template("opinions.html",p=p,title=projects().get(p,p),entries=entries,current=rows)

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    @app.errorhandler(409)
    @app.errorhandler(429)
    @app.errorhandler(502)
    def error(err):
        defaults = {403:"没有访问权限，请检查账号及剧集授权。",404:"未找到这项内容。",429:"操作频繁，请稍后再试。"}
        return render_template("error.html",message=defaults.get(err.code,err.description)),err.code

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host",default="127.0.0.1")
    parser.add_argument("--port",type=int,default=14820)
    args = parser.parse_args()
    serve(create_app(),host=args.host,port=args.port,threads=12)
