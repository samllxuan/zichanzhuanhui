"""Read-only views of the production asset catalog and authenticated local media cache."""
import base64
import hashlib
import io
import json
import os
import re
import tempfile
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock, local
from urllib.parse import parse_qs, quote, urljoin, urlsplit

import requests
from PIL import Image, ImageOps

from scripts.repaint_queue import Queue, configuration
from scripts.repaint_delivery import write_record


class CatalogLoading(Exception):
    """A first snapshot is being prepared in the background."""


class CatalogCache:
    """Serve previous complete catalogs while a single worker updates each key."""
    def __init__(self, folder):
        self.folder = Path(folder)
        self.values = {}
        self.pending = set()
        self.failed = {}
        self.lock = Lock()
        self.pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="catalog")

    def get(self, key, ttl, fetch, *, require_fresh=False):
        path = self.folder / (fingerprint(key) + ".json")
        now = time.time()
        with self.lock:
            if key not in self.values:
                try:
                    self.values[key] = (path.stat().st_mtime,json.loads(path.read_text("utf8")))
                except (OSError,ValueError):
                    self.values[key] = (0,None)
            stamp, value = self.values[key]
            if now-stamp >= ttl and key not in self.pending and now >= self.failed.get(key,0):
                self.pending.add(key)
                self.pool.submit(self._refresh,key,path,fetch)
            if value is not None and now-stamp < (ttl if require_fresh else 86400):
                return value
            if key not in self.pending:
                raise RuntimeError("目录同步失败")
        raise CatalogLoading()

    def _refresh(self, key, path, fetch):
        try:
            value = fetch()
            write_record(path,value)
        except Exception:
            with self.lock:
                self.failed[key] = time.time()+10
        else:
            with self.lock:
                self.values[key] = (time.time(),value)
                self.failed.pop(key,None)
        finally:
            with self.lock:
                self.pending.discard(key)

    def expire(self,key):
        with self.lock:
            if key in self.values:
                self.values[key] = (0,None)
                self.failed.pop(key,None)


def repaint_times(runs):
    latest = {}
    for path in runs.glob("*/auto/*/dispatch.json"):
        pid = path.parents[2].name
        try:
            record = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict) or record.get("projectId", pid) != pid:
            continue
        for field, label in (("completedAt","转绘完成"), ("finishedAt","转绘完成"),
                             ("startedAt","转绘开始"), ("dispatchedAt","转绘派单")):
            try:
                stamp = datetime.fromisoformat(record[field].replace("Z","+00:00"))
                if stamp.utcoffset() is None:
                    continue
            except (AttributeError,KeyError,TypeError,ValueError):
                continue
            if pid not in latest or stamp > latest[pid][0]:
                latest[pid] = (stamp, label)
            break
    return latest


def project_choices(projects, times, term):
    # Normalize case and whitespace so fragments work for Chinese and English titles.
    words = term.casefold().split()
    choices = []
    for pid,title in projects.items():
        if not all(word in title.casefold() or word in pid.casefold() for word in words):
            continue
        stamp, label = times.get(pid, (None, "暂无转绘时间"))
        if stamp:
            local_time = stamp.astimezone(timezone(timedelta(hours=8)))
            label += " · " + local_time.strftime("%Y-%m-%d %H:%M")
        choices.append((pid,title,label,stamp.timestamp() if stamp else float("-inf")))
    choices.sort(key=lambda item: (-item[3], item[1].casefold(), item[0]))
    return choices


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def media_object(url):
    location = urlsplit(url)
    if location.path.rstrip("/") == "/api/local-media":
        keys = parse_qs(location.query).get("key",[])
        return keys[0] if len(keys)==1 else ""
    return location.path.lstrip("/") if "/projects/" in location.path else ""


def is_replaced(row, receipts):
    adopted, source = row["adopted"], row["source"]
    if not adopted:
        return False
    key = adopted.get("objectKey") or media_object(adopted["url"])
    if source and (source["id"] == adopted["id"] or source["url"] == adopted["url"]
                   or (key and key == (source.get("objectKey") or media_object(source["url"])))):
        return False
    if (row["id"],adopted["id"]) in receipts:
        return True
    # The production media store keeps uploaded asset variants separately from
    # initially generated designs and extracted frames. A link alone proves neither.
    if re.search(r"(?:^|/)projects/[^/]+/assets/[^/]+/variants/[^/]+$",key):
        return True
    if not re.search(r"(?:^|/)projects/[^/]+/generations/[^/]+/[^/]+$",key):
        return False
    baselines = getattr(receipts,"baselines",{}).get(row["id"],set())
    if baselines:
        return key not in baselines
    # A scene can adopt the platform's own render without an upload receipt.
    # The generation path alone also occurs on unselected/default designs.
    if row.get("kind") == "scene" and row.get("repaint_state") == "confirmed":
        return True
    # A library design applied independently of this asset's native candidates.
    return (urlsplit(adopted["url"]).path.startswith("/api/media/")
            and row.get("repaint_state") in ("none","has-candidates"))


def picture(data):
    if not data or not (data.get("url") or "").strip():
        return None
    url = urlsplit(data["url"])
    key = parse_qs(url.query).get("key") or url.path
    item = {"url": data["url"], "id": data.get("variantId") or fingerprint([url.netloc, key])}
    if data.get("thumbnailUrl"):
        item["thumbnailUrl"] = data["thumbnailUrl"]
    bucket_key = media_object(data.get("bucketUrl") or "")
    if bucket_key:
        item["objectKey"] = bucket_key
    return item


def asset_view(row, linked):
    aid, group = row["assetId"], row.get("linkGroupId")
    members = sorted({aid, *linked}) if group else [aid]
    left, right = picture(row.get("sourceImage")), picture(row.get("primaryImage"))
    version = fingerprint([left and left["id"], right and right["id"], group, members])
    return dict(id=aid, name=row.get("name") or aid, kind=row["type"],
                episode=row.get("episodeNumber"), group=group, members=members,
                source=left, adopted=right, version=version,repaint_state=row.get("repaintState"))


def catalog(rows):
    groups = defaultdict(list)
    for row in rows:
        if row.get("linkGroupId"):
            groups[row["linkGroupId"]].append(row["assetId"])
    return {row["assetId"]: asset_view(row, groups[row.get("linkGroupId")]) for row in rows}


class ReviewMetadata(dict):
    def __init__(self):
        super().__init__()
        self.baselines = defaultdict(set)


def review_metadata(directory, project):
    result = ReviewMetadata()
    for path in directory.glob("*/asset-map.json"):
        try:
            manifest = json.loads(path.read_text("utf-8-sig"))
            if manifest.get("projectId") != project:
                continue
            assets = manifest["assets"]
        except (OSError, ValueError, KeyError):
            continue
        for asset in assets:
            aid = asset.get("assetId")
            if not aid:
                continue
            baseline = media_object(asset.get("startingPrimaryImageUrl") or "")
            if baseline:
                result.baselines[aid].add(baseline)
            receipt = asset.get("receipt") or {}
            digest = asset.get("outputSha256")
            if not receipt or not digest:
                ack_path = path.parent / "upload-acks" / (hashlib.sha256(aid.encode()).hexdigest()+".json")
                try:
                    ack = json.loads(ack_path.read_text("utf-8-sig"))
                    receipt, digest = ack["receipt"], ack["sha256"]
                except (OSError, ValueError, KeyError):
                    continue
            if (receipt.get("assetId") != aid or receipt.get("runId") != path.parent.name
                    or receipt.get("done") is not True or not receipt.get("variantId")):
                continue
            identity = asset.get("personId") if asset.get("type") == "character" else asset.get("groupId")
            result[aid,receipt["variantId"]] = ((path.parent.name,identity) if identity else None,digest)
    return result


class Reader(Queue):
    def __init__(self):
        config = os.environ if os.environ.get("REPAINT_API_BASE_URL") and os.environ.get("REPAINT_API_KEY") else configuration("prod")
        super().__init__(config)
        self.sessions = local()

    def request(self, path, *, params=None):
        if not hasattr(self.sessions,"client"):
            self.sessions.client = requests.Session()
        for attempt in range(2):
            try:
                response = self.sessions.client.get(self.base + path, params=params, timeout=(8,30),
                    headers={"Authorization":"Bearer " + self.org}, allow_redirects=False)
                if response.status_code != 200:
                    raise RuntimeError(f"正式服读取失败 HTTP {response.status_code}")
                return response.json()
            except (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError):
                if attempt:
                    raise


class Platform:
    def __init__(self, folder=None):
        self.queue = Reader()
        self.hosts = {urlsplit(self.queue.base).netloc, *filter(None, os.getenv("REVIEW_MEDIA_HOSTS", "").split(","))}
        self.cache = {}
        self.locks = defaultdict(Lock)
        self.media_headers = ThreadPoolExecutor(max_workers=4,thread_name_prefix="media-headers")
        self.catalogs = CatalogCache(folder / "catalog" / fingerprint([self.queue.base,self.queue.org])) if folder else None

    def cached(self, key, ttl, fetch, refresh=False):
        with self.locks[key]:
            stamp, data = self.cache.get(key, (0, None))
            if refresh or data is None or time.monotonic() - stamp >= ttl:
                data = fetch()
                self.cache[key] = (time.monotonic(), data)
            return data

    def projects(self):
        read = self.catalogs.get if self.catalogs else self.cached
        return read("projects", 300, lambda: {r["projectId"]: r["name"] for r in self.queue.pages("/projects")})

    def repaint_times(self):
        return self.cached("repaint-times",30,lambda: repaint_times(self.queue.runs_dir))

    def assets(self, project, refresh=False, *, require_fresh=False):
        path = "/projects/" + quote(project,safe="") + "/assets"
        def fetch():
            rows = catalog(list(self.queue.pages(path,types="character,scene,prop",limit=200)))
            proxies = defaultdict(list)
            for row in rows.values():
                for side in ("source","adopted"):
                    pic = row[side]
                    if pic and os.getenv("REVIEW_IMAGE_MODE") == "direct":
                        if not self.media_url(pic):
                            row[side] = None
                            continue
                        if pic.get("thumbnailUrl") and not self.media_url({"url":pic["thumbnailUrl"]}):
                            pic.pop("thumbnailUrl")
                    if pic and not pic.get("objectKey") and urlsplit(pic["url"]).path.startswith("/api/media/"):
                        proxies[pic["url"]].append(pic)
            for url, key in zip(proxies,self.media_headers.map(self.proxy_object,proxies)):
                if key:
                    for pic in proxies[url]:
                        pic["objectKey"] = key
            return rows
        if self.catalogs:
            if refresh:
                self.catalogs.expire(project)
            return self.catalogs.get(project,60,fetch,require_fresh=require_fresh)
        return self.cached(("assets", project),60,fetch,refresh)

    def media_url(self, pic, thumb=False):
        if not isinstance(pic,dict) or not pic.get("url"):
            return None
        link = pic.get("thumbnailUrl") if thumb else None
        value = link or pic["url"]
        if not isinstance(value,str) or "\\" in value or any(ord(ch)<32 for ch in value):
            return None
        url = urljoin(self.queue.base+"/",value)
        host = urlsplit(url)
        if host.scheme == "https" and host.netloc in self.hosts and not host.username and not host.password:
            return url

    def proxy_object(self, url):
        def resolve():
            address = urljoin(self.queue.base+"/",url)
            host = urlsplit(address)
            if host.scheme!="https" or host.netloc!=urlsplit(self.queue.base).netloc:
                return ""
            try:
                with requests.head(address,timeout=(4,8),allow_redirects=False) as response:
                    if response.is_redirect:
                        target = urlsplit(urljoin(address,response.headers["Location"]))
                        if target.scheme=="https" and target.netloc in self.hosts:
                            return media_object(target.geturl())
            except requests.RequestException:
                pass
            return ""
        return self.cached(("proxy-object",url),300,resolve)

    def detail(self, project, asset):
        return self.queue.request("/projects/{}/assets/{}".format(quote(project, safe=""), quote(asset, safe="")))

    def review_metadata(self, project):
        return self.cached(("review-metadata",project),60,
                           lambda:review_metadata(self.queue.workdir(project),project))

    def receipt_image(self, project, row):
        # A verified local PNG can serve the exact version currently selected by the platform.
        directory = self.queue.workdir(project)
        def index():
            result = {}
            for manifest in directory.glob("*/asset-map.json"):
                try:
                    records = json.loads(manifest.read_text(encoding="utf-8-sig"))
                    if records.get("projectId") != project:
                        continue
                    for item in records["assets"]:
                        if item.get("variantId") and item.get("imagePath") and item.get("assetId"):
                            result[item["assetId"],item["variantId"]] = (manifest.parent,item["imagePath"])
                except (ValueError,OSError,KeyError,TypeError):
                    continue
            return result
        aid, variant = row["id"], row["adopted"]["id"]
        match = self.cached(("receipt-images",project),300,index).get((aid,variant))
        if match:
            folder, name = match
            path = (folder / name).resolve()
            if not path.is_relative_to(folder.resolve()):
                return None
            try:
                key = hashlib.sha256(aid.encode()).hexdigest()
                ack = json.loads((folder/"upload-acks"/(key+".json")).read_text(encoding="utf-8-sig"))
                receipt = ack["receipt"]
                if (receipt["assetId"],receipt["runId"],receipt["variantId"],receipt["done"]) != (aid,folder.name,variant,True):
                    return None
                data = path.read_bytes()
                if hashlib.sha256(data).hexdigest() == ack["sha256"]:
                    return data
            except (OSError,ValueError,KeyError):
                pass
        return None

    def download(self, url):
        if url.startswith("data:image/"):
            header, sep, payload = url.partition(",")
            if not sep or not header.endswith(";base64") or len(payload) > 44_000_000:
                raise ValueError("无效的内嵌图片")
            return base64.b64decode(payload, validate=True)
        url = urljoin(self.queue.base + "/",url)
        with requests.Session() as client:
            client.trust_env = False
            for _ in range(5):
                u = urlsplit(url)
                if u.scheme != "https" or u.netloc not in self.hosts or u.username or u.password:
                    raise ValueError("图片域名不在媒体允许列表")
                with client.get(url, stream=True, timeout=(8, 35), allow_redirects=False,
                                proxies=requests.utils.get_environ_proxies(url)) as response:
                    if response.is_redirect:
                        url = urljoin(url, response.headers["Location"])
                        continue
                    response.raise_for_status()
                    data = bytearray()
                    for block in response.iter_content(65536):
                        data.extend(block)
                        if len(data) > 32 * 1024 * 1024:
                            raise ValueError("图片超出大小限制")
                    return bytes(data)
        raise ValueError("图片重定向异常")


class Media:
    def __init__(self, folder, upstream):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.upstream = upstream
        self.locks = [Lock() for _ in range(32)]
        self.pool = ThreadPoolExecutor(max_workers=6,thread_name_prefix="media")
        self.jobs_lock = Lock()
        self.jobs = {}
        self.failures = {}

    def prepare(self,path,fetch,args):
        """Keep slow first downloads off the web workers; coalesce browser polls."""
        with self.jobs_lock:
            now = time.monotonic()
            self.failures = {p:v for p,v in self.failures.items() if v[0] > now}
            for p,future in tuple(self.jobs.items()):
                if future.done():
                    del self.jobs[p]
                    error = future.exception()
                    if error:
                        self.failures[p] = (now+2,error)
            if path in self.failures:
                raise self.failures[path][1]
            if path.exists():
                return True
            if path not in self.jobs and len(self.jobs)<6:
                self.jobs[path] = self.pool.submit(fetch,*args)
            return False

    def path(self, project, asset, version, side, thumb=False):
        key = fingerprint([project, asset, version, side])
        return self.folder / (key + (".thumb.webp" if thumb else ".image"))

    def take(self, project, row, side, thumb=False):
        full = self.path(project, row["id"], row["version"], side)
        target = self.path(project, row["id"], row["version"], side, thumb)
        with self.locks[int(full.stem[:4], 16) % len(self.locks)]:
            if target.exists():
                return target
            if not row[side]:
                raise ValueError("缺图")
            if not full.exists():
                data = self.upstream.receipt_image(project,row) if side == "adopted" else None
                if data is None:
                    data = self.upstream.download(row[side]["url"])
                with Image.open(io.BytesIO(data)) as raw:
                    if raw.width * raw.height > 36_000_000 or raw.format not in ("PNG","JPEG","WEBP","GIF"):
                        raise ValueError("图片格式或尺寸超出支持范围")
                    raw.load()
                self.save(full, data)
            if thumb:
                with Image.open(full) as raw:
                    im = ImageOps.exif_transpose(raw).convert("RGB")
                    im.thumbnail((480, 336))
                    buffer = io.BytesIO()
                    im.save(buffer, "WEBP", quality=80)
                    self.save(target, buffer.getvalue())
        return target

    def save(self, path, data):
        with tempfile.NamedTemporaryFile(dir=self.folder, delete=False) as tmp:
            temp_path = Path(tmp.name)
            tmp.write(data)
        try:
            temp_path.replace(path)
        finally:
            temp_path.unlink(missing_ok=True)
