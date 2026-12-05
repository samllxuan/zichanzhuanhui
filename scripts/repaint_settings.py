"""Non-secret worker and deployment settings shared by the queue and review site."""
from configparser import ConfigParser
from pathlib import Path
from urllib.parse import urlsplit


settings = ConfigParser(interpolation=None)
with Path(__file__).with_name("repaint-settings.ini").open(encoding="utf-8-sig") as stream:
    settings.read_file(stream)


def artwork_version(record):
    """Unversioned dispatches keep the behaviour they were opened with."""
    version = record.get("artworkVersion", 1)
    if type(version) is not int or version not in (1, 2):
        raise ValueError("不支持的转绘规则版本")
    return version


def look_review_version(record):
    version = record.get("lookReviewVersion", 1)
    if type(version) is not int or version not in (1, 2) or (version == 2 and artwork_version(record) != 2):
        raise ValueError("主体与服饰验收版本不支持或与转绘版本不符")
    return version


def review_receipt_url():
    # Review tickets are issued by the production review site. Never take the
    # destination from the handoff text, request host or project metadata.
    url = settings.get("prod", "review_receipt_url", fallback="").strip()
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username is not None or parts.password is not None:
        raise ValueError("审核回执地址须为已配置的 HTTPS 服务地址")
    return url
