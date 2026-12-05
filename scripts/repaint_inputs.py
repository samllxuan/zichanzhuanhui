if __package__:
    from . import repaint_group_portrait as ensemble
else:
    import repaint_group_portrait as ensemble


def select_source(row):
    """Return the original image URL or the reason this asset is skipped."""
    for field, reason in (("primaryImage", "未定妆"), ("sourceImage", "缺少原图")):
        image = row.get(field)
        url = image.get("url") if isinstance(image, dict) else None
        if not isinstance(url, str) or not url.strip():
            return None, reason
    return url.strip(), None


def project_brief(detail):
    task = detail.get("repaintTask") or {}
    brief = {}
    for key in ("sourceGenres", "sourceStorySetting", "sourceEra", "targetCountry", "targetLanguage",
                "repaintStyle", "costumeLocalization"):
        value = task.get(key, detail.get(key))
        if value:
            brief[key] = value
    return brief


def asset_fields(brief, item):
    era = None
    for value in (item.get("effectiveEra"), item.get("era"), brief.get("sourceEra")):
        if isinstance(value, dict):
            parts = [value.get(key) for key in ("period", "region", "features")]
            value = "、".join(part.strip() for part in parts if isinstance(part, str) and part.strip())
        if isinstance(value, str) and value.strip():
            era = value
            break
    character = item.get("character") or {}
    scene = item.get("scene") or {}
    costume = brief.get("costumeLocalization")
    fields = [
        ("本集题材", item.get("episodeGenres")), ("原片时代与地域", era),
        ("本项名称", item.get("name")), ("原片资产简介", item.get("description")),
    ]
    kind = item["type"]
    if kind == "character":
        fields.extend([
            ("人物形态", character.get("form")), ("角色年龄", character.get("age")),
            ("性别", character.get("gender")), ("造型所属人物", character.get("parentAssetName") or character.get("personName")),
            ("角色定位", {"lead": "主角", "supporting": "配角"}.get(character.get("leadRole"), character.get("leadRole"))),
            ("服饰本地化", {"localize": "按目标国家重新设计", "keep": "按项目要求保留原片服饰",
                         "auto": "根据目标市场和剧情决定"}.get(costume, costume)),
        ])
    if kind == "scene":
        fields.extend([("空间", scene.get("indoor")), ("时段", scene.get("timeOfDay"))])
    return fields


def format_fields(fields):
    lines = []
    for label, value in fields:
        if isinstance(value, list):
            value = "、".join(v.strip() for v in value if isinstance(v, str) and v.strip())
        if isinstance(value, str) and value.strip():
            lines.append(f"{label}：{value.strip()}")
    return "\n".join(lines)


def render_prompt(brief, item, design, *, group_portrait=False):
    return render_group_prompt(brief, [item], design, group_portrait=group_portrait)


def render_group_prompt(brief, members, design, *, group_portrait=False, market_role=None, readable_text=None):
    if not design.strip():
        raise ValueError("缺少本组看过原图后的具体设计")
    kinds = {m["type"] for m in members}
    if len(kinds) != 1:
        raise ValueError("参考成员须属于同一资产类型")
    context = format_fields([
        ("全剧题材", brief.get("sourceGenres")), ("全剧故事背景", brief.get("sourceStorySetting")),
        ("目标国家", brief.get("targetCountry")), ("目标语言", brief.get("targetLanguage")), ("画风", brief.get("repaintStyle")),
    ])
    if readable_text is not None:
        # Keep the original wording and language directives in the source
        # evidence only. The reviewed design supplies the local dramatic details.
        context = format_fields([("全剧题材", brief.get("sourceGenres")), ("目标国家", brief.get("targetCountry")),
                                 ("画风", brief.get("repaintStyle"))])
        member_notes = []
        for member in members:
            era = member.get("effectiveEra") or brief.get("sourceEra")
            member_notes.append(format_fields([("本集题材", member.get("episodeGenres")),
                                               ("本场年代", era.get("period") if isinstance(era, dict) else era)]))
    elif market_role is not None:
        # Full source descriptions and original costumes remain in the intake snapshot.
        # Send the reviewed dramatic role instead of feeding those costumes back as directions.
        member_notes = []
        for member in members:
            fields = [("本项名称", member.get("name")), ("本场剧情身份", market_role)]
            if not group_portrait:
                fields.extend((label, value) for label, value in asset_fields(brief, member)
                              if label in ("本集题材", "角色年龄", "性别", "造型所属人物", "角色定位", "服饰本地化"))
            member_notes.append(format_fields(fields))
    else:
        member_notes = [format_fields(asset_fields(brief, member)) for member in members]
    member_notes = dict.fromkeys(member_notes)
    lines = [text for text in (context, *member_notes) if text]
    layouts = {
        "character": "横版纯白底四视图。左侧为头顶至上胸的正面平视特写，右侧同一角色同一造型的全身正面、侧面和背面，头顶鞋底完整。各栏等比排版，人形角色空手，动物按自然体态展示。",
        "scene": "16:9 横向无人环境图，保留这场戏需要的空间与走位。",
        "prop": "中性背景，单件道具完整入画，清楚呈现结构、材质和使用方式。",
    }
    layout = layouts[kinds.pop()]
    if group_portrait:
        ensemble.check_layout(design)
        layout = ensemble.LAYOUT
    lines.extend(["全剧题材与背景用于把握气质和本地化细节，具体地点、剧情状态与造型按本项设计。",
                  "本组转绘设计", design.strip(), layout, readable_text or "画面无额外题字、姓名或编号。"])
    return "\n".join(lines)
