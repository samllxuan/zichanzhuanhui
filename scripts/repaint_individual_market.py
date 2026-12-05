"""Match a solo character's casting, costume and visual review to the dispatch."""
import re
import unicodedata

if __package__:
    from .repaint_costume import CostumeMismatch, LAYER_ITEMS, nonempty, primary_category
    from .repaint_group_portrait import check_keep_reasons
else:
    from repaint_costume import CostumeMismatch, LAYER_ITEMS, nonempty, primary_category
    from repaint_group_portrait import check_keep_reasons


def period(value):
    if isinstance(value, dict):
        value = value.get("period")
    return value.strip() if nonempty(value) else None


def context(snapshot):
    brief = snapshot["individualMarketBrief"]
    country = brief.get("targetCountry")
    if not nonempty(country):
        raise ValueError("单人选角缺少派单目标国家，请回查派单资料")
    target = period(brief.get("targetEra"))
    periods = {p for member in snapshot["members"]
               if (p := target or period(member.get("effectiveEra")) or period(member.get("era")) or period(brief.get("sourceEra")))}
    if len(periods) > 1:
        raise ValueError("本套成员年代不同，请复核各场剧情与归组")
    return {"targetCountry": country, "era": next(iter(periods), None)}


def check_casting(snapshot, market):
    expected = context(snapshot)
    if not isinstance(market, dict) or market.get("targetCountry") != expected["targetCountry"]:
        raise ValueError("单人选角的 marketLook.targetCountry 须与派单目标国家一致")
    if not nonempty(market.get("era")) or (expected["era"] and market["era"] != expected["era"]):
        raise ValueError("单人 marketLook.era 须使用本场生效年代")
    if not expected["era"] and not nonempty(market.get("eraEvidence")):
        raise ValueError("平台未列年代，须据剧情、原片或邻镜填写 eraEvidence")
    if not nonempty(market.get("casting")):
        raise ValueError("请按目标市场、年代和角色身份记录选角依据 casting")
    return {key: market[key] for key in ("targetCountry", "era", "casting", "eraEvidence") if key in market}


def design(snapshot, review, rule):
    market = review.get("marketLook")
    check_casting(snapshot, market)
    for key in ("storyRole", "hairMakeup", "wardrobeBasis"):
        if not nonempty(market.get(key)):
            raise ValueError(f"单人市场造型须说明 {key}")
    if not rule or not nonempty(review.get("designedCategory")):
        raise ValueError("单人市场造型须先核对本场服饰品类及必留衣件")
    check_keep_reasons(market, rule)
    if not nonempty(market.get("garmentType")) or market["garmentType"].casefold() not in review["outfit"].casefold():
        raise ValueError("请在 marketLook.garmentType 写明具体服饰类型，并在本稿 outfit 描述该穿搭")
    direction = (f"剧情年代为{market['era']}，按目标市场 {market['targetCountry']} 对应历史时期的当地造型设计。"
            f"本场身份与行动：{market['storyRole']}。\n"
            f"本场选角依据：{market['casting']}。妆发：{market['hairMakeup']}。\n"
            f"已核定本稿穿搭品类：{review['designedCategory']}。")
    if not snapshot.get("sceneScopedCostume"):
        direction += f"时代与场合依据：{market['wardrobeBasis']}。"
    return direction


# The actual outfit is open vocabulary. These aliases also catch misplaced garments in
# otherwise legitimate camera, casting or makeup directions and in visual observations.
LAYERS = {
    "夹克": r"夹克|夹衫|西装上衣|\b(?:jackets?|blazers?)\b",
    "衬衫": r"衬衣|衬衫|\b(?:shirts?|blouses?)\b",
    "针织衫": r"针织衫|毛衣|开衫|\b(?:sweaters?|cardigans?)\b",
    "外套": r"外套|大衣|风衣|\b(?:overcoats?|raincoats?|coats?)\b",
    "披肩": r"披肩|\b(?:shawls?|capelets?)\b",
}


def garments(text):
    found = primary_category(text) | {word for word in LAYER_ITEMS if word in text}
    return found | {name for name, pattern in LAYERS.items() if re.search(pattern, text, re.I)}


def check_scene_fields(outfit, *descriptions):
    expected = garments(outfit)
    extra = garments("。".join(descriptions)) - expected
    # A skirt hem is visible on a dress as well as on separates.
    if expected & {"dress", "skirt"}:
        extra.discard("skirted")
    if extra:
        raise CostumeMismatch("出现本场 outfit 以外的衣件，请复核本场原图或造型：" + "、".join(sorted(extra)))


def scene_costume_direction(review, *, keep):
    """Only send this generation's checked outfit. Source and comparison notes stay in the record."""
    outfit = review["outfit"].strip()
    if review["source"] == "frame" and not keep:
        def normalized(text):
            return " ".join(unicodedata.normalize("NFKC", text).casefold().split())
        if normalized(review["visibleDifference"]) not in normalized(outfit):
            raise ValueError("本场 visibleDifference 请摘录本次 outfit 中能看见的改款细节，重新核对串场内容")
    direction = "本场服饰只按本套已核定的穿搭绘制。\n成图穿搭：" + outfit
    if keep:
        direction += "\n按项目要求保留本场已核实的穿戴状态。"
    return direction


def check_image(review, market):
    visual = review.get("marketLook")
    if not isinstance(visual, dict) or any(visual.get(k) != market[k] for k in ("targetCountry", "era")):
        raise ValueError("单人成图验收须对应本稿的目标国家和年代")
    if visual.get("matchesDesign") is False:
        raise CostumeMismatch("实际单人 PNG 与本稿目标市场的选角、妆发或服饰不符，须重绘")
    if visual.get("matchesDesign") is not True or not all(nonempty(visual.get(k)) for k in ("casting", "hairMakeup", "wardrobe")):
        raise ValueError("须打开单人 PNG，记录实际可见的选角、妆发与穿搭")
    if visual.get("garmentType") != market["garmentType"]:
        raise CostumeMismatch("实际单人 PNG 的具体服饰类型与本稿不一致，须重绘")
    if market["garmentType"].casefold() not in visual["wardrobe"].casefold():
        raise ValueError("请在 wardrobe 记录具体服饰类型和可辨认的结构")
