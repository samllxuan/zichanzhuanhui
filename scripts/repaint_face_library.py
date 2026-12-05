"""Read a versioned index and original casting references from Qiniu Kodo."""
import base64
import hashlib
import hmac
import io
from functools import wraps
import re
import tempfile
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

import requests


class TemporaryReadError(ValueError):
    def __init__(self, response):
        super().__init__(f"七牛读取暂不可用 HTTP {response.status_code}")
        value = response.headers.get("Retry-After", "")
        try:
            self.delay = max(0, int(value) if value.isdecimal() else parsedate_to_datetime(value).timestamp() - time.time())
        except (ValueError, TypeError, OverflowError):
            self.delay = 0


def check_read_status(response):
    if response.status_code == 429 or 500 <= response.status_code <= 599:
        raise TemporaryReadError(response)
    if response.status_code != 200:
        raise ValueError(f"七牛读取失败 HTTP {response.status_code}")


def retry_read(operation):
    """Retry only temporary failures of these read-only Kodo operations."""
    @wraps(operation)
    def run(*args, **kwargs):
        for delay in (1, 3, None):
            try:
                return operation(*args, **kwargs)
            except requests.exceptions.SSLError:
                raise ValueError("素材库 HTTPS 证书校验失败") from None
            except TemporaryReadError as exc:
                if delay is None or exc.delay > 60:
                    raise ValueError(f"{exc}，请保留该人物待选，{exc.delay:g} 秒后或下次续跑时复查") from None
                time.sleep(max(delay, exc.delay))
            except (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError):
                if delay is None:
                    raise ValueError("素材库读取中断，已重试两次，请保留该人物待选") from None
                time.sleep(delay)
    return run


def qiniu_etag(data):
    if not data:
        return base64.urlsafe_b64encode(b"\x16" + hashlib.sha1(b"").digest()).decode()
    block_size = 4 * 1024 * 1024
    blocks = [hashlib.sha1(data[i:i + block_size]).digest() for i in range(0, len(data), block_size)]
    digest = b'\x16' + blocks[0] if len(blocks) == 1 else b'\x96' + hashlib.sha1(b''.join(blocks)).digest()
    return base64.urlsafe_b64encode(digest).decode()


class FaceLibrary:
    def __init__(self, config_file):
        config = {}
        for line in config_file.read_text(encoding="utf-8-sig").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                config[key.strip()] = value.strip().strip("\"'")
        fields = ("QINIU_ACCESS_KEY", "QINIU_SECRET_KEY", "QINIU_BUCKET", "QINIU_PREFIX", "QINIU_DOWNLOAD_DOMAIN")
        if not all(config.get(key) for key in fields):
            raise ValueError("本环境七牛素材库配置不完整")
        self.ak, self.secret, self.bucket, self.prefix, self.domain = (config[k] for k in fields)
        region = config.get("QINIU_REGION", "")
        if region and not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", region):
            raise ValueError("QINIU_REGION 须填写七牛存储区域 ID")
        self.list_host = f"rsf-{region}.qiniuapi.com" if region else "rsf.qiniuapi.com"
        self.domain = self.domain.rstrip("/")
        parts = urlsplit(self.domain)
        if (parts.scheme != "https" or not parts.hostname or parts.username is not None or
                parts.password is not None or parts.path or parts.query or parts.fragment):
            raise ValueError("素材库图片域名须为 HTTPS 源站或 CDN 域名")

    def sign(self, message):
        mac = hmac.digest(self.secret.encode(), message.encode(), 'sha1')
        return base64.urlsafe_b64encode(mac).decode()

    @retry_read
    def catalog(self):
        host = self.list_host
        mime = "application/x-www-form-urlencoded"
        params = {"bucket": self.bucket, "prefix": self.prefix, "limit": 1000}
        objects = {}
        markers = set()
        while True:
            path = "/list?" + urlencode(params)
            date = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            signature = self.sign(f"GET {path}\nHost: {host}\nContent-Type: {mime}\nX-Qiniu-Date: {date}\n\n")
            headers = {"Authorization": f"Qiniu {self.ak}:{signature}", "Content-Type": mime, "X-Qiniu-Date": date}
            with requests.get(f"https://{host}{path}", headers=headers, allow_redirects=False, timeout=(12, 60)) as r:
                check_read_status(r)
                page = r.json()
            for item in page["items"]:
                key = item["key"]
                if not key.startswith(self.prefix):
                    raise ValueError("素材库返回了目录外的文件")
                if key.endswith("/") or not (str(item.get("mimeType", "")).startswith("image/") or
                                              Path(key).suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".avif"}):
                    continue
                category = key[len(self.prefix):].rpartition("/")[0]
                version = {"category": category, "etag": item["hash"], "bytes": item["fsize"]}
                if key in objects and objects[key] != version:
                    raise ValueError("分页期间素材已变化，请刷新目录")
                objects[key] = version
            marker = page.get("marker")
            if not marker:
                return {"bucket": self.bucket, "prefix": self.prefix, "objects": objects}
            if marker in markers:
                raise ValueError("素材库返回重复游标")
            markers.add(marker)
            params["marker"] = marker

    @retry_read
    def fetch(self, key, entry, cache):
        if not key.startswith(self.prefix) or any(part in (".", "..") for part in key.split("/")):
            raise ValueError("素材路径超出配置范围")
        filename = hashlib.sha256(entry["etag"].encode()).hexdigest()
        file = cache / filename
        if file.is_file() and qiniu_etag(file.read_bytes()) == entry["etag"]:
            return file
        url = self.domain + "/" + quote(key, safe="/")
        signed = url + "?e=" + str(int(time.time()) + 300)
        with requests.get(signed + "&token=" + self.ak + ":" + self.sign(signed),
                          stream=True, allow_redirects=False, timeout=(12, 60)) as r:
            check_read_status(r)
            image = bytearray()
            for chunk in r.iter_content(128 * 1024):
                image.extend(chunk)
                if len(image) > entry["bytes"]:
                    raise ValueError("素材大小与目录版本不符，请刷新")
        if not image or len(image) != entry["bytes"] or qiniu_etag(image) != entry["etag"]:
            raise ValueError("素材内容与目录版本不符，请刷新")
        from PIL import Image
        with Image.open(io.BytesIO(image)) as decoded:
            decoded.load()
        cache.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=cache, delete=False) as stream:
            tmp = Path(stream.name)
        try:
            tmp.write_bytes(image)
            tmp.replace(file)
        finally:
            tmp.unlink(missing_ok=True)
        return file
