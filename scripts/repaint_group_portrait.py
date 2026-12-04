"""Choose and verify a single shared frame for ensemble character assets."""
import re

LAYOUT = ("宽幅横向中远景，素白到浅灰摄影棚背景，整群人物全身站立，在同一地面从左至右排成疏密自然的一横排。"
          "允许轻微前后错位，各张脸清楚露出，身体和肩膀自然靠近；头顶留白，人物占画面主体。"
          "每个人的脸和肩膀正对相机，双眼平视镜头，神情平静自然。双臂放松垂在身体两侧，两脚自然站稳。"
          "单一镜头，每人只出现一次，各人的脸形、年龄和发式有辨识度。人数、身份和衣着取自本组剧情。")
MULTIVIEW = re.compile(
    r"[三四多34]\s*(?:个)?视图|三向造型|正[、侧面与和\s]*侧[、面与和\s]*背|"
    r"(?:左侧?|左边|左部).{0,15}(?:特写|面部|正脸|头像|张脸)|"
    r"头像墙|分镜格|逐人分栏|独立头像区|每人(?:单独)?(?:画|出现)[三四两]次|(?:turnaround|contact sheet|multi[- ]?view|three[- ]view|four[- ]view)|"
    r"front[, /]+side[, /]+(?:and )?(?:back|rear)", re.I)
OTHER_FORMATION = re.compile(
    r"围坐|分坐|落座|坐成|坐[在于]?(?:前排|后排|椅子上)|(?:前排|后排)[^，。；]{0,6}(?:坐着|坐下|就坐)|"
    r"沿[^，。；]{0,8}(?:过道|走廊|通道)[^，。；]{0,10}(?:两侧|两簇)|(?:分列|分站|站成)[^，。；]{0,8}(?:两侧|两簇|两列相对)|"
    r"侧目|侧脸看|转头|扭头|欠身|鞠躬|躬身|摊手|抬手|举手|招手|挥手|互相对视|朝[左右]看|看(?:向|着)画外|望向画外|(?:视线|目光).{0,5}画外|look(?:s|ing)? off[- ]camera|wav(?:e|ing) (?:a |their )?hands?|seated (?:in|on) (?:the )?front row", re.I)
NEGATED = re.compile(r"(?:禁止|不要|不得|避免|无需|不需要|不使用|不设|不加|无|没有|未出现|no|without)\s*$", re.I)


def subject(members, review=None):
    """Return a checked decision, or None if any member still needs a source review."""
    kinds = [(member.get("character") or {}).get("subjectKind") for member in members]
    declared = {kind for kind in kinds if kind in ("individual", "group")}
    review = review or {}
    choice = review.get("subjectKind")
    if len(declared) > 1 or (choice and declared and choice not in declared):
        raise ValueError("平台成员主体不一致，请核对取材与分组")
    if kinds and all(kind in declared for kind in kinds):
        return {"subjectKind": next(iter(declared))}
    if choice is None:
        return None
    evidence = review.get("subjectEvidence")
    if choice not in ("individual", "group") or not isinstance(evidence, str) or not evidence.strip():
        raise ValueError("请按本组原帧、邻镜或已查证的文字记录 subjectKind 和 subjectEvidence")
    return {"subjectKind": choice, "subjectEvidence": evidence.strip()}


def applies(members, review=None):
    if not all(m.get("type") == "character" for m in members):
        return False
    known = set()
    for member in members:
        character = member.get("character") or {}
        kind = character.get("subjectKind")
        description = member.get("description") or ""
        if kind in ("group", "individual"):
            known.add(kind)
        elif re.search(r"(?:群像|人群|众人|群体)(?:[-·（(].*)?$", member.get("name") or ""):
            known.add("group")
        elif (re.match(r"^(?:一群|一众|一队|多名|数名|数位|一批)", description)
              and not (character.get("personName") or character.get("parentAssetName"))
              and not re.search(r"簇拥|身后|背景|围[绕着住]|前景|身旁", description)):
            known.add("group")
    review = review if isinstance(review, dict) else {}
    choice = review.get("subjectKind")
    if len(known) > 1 or (choice in ("individual", "group") and known and choice not in known):
        raise ValueError("成员主体有单人和群像之分，请核对取材与分组")
    if choice == "group" and not known and not (isinstance(review.get("subjectEvidence"), str) and review["subjectEvidence"].strip()):
        raise ValueError("请在 subjectEvidence 记录原帧或描述如何表明整群人才是资产主体")
    return "group" in known or choice == "group"


class RepeatedLayout(ValueError):
    """The design or image explicitly repeats a subject or splits the scene."""


def check_layout(text):
    for match in OTHER_FORMATION.finditer(text):
        if not NEGATED.search(text[:match.start()]):
            raise RepeatedLayout("群像须横排静立、正脸看镜头，请修正站位、朝向或动作")
    for match in MULTIVIEW.finditer(text):
        if not NEGATED.search(text[:match.start()]):
            raise RepeatedLayout("群像只交付一张同框群像，每人一次，请移除多视图、头像墙或逐人分栏")


def check_image(review):
    visual = review.get("groupVisual")
    if not isinstance(visual, dict):
        raise ValueError("打开群像 PNG 并填写 groupVisual，核对同一画面中实际可见的人数、站位和重复人物")
    if visual.get("singleFrame") is False or visual.get("eachPersonOnce") is False:
        raise RepeatedLayout("群像实图分栏或重复展示了同一人物，请重绘")
    if (type(visual.get("peopleCount")) is not int or visual["peopleCount"] < 2
            or visual.get("singleFrame") is not True or visual.get("eachPersonOnce") is not True
            or not isinstance(visual.get("composition"), str) or not visual["composition"].strip()):
        raise ValueError("群像验收要求多人同框、每人只出现一次，并记录实际站位")
    check_layout("\n".join((visual["composition"], review["observation"], review.get("costumeObservation", ""))))
    for field in ("standingRow", "allFacingCamera", "atRest"):
        if visual.get(field) is False:
            raise RepeatedLayout("群像实图须全员横排站立、正脸看镜头并保持自然静止，请重绘")
        if visual.get(field) is not True:
            raise ValueError(f"请目视群像并在 groupVisual 记录 {field}，在 composition 说明实际头部朝向和站姿")
