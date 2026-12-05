"""Resolve an asset's original episode via the API and export timestamped review frames."""
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, quote, unquote, urlsplit

import requests

if __package__:
    from .repaint_lock import acquire
    from .repaint_delivery import source_version, write_record
else:
    from repaint_lock import acquire
    from repaint_delivery import source_version, write_record


def video_tool(name):
    if os.name == "nt" and not shutil.which(name) and os.environ.get("LOCALAPPDATA"):
        link = Path(os.environ["LOCALAPPDATA"]) / "Microsoft" / "WinGet" / "Links" / (name + ".exe")
        if link.is_file():
            return str(link)
    return name


def frame_context(item):
    url = urlsplit(item.get("inputUrl") or "")
    path = unquote(parse_qs(url.query).get("key", [url.path])[0])
    episode = re.search(r"/episodes/([^/]+)/", path)
    frame = re.search(r"/frame-(\d+)(?:ms)?\.[^/]+$", path)
    if item.get("refTime") is not None:
        seconds = float(item["refTime"])
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError("无效的分集参考秒数")
        return item.get("episodeId") or (episode[1] if episode else None), round(seconds * 1000)
    timestamp = item.get("timestampMs")
    if timestamp is None and frame and "refTime" not in item:
        timestamp = int(frame[1])
    return item.get("episodeId") or (episode[1] if episode else None), timestamp


def video_url(record):
    for field in ("episodeSourceVideo", "sourceVideo", "sourceVideoUrl"):
        value = record.get(field)
        if isinstance(value, dict):
            value = value.get("url")
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _review_source(queue, project, run, asset):
    root = "/projects/" + quote(project, safe="")
    detail = queue.request(root)
    task = detail.get("repaintTask") or {}
    if task.get("runId") != run:
        raise ValueError("平台轮次已变更")
    item = next((row for row in task["items"] if row["assetId"] == asset), None)
    info = None
    if not item:
        from_member = [row for row in task["items"] if any(
            (m.get("assetId") if isinstance(m, dict) else m) == asset for m in row.get("memberIds", []))]
        if len(from_member) != 1:
            raise ValueError("本轮未找到唯一匹配的资产成员")
        info = queue.request(root + "/assets/" + quote(asset, safe=""))
        if info.get("assetId") != asset:
            raise ValueError("视频取材详情与所选成员不匹配")
        item = {**info, "inputUrl": (info.get("sourceImage") or {}).get("url")}
    episode, timestamp = frame_context(item)
    url = video_url(item)
    number = item.get("episodeNumber")
    if not url and (episode or number is not None):
        for row in queue.pages(root + "/episodes"):
            if episode and row.get("episodeId"):
                matches = row["episodeId"] == episode
            else:
                matches = number is not None and row.get("episodeNumber") == number
            if matches:
                url = video_url(row)
                episode = row.get("episodeId") or episode
                break
    if not url:
        if info is None:
            info = queue.request(root + "/assets/" + quote(asset, safe=""))
        if (info.get("assetId", asset) != asset
                or (episode and info.get("episodeId") and info["episodeId"] != episode)
                or (number is not None and info.get("episodeNumber", number) != number)):
            raise ValueError("原视频详情的资产或分集不匹配")
        url = video_url(info)
        episode = info.get("episodeId") or episode
        if timestamp is None:
            _, timestamp = frame_context(info)
    if url:
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("原视频需要平台返回的 HTTPS 媒体地址")
    return url, episode, timestamp, item


def resolve(queue, project, run, asset):
    url, episode, timestamp, _ = _review_source(queue, project, run, asset)
    if not url:
        raise ValueError("平台资产详情未提供原视频地址")
    return url, episode, timestamp


def probe(file):
    raw = subprocess.check_output([video_tool("ffprobe"), "-v", "error", "-protocol_whitelist", "file,pipe",
                                   "-select_streams", "v:0", "-show_entries", "stream=codec_type:format=duration",
                                   "-of", "json", str(file)], timeout=60)
    data = json.loads(raw)
    duration = float(data["format"]["duration"])
    if not data.get("streams") or not math.isfinite(duration) or duration <= 0:
        raise ValueError("原视频无法解码或缺少时长")
    return duration


def media_file(url, directory, episode=None):
    directory.mkdir(parents=True, exist_ok=True)
    parsed = urlsplit(url)
    # Some storage providers refresh the signature between assets in the same episode.
    # Keep resource and version parameters, including the platform's local-media key.
    signing = {"expires", "signature", "key-pair-id", "awsaccesskeyid", "googleaccessid"}
    signing.update(prefix + field for prefix in ("x-amz-", "x-goog-")
                   for field in ("algorithm", "credential", "date", "expires", "signedheaders",
                                 "signature", "security-token"))
    query = [(key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True)
             if key.lower() not in signing]
    identity = json.dumps([episode, parsed.scheme, parsed.netloc, parsed.path, sorted(query)]) if episode else url
    target = directory / (hashlib.sha256(identity.encode()).hexdigest() + ".video")
    legacy = directory / (hashlib.sha256(url.encode()).hexdigest() + ".video")
    with target.with_suffix(".lock").open("a") as lock:
        acquire(lock)
        if not target.exists() and legacy.is_file():
            os.link(legacy, target)
        if target.exists():
            return target, probe(target)
        return download_video(url, target)


def download_video(url, target):
    # The API credential belongs only on metadata requests. Disable ambient netrc credentials too.
    with requests.Session() as media:
        media.trust_env = False
        with media.get(url, stream=True, timeout=(12, 90),
                       proxies=requests.utils.get_environ_proxies(url)) as response:
            if response.status_code != 200:
                raise RuntimeError("原视频下载 HTTP " + str(response.status_code))
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as file:
                tmp = Path(file.name)
            try:
                with tmp.open("wb") as file:
                    for chunk in response.iter_content(1024 * 1024):
                        file.write(chunk)
                duration = probe(tmp)
                os.replace(tmp, target)
            finally:
                tmp.unlink(missing_ok=True)
    return target, duration


def review(queue, project, run, asset, whole_episode=False):
    url, episode, timestamp, item = _review_source(queue, project, run, asset)
    result = {"assetId": asset, "episodeId": episode, "inputTimestampMs": timestamp}
    if item.get("type") == "character" and (whole_episode or timestamp is None or not url):
        result["ifStillUnidentified"] = {
            "action": "先查本剧人物表。已定脸者沿用正脸，已识别的主角和高频配角按素材库选角，其余按文字原创",
            "brief": {key: item.get(key) for key in ("name", "description", "character", "effectiveEra")},
        }
    if not url:
        if item.get("type") != "character":
            raise ValueError("平台资产详情未提供原视频地址")
        return {**result, "originalVideoPath": None, "durationSeconds": None, "frames": [],
                "reason": "平台未提供原视频，可结合已有原图和文字完成选角"}
    folder = queue.workdir(project, run) / "video-review"
    info = item if item.get("sourceImage") else queue.request("/projects/{}/assets/{}".format(
        quote(project, safe=""), quote(asset, safe="")))
    if info.get("assetId") != asset or (episode and info.get("episodeId") and info["episodeId"] != episode):
        raise ValueError("邻镜取材与本成员的资产或集数不符")
    local, duration = media_file(url, folder / "episodes", episode)
    if whole_episode or timestamp is None:
        times = [duration * (i + 0.5) / 24 for i in range(24)]
    else:
        center = float(timestamp) / 1000
        if not math.isfinite(center) or not 0 <= center < duration:
            raise ValueError("原图时间超出分集时长，请使用 --whole-episode 核对整集")
        times = [center + delta for delta in (-12, -6, -3, -1, 0, 1, 3, 6, 12)]
    output = folder / hashlib.sha256(asset.encode()).hexdigest() / ("episode" if whole_episode or timestamp is None else "nearby")
    output.mkdir(parents=True, exist_ok=True)
    frames = []
    for ms in sorted({round(t * 1000) for t in times if 0 <= t <= duration - 0.05}):
        dest = output / f"{ms:09d}ms.jpg"
        with tempfile.TemporaryDirectory(dir=output) as scratch:
            temp = Path(scratch) / "frame.jpg"
            subprocess.run([video_tool("ffmpeg"), "-nostdin", "-loglevel", "error", "-protocol_whitelist", "file,pipe",
                            "-ss", f"{ms / 1000:.3f}", "-i", str(local), "-map", "0:v:0", "-frames:v", "1",
                            "-pix_fmt", "yuvj420p", "-threads", "1", "-q:v", "2", str(temp)], check=True, timeout=60)
            if temp.is_file() and temp.stat().st_size:
                os.replace(temp, dest)
                frames.append({"timestampMs": ms, "path": str(dest)})
    if not frames:
        raise ValueError("原视频中未能提取核对帧")
    write_record(output / "frames.json", {"projectId": project, "runId": run, "environment": queue.environment,
                 "assetId": asset, "episodeId": episode, "sourceVariantId": source_version(info.get("sourceImage")),
                 "sourceKey": source_version({"url": item.get("inputUrl")}),
                 "frames": {Path(f["path"]).name: hashlib.sha256(Path(f["path"]).read_bytes()).hexdigest()
                            for f in frames}})
    return {**result, "durationSeconds": duration, "originalVideoPath": str(local), "frames": frames}
