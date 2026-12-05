"""Localize diegetic text using the original dispatch and check the final transcription."""
import ctypes
import ctypes.util
import json
import re
import sys
import unicodedata
from functools import lru_cache


class TextMismatch(ValueError):
    """A bound PNG failed visual review and needs a new drawing."""


def words(value):
    return " ".join(unicodedata.normalize("NFC", value).split()) if isinstance(value, str) else ""


def locale(value):
    return words(value).replace("_", "-").lower()


@lru_cache(maxsize=1)
def script_api():
    # Use the host's Unicode/CLDR data, including multi-script locales. Linux ICU
    # distributions usually export symbols with a version suffix.
    path = "icu.dll" if sys.platform == "win32" else ctypes.util.find_library("icuuc") or ctypes.util.find_library("icucore")
    if not path:
        raise ValueError("本机缺少 ICU，无法核验目标语言文字系统")
    try:
        lib = ctypes.CDLL(path)
        version = re.search(r"(?:\.so\.|\.)(\d+)", path)
        suffix = "_" + version[1] if not hasattr(lib, "uscript_getCode") and version else ""
        codes = getattr(lib, "uscript_getCode" + suffix)
        has = getattr(lib, "uscript_hasScript" + suffix)
    except (OSError, AttributeError) as exc:
        raise ValueError("无法读取本机 ICU 文字系统资料") from exc
    codes.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_int32), ctypes.c_int32, ctypes.POINTER(ctypes.c_int32)]
    has.argtypes = [ctypes.c_int32, ctypes.c_int32]
    has.restype = ctypes.c_int8
    return codes, has


def check_script(language, text):
    codes, has = script_api()
    buffer = (ctypes.c_int32 * 32)()
    status = ctypes.c_int32()
    count = codes(language.encode("ascii"), buffer, len(buffer), ctypes.byref(status))
    if status.value > 0 or not 0 < count <= len(buffer) or 103 in buffer[:count]:  # USCRIPT_UNKNOWN
        raise ValueError("无法解析派单目标语言的文字系统 " + language)
    scripts = (*buffer[:count], 0, 1)  # Common / Inherited
    if any(c.isalpha() and not any(has(ord(c), script) for script in scripts) for c in text):
        raise ValueError("核定文案含有不属于目标语言的文字，请核对译名和文案")


def check_plan(language, plan, design, members):
    if not isinstance(plan, dict) or not words(plan.get("sourceReview")) or not isinstance(plan.get("texts"), list):
        raise ValueError("须按原帧和剧情逐处填写 --text-review 的 sourceReview 和 texts")
    target = locale(language)
    if locale(plan.get("targetLanguage")) != target:
        raise ValueError("文字预检的目标语言与原始派单不符")
    texts = plan["texts"]
    if texts and (not re.fullmatch(r"[a-z]{2,8}(?:-[a-z0-9]{1,8})*", target) or target.split("-")[0] in {"und", "mul", "zxx"}):
        raise ValueError("有剧情文字的资产需要派单明确指定目标语言")
    if texts and not words(plan.get("languageReview")):
        raise ValueError("请核对译文确为目标语言，记录对白含义、姓名或金额的翻译依据")
    placements = set()
    for row in texts:
        if not isinstance(row, dict):
            raise ValueError("每处文字须有位置、原文和目标文案")
        position, source, translated = (words(row.get(k)) for k in ("placement", "sourceText", "targetText"))
        if not position or position in placements or not source or not translated or not locale(row.get("sourceLanguage")):
            raise ValueError("每处文字须有唯一位置、原文、原语言和目标文案")
        placements.add(position)
        invariant = words(row.get("invariantReason"))
        if invariant and source != translated:
            raise ValueError("原样保留的专名或编号必须与来源一致")
        check_script(target, translated)
        if (not invariant and source.casefold() == translated.casefold() and any(c.isalpha() for c in source)
                and locale(row["sourceLanguage"]).split("-")[0] != target.split("-")[0]):
            raise ValueError("文案仍为原文，请翻译或注明专名原样保留的依据")
        if source != translated and source in words(design):
            raise ValueError("造型设计中仍夹带原片题字，请仅在文字预检中提供原文")
    approved_copy = [words(row["targetText"]) for row in texts]
    for quote in re.findall(r'[“「『"]([^”」』"\n]+)[”」』"]', design):
        if not any(words(quote) in value for value in approved_copy):
            raise ValueError("设计中出现文案清单之外的引文，请将所有题字放入文字预检")
    # Quotes in source descriptions often carry plot information. Cover each
    # one, including in multi-sign scenes and groups with several references.
    sources = " ".join(words(row["sourceText"]) for row in texts)
    exclusions = plan.get("offscreenQuotes", {})
    for m in members:
        for quote in re.findall(r'[“「『"]([^”」』"\n]+)[”」』"]', m.get("description") or ""):
            if words(quote) not in sources and (not isinstance(exclusions, dict) or not words(exclusions.get(quote))):
                raise ValueError("来源含引文，请翻译可见文字或在 offscreenQuotes 逐处说明画外依据")
    return plan


def direction(plan):
    display = [{"位置": row["placement"], "文案": row["targetText"]} for row in plan["texts"]]
    if not display:
        return "本场没有观众需要阅读的文字。背景纹理保持不可辨，避免新增可读标语或水印。"
    return (f"所有观众要读的字按派单 {plan['targetLanguage']} 书写。严格按以下位置和文案落字，清晰可读，"
            "保留剧情含义、姓名和金额。参考图只供观察载体，镜头字幕和原片题字不入画。\n"
            + json.dumps(display, ensure_ascii=False))


def check_visual(plan, review):
    if (locale(review.get("targetLanguage")) != locale(plan.get("targetLanguage"))
            or not words(review.get("observation")) or not isinstance(review.get("observedTexts"), dict)
            or not isinstance(review.get("extraReadableText"), list) or not isinstance(review.get("matchesLanguage"), bool)
            or not isinstance(review.get("legible"), bool) or review.get("decision") not in ("approved", "rejected")):
        raise ValueError("须放大最终 PNG 独立逐处抄录，核对目标语言、清晰度及多余文字")
    actual = review["observedTexts"]
    expected = {words(row["placement"]): words(row["targetText"]) for row in plan["texts"]}
    if (review.get("decision") != "approved" or not review["matchesLanguage"] or not review["legible"] or review["extraReadableText"]
            or expected != {k: words(v) for k, v in actual.items()}):
        raise TextMismatch("实图可读文字的语言、内容、位置或清晰度未通过，请按本轮目标语言重绘")
